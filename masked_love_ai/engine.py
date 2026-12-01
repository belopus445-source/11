"""Bot engine: one polling cycle over masked.love chats.

Rules implemented here (configurable via the GUI / store):
- Serve only chats the operator enabled in the chat list. Blocked /
  refused / ignored chats are removed from service automatically.
- Write only to people who wrote first or answered us: if our message
  was the last one in a chat, we wait for their reply (no double-text).
- If the person refuses (or we got blocked), the chat is marked
  blocked/refused, deleted on the site when a delete button is known,
  and an event is written to the assistant report feed.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .brain import detect_dead_chat, fallback_reply, generate_reply
from .config import Config
from .local_ai import LocalAIClient, LocalAIError
from .store import Store

log = logging.getLogger(__name__)

ApproveFn = Callable[[str, str, str], "str | None"]   # (chat_id, incoming, draft) -> final text or None
EventFn = Callable[[str, str, str], None]            # (kind, chat_id, text)


class BotEngine:
    def __init__(self, cfg: Config, store: Store, browser, client: LocalAIClient,
                 approve: ApproveFn | None = None, on_event: EventFn | None = None,
                 stop_event: threading.Event | None = None):
        self.cfg = cfg
        self.store = store
        self.browser = browser
        self.client = client
        self.approve = approve
        self.on_event = on_event
        self.stop_event = stop_event or threading.Event()
        self._warned_empty = False

    # -- events -------------------------------------------------------------
    def emit(self, kind: str, chat_id: str, text: str) -> None:
        try:
            self.store.add_report(text, chat_id=chat_id, kind=kind)
        except Exception:
            pass
        if self.on_event is not None:
            try:
                self.on_event(kind, chat_id, text)
            except Exception:
                pass
        log.info("[%s] %s", kind, text)

    def _dead_chat(self, chat_id: str, status: str) -> None:
        self.store.set_status(chat_id, status)
        deleted = False
        try:
            deleted = bool(self.browser.delete_current_chat())
        except Exception:
            deleted = False
        why = "меня заблокировали" if status == "blocked" else "собеседник отказался от общения"
        where = "на сайте" if deleted else "из списка обслуживания (кнопка удаления на сайте не найдена)"
        self.emit(status, chat_id, f"Чат {chat_id}: {why} — чат удалён {where}, больше не обслуживается.")

    # -- one cycle ------------------------------------------------------------
    def poll_once(self) -> None:
        browser, store, cfg = self.browser, self.store, self.cfg
        if browser._check_captcha():
            self.emit("captcha", "", "Капча/проверка на сайте — реши её вручную в окне браузера.")
            return
        chats = browser.list_chats()
        if not chats:
            if not self._warned_empty:
                self.emit("warn", "", "Список чатов не найден — проверь selectors.json (Калибровка).")
                self._warned_empty = True
            return
        self._warned_empty = False

        for chat in chats:
            if self.stop_event.is_set():
                return
            chat_id = chat["chat_id"]
            store.upsert_chat(chat_id, chat.get("title", ""))
            row = store.get_chat(chat_id) or {}
            if row.get("status") in ("blocked", "refused", "ignored"):
                continue                      # already removed from service
            if not row.get("enabled", 1):
                continue                      # operator disabled this chat
            if store.replies_last_hour() >= cfg.bot.max_replies_per_hour:
                self.emit("limit", chat_id,
                          f"Лимит {cfg.bot.max_replies_per_hour} ответов/час — пауза.")
                return
            if time.time() - store.last_reply_ts(chat_id) < cfg.bot.min_reply_interval_sec:
                continue

            browser.open_chat(chat)
            if browser.has_blocked_notice():
                self._dead_chat(chat_id, "blocked")
                continue

            new_incoming: list[str] = []
            dead: str | None = None
            for msg in browser.read_messages():
                if msg["sender"] != "them":
                    store.record(chat_id, "me", msg["text"], replied=True)
                    continue
                dead = detect_dead_chat(msg["text"])
                if dead:
                    break
                if not store.seen(chat_id, "them", msg["text"]):
                    store.record(chat_id, "them", msg["text"])
                    new_incoming.append(msg["text"])
            if dead:
                self._dead_chat(chat_id, dead)
                continue
            if not new_incoming:
                continue
            if not store.can_reply(chat_id):
                # We wrote last -> wait for their answer, never double-text.
                self.emit("wait", chat_id,
                          f"Чат {chat_id}: ждём ответа собеседника, повторно не пишем.")
                continue

            incoming = new_incoming[-1]
            history = store.history(chat_id)
            try:
                draft = generate_reply(self.client, cfg.goal, history, incoming)
            except LocalAIError as e:
                self.emit("warn", chat_id, f"Локальный ИИ недоступен ({e}) — шаблонный ответ.")
                draft = fallback_reply(incoming)

            if cfg.bot.auto_send:
                final = draft
            elif self.approve is not None:
                final = self.approve(chat_id, incoming, draft)
            else:
                self.emit("draft", chat_id, f"Чат {chat_id}: черновик не отправлен: {draft}")
                continue
            if final is None:
                self.emit("skip", chat_id, f"Чат {chat_id}: ответ пропущен оператором.")
                continue

            browser.send_message(final)
            store.record(chat_id, "me", final, replied=True)
            store.mark_replied(chat_id, "them", incoming)
            self.emit("sent", chat_id, f"Чат {chat_id}: «{incoming[:40]}» → «{final[:60]}»")

    # -- main loop --------------------------------------------------------------
    def run(self) -> None:
        self.browser.start()
        try:
            self.browser.open_site()
            self.browser.wait_for_login()
            self.emit("info", "", "Бот запущен, мониторинг чатов активен.")
            while not self.stop_event.is_set():
                self.poll_once()
                self.stop_event.wait(self.cfg.bot.poll_interval_sec)
        finally:
            self.browser.close()
            self.emit("info", "", "Бот остановлен.")
