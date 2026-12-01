"""Bot engine: one polling cycle over masked.love chats.

Rules implemented here (configurable via the GUI / store):
- Serve only chats the operator enabled. Blocked / refused / ignored /
  manual chats are removed from service automatically.
- Write only to people who wrote first or answered us: if our message
  was the last one, we wait for their reply (no double-text).
- Goal pursuit is gradual (stages in brain.py). When the chat AI reports
  the goal as achieved ([[GOAL_ACHIEVED: ...]]), the supervisor (main AI)
  validates it; only then is the operator notified with action buttons.
  No reaction within goal_timeout_min -> that chat stalls (chats on,
  goal pursuit off) until the operator picks an action.
- Presence: the operator checks in every presence_interval_min minutes.
  Overdue -> ALL chats stall. Check-in resumes the goal.
- Photo requests have no canned reply — the model answers them from
  the operator's own prompt. Incoming photo/voice placeholders get an
  "it doesn't load, bad internet" reply.
- Suspicious chats (scams, minors, threats, data fishing) are reviewed
  by the supervisor: block or continue.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .brain import (MEDIA_REPLY, detect_dead_chat, detect_media_message,
                    detect_suspicious, fallback_reply, generate_reply_full)
from .config import Config
from .local_ai import LocalAIClient, LocalAIError
from .store import Store
from .supervisor import Supervisor
from .websearch import detect_search_intent, format_results, search

log = logging.getLogger(__name__)

ApproveFn = Callable[[str, str, str], "str | None"]   # (chat_id, incoming, draft) -> final text or None
EventFn = Callable[[str, str, str], None]            # (kind, chat_id, text)

DEAD_STATUSES = ("blocked", "refused", "ignored", "manual")


def apply_goal_action(store: Store, chat_id: str, action: str) -> str:
    """Operator's choice on a goal-achieved chat. Returns report text."""
    if action == "block":
        store.set_status(chat_id, "blocked")
        store.set_goal_state(chat_id, "none")
        text = f"Чат {chat_id}: ты выбрал «заблокировать человека» — чат удалён из обслуживания."
    elif action == "take_control":
        store.set_status(chat_id, "manual")
        store.set_goal_state(chat_id, "none")
        text = f"Чат {chat_id}: контроль передан тебе, ИИ в этот чат не пишет."
    elif action == "continue":
        store.set_status(chat_id, "active")
        store.set_goal_state(chat_id, "none")
        text = f"Чат {chat_id}: продолжаю разговор и выполнение цели."
    else:
        return f"Неизвестное действие: {action}"
    store.add_report(text, chat_id=chat_id, kind="action")
    return text


class BotEngine:
    def __init__(self, cfg: Config, store: Store, browser, client: LocalAIClient,
                 approve: ApproveFn | None = None, on_event: EventFn | None = None,
                 stop_event: threading.Event | None = None, supervisor: Supervisor | None = None,
                 login_event: threading.Event | None = None):
        self.cfg = cfg
        self.store = store
        self.browser = browser
        self.client = client
        self.approve = approve
        self.on_event = on_event
        self.stop_event = stop_event or threading.Event()
        self.login_event = login_event or threading.Event()
        self.supervisor = supervisor or Supervisor(client, cfg.goal.goal)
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

    def _dead_chat(self, chat_id: str, status: str, extra: str = "") -> None:
        self.store.set_status(chat_id, status)
        deleted = False
        try:
            deleted = bool(self.browser.delete_current_chat())
        except Exception:
            deleted = False
        why = "меня заблокировали" if status == "blocked" else "собеседник отказался от общения"
        where = "на сайте" if deleted else "из списка обслуживания (кнопка удаления на сайте не найдена)"
        suffix = f" {extra}" if extra else ""
        self.emit(status, chat_id, f"Чат {chat_id}: {why} — чат удалён {where}, больше не обслуживается.{suffix}")

    # -- presence / timers ------------------------------------------------------
    def _housekeeping(self) -> bool:
        """Presence transitions + goal timeouts. Returns True if globally paused."""
        store, cfg = self.store, self.cfg
        if store.last_checkin() is None:
            store.set_checkin()
        active = store.presence_active(cfg.bot.presence_interval_min)
        state = store.get_meta("presence_state", "active")
        if not active and state != "overdue":
            store.set_meta("presence_state", "overdue")
            self.emit("presence", "",
                      f"⏰ Ты не отмечался больше {cfg.bot.presence_interval_min} мин — "
                      "все ИИ переведены в режим затягивания разговора (цель на паузе). "
                      "Нажми «Я тут», когда вернёшься.")
        if active and state == "overdue":
            store.set_meta("presence_state", "active")
            self.emit("presence", "", "✅ Ты вернулся — снова выполняю цель по всем чатам.")
        for row in store.pending_goal_chats():
            if time.time() - row["goal_ts"] > cfg.bot.goal_timeout_min * 60:
                store.set_goal_state(row["chat_id"], "stall", row["goal_note"])
                self.emit("stall", row["chat_id"],
                          f"Чат {row['chat_id']}: нет твоей реакции за {cfg.bot.goal_timeout_min} мин "
                          "после достижения цели — ИИ затягивает разговор и цель не выполняет, "
                          "пока ты не выберешь действие.")
        return store.get_meta("bot_paused", "0") == "1"

    def _mode_for(self, chat_id: str) -> str:
        if not self.store.presence_active(self.cfg.bot.presence_interval_min):
            return "stall"
        row = self.store.get_chat(chat_id) or {}
        if row.get("goal_state") in ("stall", "achieved_pending"):
            return "stall"
        return "goal"

    # -- one cycle ------------------------------------------------------------
    def poll_once(self) -> None:
        browser, store, cfg = self.browser, self.store, self.cfg
        if self._housekeeping():
            return
        if browser._check_captcha():
            self.emit("captcha", "", "Капча/проверка на сайте — реши её вручную в окне браузера.")
            return
        chats = browser.list_chats()
        if not chats:
            if not self._warned_empty:
                dump = getattr(browser, "dump_debug", None)
                if callable(dump):
                    try:
                        dump("chat list empty")
                    except Exception:
                        pass
                diag = getattr(browser, "last_list_diagnostics", "")
                suffix = f" Диагностика: {diag}" if diag else ""
                self.emit("warn", "", "Список чатов не найден. "
                                      "Снимок страницы и семантика сохранены в data/debug." + suffix)
                self._warned_empty = True
            return
        self._warned_empty = False

        for chat in chats:
            if self.stop_event.is_set():
                return
            chat_id = chat["chat_id"]
            store.upsert_chat(chat_id, chat.get("title", ""))
            row = store.get_chat(chat_id) or {}
            if row.get("status") in DEAD_STATUSES:
                continue                      # removed from service / manual control
            if not row.get("enabled", 1):
                continue                      # operator disabled this chat
            if store.replies_last_hour() >= cfg.bot.max_replies_per_hour:
                self.emit("limit", chat_id, f"Лимит {cfg.bot.max_replies_per_hour} ответов/час — пауза.")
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
                if store.seen(chat_id, "me", msg["text"]):
                    continue  # our own message mirrored back (Flutter semantics)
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
                self.emit("wait", chat_id, f"Чат {chat_id}: ждём ответа собеседника, повторно не пишем.")
                continue

            incoming = new_incoming[-1]
            history = store.history(chat_id)
            goal_note: str | None = None
            if detect_media_message(incoming):
                draft = MEDIA_REPLY
            else:
                # Photo requests ("скинь фото") intentionally have NO canned
                # reply: they go to the model, which answers according to
                # whatever the operator wrote in their own prompt.
                suspicious = detect_suspicious(incoming)
                if suspicious:
                    severity, reason = suspicious
                    block, why = self.supervisor.review_suspicion(chat_id, incoming, severity, reason)
                    if block:
                        self._dead_chat(chat_id, "blocked", extra=f"Причина: {why}")
                        continue
                    self.emit("suspicious", chat_id,
                              f"⚠️ Чат {chat_id}: подозрительное сообщение ({reason}). "
                              f"Главный ИИ решил продолжать: {why}")
                search_context = ""
                if cfg.bot.web_search and detect_search_intent(incoming):
                    results = search(incoming)
                    if results:
                        search_context = format_results(results)
                        self.emit("search", chat_id,
                                  f"Чат {chat_id}: ИИ поискал в интернете по запросу «{incoming[:50]}».")
                try:
                    draft, goal_note = generate_reply_full(
                        self.client, cfg.goal, history, incoming,
                        mode=self._mode_for(chat_id), search_context=search_context)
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
            if goal_note:
                self._handle_goal(chat_id, goal_note)

    def _handle_goal(self, chat_id: str, note: str) -> None:
        self.store.set_goal_state(chat_id, "achieved_pending", note)
        valid, reason = self.supervisor.validate_goal(chat_id, self.store.history(chat_id), note)
        if valid:
            self.emit("goal", chat_id,
                      f"🎯 ЦЕЛЬ ДОСТИГНУТА в чате {chat_id}: {note}. "
                      f"Главный ИИ проверил: {reason}. "
                      f"У тебя {self.cfg.bot.goal_timeout_min} мин выбрать: "
                      "заблокировать человека / взять контроль себе / продолжать разговор. "
                      "Потом ИИ начнёт затягивать разговор без выполнения цели.")
        else:
            self.store.set_goal_state(chat_id, "none")
            self.emit("info", chat_id,
                      f"Чат {chat_id}: чат-ИИ доложил о достижении цели («{note}»), "
                      f"но главный ИИ не подтвердил: {reason}. Продолжаю как обычно.")

    # -- main loop --------------------------------------------------------------
    def run(self) -> None:
        self.browser.start()
        try:
            self.browser.open_site()
            self.emit("login_wait", "",
                      "Войди в аккаунт в открывшемся окне браузера. "
                      "Если программа сама не увидит вход — нажми кнопку «✅ Я залогинился» во вкладке «Бот и лог».")
            self.browser.wait_for_login(confirm_event=self.login_event,
                                        stop_event=self.stop_event)
            self.emit("login_done", "", "Вход подтверждён, запускаю мониторинг чатов.")
            while not self.stop_event.is_set():
                self.poll_once()
                self.stop_event.wait(self.cfg.bot.poll_interval_sec)
        except Exception:
            if not self.stop_event.is_set():
                raise
        finally:
            self.browser.close()
            self.emit("info", "", "Бот остановлен.")
