"""Reliable chat reading: parse the site's own API traffic.

masked.love is a Flutter app — its UI is canvas paint, so reading the
screen (semantics nodes, coordinates, scrolling) is inherently fragile.
But the DATA behind the UI travels as JSON: REST responses and
WebSocket frames. We intercept that traffic inside the browser and
reconstruct chats and messages structurally: stable server chat ids,
exact senders, exact texts. No screen scanning for reading at all.

The extraction here is shape-tolerant (many common key namings), pure
and unit-testable. The UI/semantics path remains as a fallback and is
still used to OPEN a chat and TYPE the reply (sending through the UI
needs no reverse-engineered write protocol).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

TEXT_KEYS = ("text", "message", "body", "content", "msg", "value")
TIME_KEYS = ("created_at", "createdAt", "created", "timestamp", "ts", "time",
             "date", "sent_at", "updated_at", "updatedAt")
ID_KEYS = ("id", "uid", "uuid", "_id")
CHAT_ID_KEYS = ("chat_id", "chatId", "dialog_id", "dialogId",
                "conversation_id", "conversationId", "thread_id", "chat")
TITLE_KEYS = ("title", "name", "username", "user_name", "partner_name",
              "display_name", "author_name", "nickname", "first_name")
PARTNER_KEYS = ("user", "partner", "interlocutor", "companion", "author",
                "profile", "person", "contact", "peer")
PREVIEW_STR_KEYS = ("last_text", "preview", "snippet", "last_message_text")
LAST_MSG_KEYS = ("last_message", "lastMessage")
UNREAD_KEYS = ("unread", "unread_count", "unreadCount", "new_messages",
               "unread_messages")
LAST_AT_KEYS = ("last_message_at", "last_activity", "lastMessageAt")
STRONG_ME_KEYS = ("me", "currentUser", "current_user", "my_profile",
                  "account", "self")
SYSTEM_TYPES = {"system", "service", "notification", "event", "technical"}

_URL_CHAT_RE = re.compile(
    r"(?:chats?|dialogs?|conversations?|threads?)[/=](\d+|[0-9a-fA-F-]{8,})")


def _first(obj: dict, keys) -> object:
    for k in keys:
        if k in obj and obj[k] is not None:
            return obj[k]
    return None


def _truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y", "me", "out")
    return bool(v)


def _ts(v) -> float | None:
    """Normalize epoch seconds / millis / ISO strings to epoch seconds."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f / 1000 if f > 1e12 else f
    if isinstance(v, str):
        s = v.strip()
        try:
            f = float(s)
            return f / 1000 if f > 1e12 else f
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _chat_id_from_url(url: str) -> str | None:
    m = _URL_CHAT_RE.search(url or "")
    return m.group(1) if m else None


def _sender_of(obj: dict, my_ids: set) -> str:
    """'me' / 'them' / 'system' from the many ways APIs mark direction."""
    for k in ("type", "kind", "msg_type", "message_type", "event_type"):
        v = obj.get(k)
        if isinstance(v, str) and v.lower() in SYSTEM_TYPES:
            return "system"
    for k in ("is_mine", "mine", "from_me", "is_own", "outgoing", "is_outgoing"):
        if k in obj:
            return "me" if _truthy(obj[k]) else "them"
    for k in ("incoming", "is_incoming"):
        if k in obj:
            return "them" if _truthy(obj[k]) else "me"
    for k in ("direction", "side"):
        v = str(obj.get(k, "")).lower()
        if v in ("out", "outgoing", "sent", "me", "own"):
            return "me"
        if v in ("in", "incoming", "received", "them"):
            return "them"
    for k in ("sender_id", "author_id", "user_id", "from_id", "owner_id"):
        if k in obj:
            return "me" if str(obj[k]) in my_ids else "them"
    for k in ("sender", "author", "user", "from"):
        a = obj.get(k)
        if isinstance(a, dict) and _first(a, ID_KEYS) is not None:
            return "me" if str(_first(a, ID_KEYS)) in my_ids else "them"
    return "them"


def _collect_my_ids(node, depth: int, acc: set) -> None:
    """Find OUR user id(s): profile-ish objects in the payload."""
    if depth > 6:
        return
    if isinstance(node, dict):
        for k in STRONG_ME_KEYS:
            v = node.get(k)
            if isinstance(v, dict):
                i = _first(v, ID_KEYS)
                if i is not None:
                    acc.add(str(i))
        if "email" in node:
            i = _first(node, ID_KEYS)
            if i is not None:
                acc.add(str(i))
        for v in node.values():
            _collect_my_ids(v, depth + 1, acc)
    elif isinstance(node, list):
        for item in node[:100]:
            _collect_my_ids(item, depth + 1, acc)


def _chat_identity(obj: dict) -> str | None:
    """Server chat id when this object really looks like a chat."""
    idv = _first(obj, ID_KEYS)
    if idv is None:
        return None
    has_preview = (any(isinstance(obj.get(k), (str, dict)) for k in LAST_MSG_KEYS)
                   or any(isinstance(obj.get(k), str) for k in PREVIEW_STR_KEYS))
    has_unread = any(k in obj for k in UNREAD_KEYS)
    has_msgs = any(isinstance(obj.get(k), list) for k in ("messages", "history"))
    has_activity = any(k in obj for k in LAST_AT_KEYS)
    if has_preview or has_unread or has_msgs or has_activity:
        return str(idv)
    return None


def _is_message(obj: dict) -> bool:
    text = _first(obj, TEXT_KEYS)
    if not isinstance(text, str) or not text.strip():
        return False
    if any(k in obj for k in TIME_KEYS) or any(k in obj for k in ID_KEYS):
        return True
    return any(k in obj for k in ("sender", "author", "user_id", "sender_id",
                                  "is_mine", "direction", "from_me"))


def _register_chat(found: dict, obj: dict, cid: str) -> None:
    chat = found["chats"].setdefault(
        cid, {"api_id": cid, "title": "", "last_text": "", "unread": 0,
              "updated": 0.0})
    title = _first(obj, TITLE_KEYS)
    if not title:
        for k in PARTNER_KEYS:
            p = obj.get(k)
            if isinstance(p, dict):
                title = _first(p, TITLE_KEYS)
                if title:
                    break
    if title:
        chat["title"] = str(title)[:80]
    for k in LAST_MSG_KEYS:
        lm = obj.get(k)
        if isinstance(lm, str) and lm.strip():
            chat["last_text"] = lm.strip()[:200]
        elif isinstance(lm, dict):
            t = _first(lm, TEXT_KEYS)
            if isinstance(t, str) and t.strip():
                chat["last_text"] = t.strip()[:200]
    for k in PREVIEW_STR_KEYS:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            chat["last_text"] = v.strip()[:200]
    unread = _first(obj, UNREAD_KEYS)
    if isinstance(unread, bool):
        chat["unread"] = int(unread)
    elif isinstance(unread, (int, float)):
        chat["unread"] = int(unread)
    for k in LAST_AT_KEYS + ("updated_at", "updatedAt"):
        if k in obj:
            ts = _ts(obj[k])
            if ts:
                chat["updated"] = ts
            break


def _add_message(found: dict, obj: dict, ctx: str | None, my_ids: set) -> None:
    text = str(_first(obj, TEXT_KEYS)).strip()
    cid_raw = _first(obj, CHAT_ID_KEYS)
    if isinstance(cid_raw, dict):
        cid_raw = _first(cid_raw, ID_KEYS)
    cid = str(cid_raw) if cid_raw is not None else ctx
    sender = _sender_of(obj, my_ids)
    ts = None
    for k in TIME_KEYS:
        if k in obj:
            ts = _ts(obj[k])
            break
    mid = _first(obj, ID_KEYS)
    key = (cid, str(mid) if mid is not None else "", sender, text, ts or 0)
    if key in found["_seen"]:
        return
    found["_seen"].add(key)
    found["messages"].append((cid, {
        "id": str(mid) if mid is not None else "",
        "sender": sender, "text": text[:2000], "ts": ts or 0.0}))


def _visit(node, chat_ctx: str | None, depth: int, my_ids: set, found: dict) -> None:
    if depth > 7:
        return
    if isinstance(node, list):
        for item in node[:300]:
            _visit(item, chat_ctx, depth + 1, my_ids, found)
        return
    if not isinstance(node, dict):
        return
    ctx = chat_ctx
    cid = _chat_identity(node)
    if cid:
        ctx = cid
        _register_chat(found, node, cid)
    if _is_message(node):
        _add_message(found, node, ctx, my_ids)
    for v in node.values():
        _visit(v, ctx, depth + 1, my_ids, found)


def extract_all(payload, url: str = "", my_ids=None) -> dict:
    """Extract chats/messages/our-ids from one API payload.

    Returns {"chats": [...], "messages": [(chat_id|None, msg), ...],
             "my_ids": set, "url_chat_id": str|None}.
    """
    ids = {str(x) for x in (my_ids or ())}
    _collect_my_ids(payload, 0, ids)
    found = {"chats": {}, "messages": [], "my_ids": ids,
             "url_chat_id": _chat_id_from_url(url), "_seen": set()}
    _visit(payload, None, 0, ids, found)
    found["chats"] = list(found["chats"].values())
    found.pop("_seen", None)
    return found


def payload_skeleton(payload, depth: int = 3):
    """Key-structure-only fingerprint of a payload (for debug dumps:
    shows the API shape without leaking message contents)."""
    if depth <= 0:
        return "…"
    if isinstance(payload, dict):
        return {str(k)[:40]: payload_skeleton(v, depth - 1)
                for k, v in list(payload.items())[:25]}
    if isinstance(payload, list):
        return [payload_skeleton(payload[0], depth - 1)] if payload else []
    if isinstance(payload, str):
        return "str"
    if isinstance(payload, bool):
        return "bool"
    if isinstance(payload, (int, float)):
        return "num"
    return "null"
