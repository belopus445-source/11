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
                    detect_suspicious, detect_system_message, fallback_reply,
                    generate_reply_full)
from .browser_bot import is_ui_label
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
    title = (store.get_chat(chat_id) or {}).get("title") or chat_id
    if action == "block":
        store.set_status(chat_id, "blocked")
        store.set_goal_state(chat_id, "none")
        text = f"Чат «{title}»: ты выбрал «заблокировать человека» — чат удалён из обслуживания."
    elif action == "take_control":
        store.set_status(chat_id, "manual")
        store.set_goal_state(chat_id, "none")
        text = f"Чат «{title}»: контроль передан тебе, ИИ в этот чат не пишет."
    elif action == "continue":
        store.set_status(chat_id, "active")
        store.set_goal_state(chat_id, "none")
        text = f"Чат «{title}»: продолжаю разговор и выполнение цели."
    else:
        return f"Неизвестное действие: {action}"
    store.add_report(text, chat_id=chat_id, kind="action")
    return text


class BotEngine:
    def __init__(self, cfg: Config, store: Store, browser, client: LocalAIClient,
                 approve: ApproveFn | None = None, on_event: EventFn | None = None,
                 stop_event: threading.Event | None = None, supervisor: Supervisor | None = None,
                 login_event: threading.Event | None = None,
                 on_screenshot=None, screenshot_event: threading.Event | None = None):
        self.cfg = cfg
        self.store = store
        self.browser = browser
        self.client = client
        self.approve = approve
        self.on_event = on_event
        self.on_screenshot = on_screenshot
        self.screenshot_event = screenshot_event
        self.stop_event = stop_event or threading.Event()
        self.login_event = login_event or threading.Event()
        self.supervisor = supervisor or Supervisor(client, cfg.goal.goal)
        self._warned_empty = False
        self._open_warned: set[str] = set()
        self._poll_errors = 0
        self._api_status_done = False
        self._api_ready_done = False
        self._schema_dump_done = False

    def _snap(self) -> None:
        """Send a live-site screenshot to the GUI (worker thread only)."""
        if self.on_screenshot is None:
            return
        fn = getattr(self.browser, "screenshot_bytes", None)
        if not callable(fn):
            return
        try:
            data = fn()
            if data:
                self.on_screenshot(data)
        except Exception:
            pass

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
        why = {"blocked": "меня заблокировали",
               "ignored": "собеседник удалил чат"}.get(status, "собеседник отказался от общения")
        where = "на сайте" if deleted else "из списка обслуживания (кнопка удаления на сайте не найдена)"
        suffix = f" {extra}" if extra else ""
        title = (self.store.get_chat(chat_id) or {}).get("title") or chat_id
        self.emit(status, chat_id, f"Чат «{title}»: {why} — чат удалён {where}, больше не обслуживается.{suffix}")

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

    def _sync_chat_registry(self, chats: list[dict]) -> None:
        """Keep the local registry sane after a successful listing.

        - Phantom 'chats' created from UI chrome (the «Мои объявления»
          header was once detected as a chat) are removed locally when
          we never wrote there — they are page furniture, not people.
        - Flutter row ids change when a new message lands (the id is
          derived from the last message). A vanished id + a brand-new
          id in the same listing is the same conversation: move its
          history and settings to the new id.
        """
        store = self.store
        current = {c["chat_id"] for c in chats}
        for row in store.list_chat_rows():
            cid = row["chat_id"]
            if (cid.startswith("sem:") and cid not in current
                    and is_ui_label(row.get("title") or "")
                    and not store.has_outgoing(cid)):
                store.delete_chat(cid)
                self.emit("info", cid,
                          f"Убрал из списка ложный «чат» (это заголовок интерфейса, не человек): "
                          f"{row.get('title')}")
        # API ids supersede semantics ids for the same conversation:
        # match by last-message text and move history/settings over, so
        # operator toggles survive the switch to the reliable reader.
        api_chats = [c for c in chats if c["chat_id"].startswith("api:")]
        if api_chats:
            for row in store.list_chat_rows():
                cid = row["chat_id"]
                if not cid.startswith("sem:") or cid in current:
                    continue
                last = (row.get("last_text") or "").strip()
                haystacks = [last, row.get("title") or ""]
                matched = False
                for c in api_chats:
                    prev = (c.get("preview") or "").strip()
                    if not prev or len(prev) < 6:
                        continue
                    # The screen-era title often CONTAINS the raw preview
                    # («... — «Привет. Тебе скучно?)» 13:21»), so a plain
                    # substring match catches twins prefix rules miss.
                    if prev[:40] == last[:40] or prev.startswith(last[:25]) \
                            or any(prev in h or prev[:30] in h
                                   for h in haystacks if h):
                        if store.reassign_chat(cid, c["chat_id"]):
                            log.info("Chat %s superseded by API id %s",
                                     cid, c["chat_id"])
                        matched = True
                        break
                if not matched and row.get("status") == "active":
                    # Screen-era leftover the API no longer returns: it
                    # can never be opened again (its twin/absence is
                    # already handled via API), so stop servicing it
                    # instead of failing to open it every cycle.
                    store.set_status(cid, "ignored")
                    self.emit("info", cid,
                              "Отключил старый экранный чат (API его больше "
                              "не показывает — обслуживается его API-версия "
                              f"или диалога нет): {row.get('title')}")
        unknown = [c for c in chats if c["chat_id"].startswith("sem:")
                   and store.get_chat(c["chat_id"]) is None]
        if not unknown:
            return
        vanished = [r for r in store.list_chat_rows()
                    if r["chat_id"].startswith("sem:")
                    and r["chat_id"] not in current
                    and r.get("status") == "active"]
        vanished.sort(key=lambda r: r.get("updated_ts", 0), reverse=True)
        for chat, old in zip(unknown, vanished):
            if store.reassign_chat(old["chat_id"], chat["chat_id"]):
                log.info("Chat renamed %s -> %s (new last message)",
                         old["chat_id"], chat["chat_id"])

    def _report_api_status(self) -> None:
        """Tell the operator once how reading works ('by code' vs screen)."""
        status = getattr(self.browser, "api_status", None)
        if callable(status) and not self._api_status_done:
            self._api_status_done = True
            try:
                self.emit("info", "", "Чтение данных — " + status())
            except Exception:
                pass
        ready = getattr(self.browser, "api_ready", None)
        if callable(ready) and not self._api_ready_done:
            try:
                if ready():
                    self._api_ready_done = True
                    self.emit("info", "", "✅ API сайта изучено полностью: читаю "
                                          "и отвечаю ПО КОДУ, без сканирования экрана.")
            except Exception:
                pass

    # -- one cycle ------------------------------------------------------------
    def poll_once(self) -> None:
        browser, store, cfg = self.browser, self.store, self.cfg
        if self._housekeeping():
            return
        if browser._check_captcha():
            self.emit("captcha", "", "Капча/проверка на сайте — реши её вручную в окне браузера.")
            return
        chats = browser.list_chats()
        if self.stop_event.is_set():
            return
        self._report_api_status()
        if chats and not self._schema_dump_done:
            # One redacted logged-in schema snapshot per run — the file
            # the operator can safely share for API debugging.
            self._schema_dump_done = True
            writer = getattr(self.browser, "write_api_schema", None)
            if callable(writer):
                try:
                    path = writer()
                    self.emit("info", "", f"Слепок схемы API (обезличенный) "
                                          f"сохранён: {path} — его можно прислать для отладки.")
                except Exception:
                    pass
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
        self._sync_chat_registry(chats)

        for chat in chats:
            if self.stop_event.is_set():
                return
            chat_id = chat["chat_id"]
            display = (chat.get("title") or "").strip() or chat_id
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

            if browser.open_chat(chat) is False:
                if chat_id not in self._open_warned:
                    self._open_warned.add(chat_id)
                    diag = getattr(browser, "last_open_diagnostics", "")
                    suffix = f" Диагностика: {diag}" if diag else ""
                    self.emit("warn", chat_id,
                              f"Не удалось открыть чат «{display}» — пропускаю его в этом цикле.{suffix}")
                continue
            if browser.has_blocked_notice():
                self._dead_chat(chat_id, "blocked")
                continue

            new_incoming: list[str] = []
            dead: str | None = None
            for msg in browser.read_messages():
                if msg.get("sender") == "system":
                    # Site service event (API): only a dead-chat signal
                    # matters; it is never recorded as anyone's words.
                    dead = detect_dead_chat(msg["text"])
                    if dead:
                        break
                    continue
                if msg["sender"] != "them":
                    store.record(chat_id, "me", msg["text"], replied=True)
                    continue
                if store.seen(chat_id, "me", msg["text"]):
                    continue  # our own message mirrored back (Flutter semantics)
                dead = detect_dead_chat(msg["text"])
                if dead:
                    break
                if detect_system_message(msg["text"]):
                    continue  # date dividers, 'deleted chat', read marks
                if not store.seen(chat_id, "them", msg["text"]):
                    store.record(chat_id, "them", msg["text"])
                    new_incoming.append(msg["text"])
            if dead:
                self._dead_chat(chat_id, dead)
                continue
            if not new_incoming:
                continue
            if not store.can_reply(chat_id):
                self.emit("wait", chat_id, f"Чат «{display}»: ждём ответа собеседника, повторно не пишем.")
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
                self.emit("draft", chat_id, f"Чат «{display}»: черновик не отправлен: {draft}")
                continue
            if final is None:
                self.emit("skip", chat_id, f"Чат «{display}»: ответ пропущен оператором.")
                continue

            browser.send_message(final)
            self._snap()  # GUI live view: our reply is on the site now
            store.record(chat_id, "me", final, replied=True)
            store.mark_replied(chat_id, "them", incoming)
            self.emit("sent", chat_id, f"Чат «{display}»: «{incoming[:40]}» → «{final[:60]}»")
            if goal_note:
                self._handle_goal(chat_id, goal_note)

    def _handle_goal(self, chat_id: str, note: str) -> None:
        title = (self.store.get_chat(chat_id) or {}).get("title") or chat_id
        self.store.set_goal_state(chat_id, "achieved_pending", note)
        valid, reason = self.supervisor.validate_goal(chat_id, self.store.history(chat_id), note)
        if valid:
            self.emit("goal", chat_id,
                      f"🎯 ЦЕЛЬ ДОСТИГНУТА в чате «{title}»: {note}. "
                      f"Главный ИИ проверил: {reason}. "
                      f"У тебя {self.cfg.bot.goal_timeout_min} мин выбрать: "
                      "заблокировать человека / взять контроль себе / продолжать разговор. "
                      "Потом ИИ начнёт затягивать разговор без выполнения цели.")
        else:
            self.store.set_goal_state(chat_id, "none")
            self.emit("info", chat_id,
                      f"Чат «{title}»: чат-ИИ доложил о достижении цели («{note}»), "
                      f"но главный ИИ не подтвердил: {reason}. Продолжаю как обычно.")

    # -- main loop --------------------------------------------------------------
    def run(self) -> None:
        try:  # let browser waits abort instantly on Stop
            self.browser.should_stop = self.stop_event.is_set
        except Exception:
            pass
        try:
            self.browser.start()
            self.browser.open_site()
            self.emit("login_wait", "",
                      "Войди в аккаунт в открывшемся окне браузера. "
                      "Если программа сама не увидит вход — нажми кнопку «✅ Я залогинился» во вкладке «Бот и лог».")
            self.browser.wait_for_login(confirm_event=self.login_event,
                                        stop_event=self.stop_event)
            self.emit("login_done", "", "Вход подтверждён, запускаю мониторинг чатов.")
            self._snap()
            while not self.stop_event.is_set():
                try:
                    self.poll_once()
                except Exception as e:
                    # A transient page/AI error must not kill the bot.
                    self._poll_errors += 1
                    log.exception("poll_once failed (%s)", self._poll_errors)
                    if self._poll_errors == 1 or self._poll_errors % 10 == 0:
                        self.emit("warn", "", f"Ошибка цикла мониторинга: {e} — продолжаю работу.")
                self._snap()
                deadline = time.time() + self.cfg.bot.poll_interval_sec
                while time.time() < deadline and not self.stop_event.is_set():
                    if self.screenshot_event is not None and self.screenshot_event.is_set():
                        self.screenshot_event.clear()
                        self._snap()
                    self.stop_event.wait(1)
        except Exception:
            if not self.stop_event.is_set():
                raise
        finally:
            try:
                self.browser.close()
            except Exception:
                pass
            self.emit("info", "", "Бот остановлен.")
