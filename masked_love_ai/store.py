"""SQLite store: seen messages, per-chat history, reply dedup."""
from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path


def msg_hash(chat_id: str, sender: str, text: str) -> str:
    return hashlib.sha256(f"{chat_id}\x00{sender}\x00{text.strip()}".encode("utf-8")).hexdigest()


class Store:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS messages (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   chat_id TEXT NOT NULL,
                   msg_hash TEXT NOT NULL UNIQUE,
                   sender TEXT NOT NULL,
                   text TEXT NOT NULL,
                   ts REAL NOT NULL,
                   replied INTEGER NOT NULL DEFAULT 0
               )"""
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_ts ON messages(chat_id, ts)"
        )
        # Chat registry: which chats the bot serves + lifecycle status.
        # status: active | blocked | refused | ignored
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS chats (
                   chat_id TEXT PRIMARY KEY,
                   title TEXT NOT NULL DEFAULT '',
                   enabled INTEGER NOT NULL DEFAULT 1,
                   status TEXT NOT NULL DEFAULT 'active',
                   updated_ts REAL NOT NULL DEFAULT 0
               )"""
        )
        # Assistant report feed (the "reporting" chat in the GUI).
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS reports (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   ts REAL NOT NULL,
                   chat_id TEXT NOT NULL DEFAULT '',
                   kind TEXT NOT NULL DEFAULT 'info',
                   text TEXT NOT NULL
               )"""
        )
        # Key-value state: presence check-in, global pause, alerts.
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS meta (
                   key TEXT PRIMARY KEY,
                   value TEXT NOT NULL DEFAULT ''
               )"""
        )
        # Goal lifecycle columns on chats (migration for older DBs).
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(chats)").fetchall()}
        for col, decl in (("goal_state", "TEXT NOT NULL DEFAULT 'none'"),
                          ("goal_note", "TEXT NOT NULL DEFAULT ''"),
                          ("goal_ts", "REAL NOT NULL DEFAULT 0")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE chats ADD COLUMN {col} {decl}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def seen(self, chat_id: str, sender: str, text: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM messages WHERE msg_hash = ?", (msg_hash(chat_id, sender, text),)
        )
        return cur.fetchone() is not None

    def record(self, chat_id: str, sender: str, text: str, replied: bool = False) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO messages(chat_id, msg_hash, sender, text, ts, replied) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, msg_hash(chat_id, sender, text), sender, text, time.time(), int(replied)),
        )
        self.conn.commit()

    def mark_replied(self, chat_id: str, sender: str, text: str) -> None:
        self.conn.execute(
            "UPDATE messages SET replied = 1 WHERE msg_hash = ?",
            (msg_hash(chat_id, sender, text),),
        )
        self.conn.commit()

    def history(self, chat_id: str, limit: int = 8) -> list[dict]:
        cur = self.conn.execute(
            "SELECT sender, text FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?",
            (chat_id, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows

    def last_reply_ts(self, chat_id: str) -> float:
        cur = self.conn.execute(
            "SELECT MAX(ts) AS ts FROM messages WHERE chat_id = ? AND sender = 'me'",
            (chat_id,),
        )
        row = cur.fetchone()
        return float(row["ts"]) if row and row["ts"] else 0.0

    def replies_last_hour(self) -> int:
        cur = self.conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE sender = 'me' AND ts >= ?",
            (time.time() - 3600,),
        )
        row = cur.fetchone()
        return int(row["c"]) if row else 0

    # -- chat registry ------------------------------------------------------
    def upsert_chat(self, chat_id: str, title: str = "") -> None:
        self.conn.execute(
            "INSERT INTO chats(chat_id, title, updated_ts) VALUES (?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET "
            "title = CASE WHEN excluded.title != '' THEN excluded.title ELSE chats.title END, "
            "updated_ts = excluded.updated_ts",
            (chat_id, title[:80], time.time()),
        )
        self.conn.commit()

    def get_chat(self, chat_id: str) -> dict | None:
        cur = self.conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,))
        row = cur.fetchone()
        return dict(row) if row else None

    def has_outgoing(self, chat_id: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND sender = 'me' LIMIT 1",
            (chat_id,))
        return cur.fetchone() is not None

    def reassign_chat(self, old_id: str, new_id: str) -> bool:
        """Move a chat and its history to a new id.

        Flutter row ids derive from the last message, so they change
        when a new message lands; the old id 'disappears' from the
        listing and a new one appears. Message hashes embed the chat
        id, so they are recomputed (duplicates dropped).
        """
        if not old_id or not new_id or old_id == new_id:
            return False
        cur = self.conn.execute(
            "SELECT id, sender, text FROM messages WHERE chat_id = ?", (old_id,))
        for r in cur.fetchall():
            new_hash = msg_hash(new_id, r["sender"], r["text"])
            dup = self.conn.execute(
                "SELECT 1 FROM messages WHERE msg_hash = ?", (new_hash,)).fetchone()
            if dup:
                self.conn.execute("DELETE FROM messages WHERE id = ?", (r["id"],))
            else:
                self.conn.execute(
                    "UPDATE messages SET chat_id = ?, msg_hash = ? WHERE id = ?",
                    (new_id, new_hash, r["id"]))
        exists = self.conn.execute(
            "SELECT 1 FROM chats WHERE chat_id = ?", (new_id,)).fetchone()
        if exists:
            self.conn.execute("DELETE FROM chats WHERE chat_id = ?", (old_id,))
        else:
            self.conn.execute(
                "UPDATE chats SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
        self.conn.commit()
        return True

    def delete_chat(self, chat_id: str) -> None:
        """Remove a chat and its messages locally (site untouched)."""
        self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
        self.conn.execute("DELETE FROM chats WHERE chat_id = ?", (chat_id,))
        self.conn.commit()

    def set_enabled(self, chat_id: str, enabled: bool) -> None:
        self.upsert_chat(chat_id)
        self.conn.execute(
            "UPDATE chats SET enabled = ?, updated_ts = ? WHERE chat_id = ?",
            (int(enabled), time.time(), chat_id),
        )
        self.conn.commit()

    def set_status(self, chat_id: str, status: str) -> None:
        self.upsert_chat(chat_id)
        enabled = 0 if status in ("blocked", "refused", "ignored") else 1
        self.conn.execute(
            "UPDATE chats SET status = ?, enabled = ?, updated_ts = ? WHERE chat_id = ?",
            (status, enabled, time.time(), chat_id),
        )
        self.conn.commit()

    def last_sender(self, chat_id: str) -> str | None:
        cur = self.conn.execute(
            "SELECT sender FROM messages WHERE chat_id = ? ORDER BY ts DESC, id DESC LIMIT 1",
            (chat_id,),
        )
        row = cur.fetchone()
        return row["sender"] if row else None

    def awaiting_reply(self, chat_id: str) -> bool:
        """True when we wrote last and the person has not answered yet."""
        return self.last_sender(chat_id) == "me"

    def can_reply(self, chat_id: str) -> bool:
        """Serve only enabled, active chats where the last word is theirs.

        This is the 'write only to those who wrote first or answered me'
        rule: never initiate and never double-text while waiting.
        """
        chat = self.get_chat(chat_id)
        if chat is not None:
            if not chat["enabled"] or chat["status"] != "active":
                return False
        return self.last_sender(chat_id) == "them"

    def list_chat_rows(self) -> list[dict]:
        """All known chats with last message + state, for the GUI table."""
        cur = self.conn.execute("SELECT * FROM chats ORDER BY updated_ts DESC")
        rows: list[dict] = []
        for r in cur.fetchall():
            row = dict(r)
            last = self.conn.execute(
                "SELECT sender, text, ts FROM messages WHERE chat_id = ? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (row["chat_id"],),
            ).fetchone()
            row["last_sender"] = last["sender"] if last else None
            row["last_text"] = (last["text"][:60] if last else "")
            row["last_ts"] = float(last["ts"]) if last else 0.0
            row["awaiting"] = bool(last and last["sender"] == "me")
            rows.append(row)
        # Chats seen in messages but not yet registered.
        known = {r["chat_id"] for r in rows}
        cur2 = self.conn.execute("SELECT DISTINCT chat_id FROM messages")
        for r in cur2.fetchall():
            if r["chat_id"] not in known:
                self.upsert_chat(r["chat_id"])
                row = self.get_chat(r["chat_id"]) or {"chat_id": r["chat_id"]}
                row.update({"last_sender": self.last_sender(r["chat_id"]),
                            "last_text": "", "last_ts": 0.0,
                            "awaiting": self.awaiting_reply(r["chat_id"])})
                rows.append(row)
        return rows

    # -- meta / presence / goal state ---------------------------------------
    def get_meta(self, key: str, default: str = "") -> str:
        cur = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def set_checkin(self, ts: float | None = None) -> None:
        self.set_meta("last_checkin", str(ts if ts is not None else time.time()))

    def last_checkin(self) -> float | None:
        raw = self.get_meta("last_checkin", "")
        try:
            return float(raw) if raw else None
        except ValueError:
            return None

    def presence_active(self, interval_min: int) -> bool:
        last = self.last_checkin()
        if last is None:
            return True
        return (time.time() - last) <= interval_min * 60

    def set_goal_state(self, chat_id: str, state: str, note: str = "", ts: float | None = None) -> None:
        self.upsert_chat(chat_id)
        self.conn.execute(
            "UPDATE chats SET goal_state = ?, goal_note = ?, goal_ts = ?, updated_ts = ? "
            "WHERE chat_id = ?",
            (state, note, ts if ts is not None else time.time(), time.time(), chat_id),
        )
        self.conn.commit()

    def pending_goal_chats(self) -> list[dict]:
        cur = self.conn.execute(
            "SELECT * FROM chats WHERE goal_state = 'achieved_pending' ORDER BY goal_ts ASC")
        return [dict(r) for r in cur.fetchall()]

    # -- assistant reports --------------------------------------------------
    def add_report(self, text: str, chat_id: str = "", kind: str = "info") -> None:
        self.conn.execute(
            "INSERT INTO reports(ts, chat_id, kind, text) VALUES (?, ?, ?, ?)",
            (time.time(), chat_id, kind, text),
        )
        self.conn.commit()

    def reports(self, limit: int = 100) -> list[dict]:
        cur = self.conn.execute(
            "SELECT ts, chat_id, kind, text FROM reports ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows
