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
