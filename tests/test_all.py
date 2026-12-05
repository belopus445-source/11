"""Stdlib-only tests: python -m unittest discover -s tests -v"""
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from masked_love_ai.assistant import export_reports, summarize_chats
from masked_love_ai.apicapture import extract_all, payload_skeleton
from masked_love_ai.brain import (build_system_prompt, clean_reply,
                                  detect_dead_chat, detect_media_message,
                                  detect_photo_request, detect_suspicious,
                                  detect_system_message, generate_reply_full,
                                  is_stop_message)
from masked_love_ai import config as config_module
from masked_love_ai.config import (APP_DIR, Config, GoalConfig,
                                   ensure_playwright_browsers_path,
                                   playwright_browsers_path,
                                   resolve_app_path)
from masked_love_ai.engine import BotEngine, apply_goal_action
from masked_love_ai.netprobe import (build_send_request, decode_ws_payload,
                                     learn_from_entry, replay_headers)
from masked_love_ai.supervisor import Supervisor
from masked_love_ai.cli import _ensure_utf8_stdio
from masked_love_ai.browser_bot import (MaskedLoveBrowser, chat_display, chat_key,
                                        chat_rows_from_nodes, has_message_input,
                                        is_chat_list_screen, is_loading, is_ui_label,
                                        merge_chat_rows, message_labels_from_nodes,
                                        parse_chat_row, pick_chat_tab, screen_state)
from masked_love_ai.websearch import detect_search_intent, parse_duckduckgo
from masked_love_ai.local_ai import (PRESETS, LocalAIClient, LocalAIError,
                                     pick_best_model)
from masked_love_ai.store import Store


class FakeOpenAIServer:
    """Minimal OpenAI-compatible fake for bionic/lmstudio/llama_cpp presets."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/v1/models":
                    self._send({"data": [{"id": "fake-model"}]})
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                outer.last_payload = payload
                if self.path == "/v1/chat/completions":
                    self._send({"choices": [{"message": {"content": "  Привет! Как дела?  "}}]})
                else:
                    self.send_response(404)
                    self.end_headers()

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.last_payload = None

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()


class TestBrain(unittest.TestCase):
    def test_system_prompt_contains_goal(self):
        goal = GoalConfig(goal="Найти собеседника для прогулок", persona="Я — Alex")
        prompt = build_system_prompt(goal)
        self.assertIn("Найти собеседника для прогулок", prompt)
        self.assertIn("Я — Alex", prompt)
        self.assertIn("400", prompt)

    def test_clean_reply_truncates(self):
        self.assertEqual(clean_reply('"Ответ: привет"', 400), "привет")
        long = "a " * 300
        self.assertLessEqual(len(clean_reply(long, 50)), 50)

    def test_stop_words(self):
        self.assertTrue(is_stop_message("стоп, не пиши"))
        self.assertFalse(is_stop_message("привет, как дела?"))


class TestLocalAI(unittest.TestCase):
    def test_openai_compat_chat_and_health(self):
        with FakeOpenAIServer() as fake:
            client = LocalAIClient("bionic", f"http://127.0.0.1:{fake.port}", "fake-model")
            ok, detail = client.health_check()
            self.assertTrue(ok, detail)
            self.assertEqual(client.list_models(), ["fake-model"])
            text = client.chat("system", "user")
            self.assertEqual(text, "Привет! Как дела?")
            self.assertEqual(fake.last_payload["model"], "fake-model")

    def test_unreachable_raises(self):
        client = LocalAIClient("ollama", "http://127.0.0.1:9", "m", timeout_sec=2.0)
        ok, _ = client.health_check()
        self.assertFalse(ok)
        with self.assertRaises(LocalAIError):
            client.chat("s", "u")

    def test_pick_best_model(self):
        self.assertIsNone(pick_best_model([]))
        self.assertIsNone(pick_best_model(["nomic-embed-text", "bge-large"]))
        self.assertEqual(pick_best_model(["nomic-embed-text", "qwen3:8b"]), "qwen3:8b")
        self.assertEqual(pick_best_model(["some-random-model", "llama3.1:8b"]), "llama3.1:8b")
        self.assertEqual(pick_best_model(["only-model"]), "only-model")
        with FakeOpenAIServer() as fake:
            client = LocalAIClient("bionic", f"http://127.0.0.1:{fake.port}", "whatever")
            self.assertEqual(client.auto_model(), "fake-model")

    def test_bionic_preset_and_v1_suffix(self):
        # Real Bionic (LM Studio Bionic) Local Model API lives on 1235,
        # and pasting its Base URL with or without /v1 must both work.
        self.assertEqual(PRESETS["bionic"], "http://127.0.0.1:1235")
        with_v1 = LocalAIClient("bionic", "http://127.0.0.1:1235/v1", "m")
        without_v1 = LocalAIClient("bionic", "http://127.0.0.1:1235", "m")
        self.assertEqual(with_v1._openai_base(), "http://127.0.0.1:1235/v1")
        self.assertEqual(without_v1._openai_base(), "http://127.0.0.1:1235/v1")


class TestStore(unittest.TestCase):
    def test_dedup_and_history(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            self.assertFalse(store.seen("c1", "them", "привет"))
            store.record("c1", "them", "привет")
            self.assertTrue(store.seen("c1", "them", "привет"))
            store.record("c1", "me", "привет!", replied=True)
            hist = store.history("c1")
            self.assertEqual([h["sender"] for h in hist], ["them", "me"])
            self.assertGreater(store.last_reply_ts("c1"), 0)
            self.assertEqual(store.replies_last_hour(), 1)
            store.close()


class TestPromptAndDetection(unittest.TestCase):
    def test_default_prompt_is_kristina(self):
        cfg = GoalConfig()
        for needle in ("Кристина", "19", "Раменках", "МГУ", "Ломоносова", "встретиться"):
            self.assertIn(needle, cfg.prompt)
        prompt = build_system_prompt(cfg)
        self.assertIn("Промт:", prompt)
        self.assertIn("Кристина", prompt)
        self.assertIn("Цель:", prompt)  # goal stays a separate field

    def test_detect_dead_chat(self):
        self.assertEqual(detect_dead_chat("Не хочу общаться, не пиши мне"), "refused")
        self.assertEqual(detect_dead_chat("Вы заблокированы"), "blocked")
        self.assertIsNone(detect_dead_chat("Привет! Как дела?"))


class TestChatSelection(unittest.TestCase):
    def test_can_reply_rules(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.upsert_chat("c1")
            store.record("c1", "them", "привет")          # they wrote first
            self.assertTrue(store.can_reply("c1"))
            store.record("c1", "me", "привет!", replied=True)  # we answered
            self.assertFalse(store.can_reply("c1"))       # now we wait
            self.assertTrue(store.awaiting_reply("c1"))
            store.record("c1", "them", "а что делаешь?")  # they answered
            self.assertTrue(store.can_reply("c1"))
            store.set_enabled("c1", False)                # operator disabled
            self.assertFalse(store.can_reply("c1"))
            store.set_enabled("c1", True)
            store.set_status("c1", "refused")             # dead chat
            self.assertFalse(store.can_reply("c1"))
            rows = store.list_chat_rows()
            self.assertEqual(rows[0]["status"], "refused")
            store.close()

    def test_assistant_summary(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.upsert_chat("c1", "Anna")
            store.record("c1", "them", "привет")
            text = summarize_chats(store)
            self.assertIn("Всего чатов: 1", text)
            self.assertIn("c1", text)
            store.close()


class FakeBrowser:
    def __init__(self, chats, messages):
        self._chats = chats
        self._messages = messages
        self.current = None
        self.sent = []
        self.deleted = []

    def _check_captcha(self):
        return False

    def list_chats(self):
        return self._chats

    def open_chat(self, chat):
        self.current = chat["chat_id"]

    def has_blocked_notice(self):
        return False

    def delete_current_chat(self):
        self.deleted.append(self.current)
        return True

    def read_messages(self):
        return list(self._messages.get(self.current, []))

    def send_message(self, text):
        self.sent.append((self.current, text))
        self._messages.setdefault(self.current, []).append({"sender": "me", "text": text})

    def screenshot_bytes(self):
        return b"PNGDATA"


class FakeClient:
    def chat(self, system, user):
        return "Ответ ИИ"


class TestEngine(unittest.TestCase):
    def test_reply_only_after_incoming_and_refusal_deletes(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            cfg = Config()
            cfg.bot.auto_send = True
            browser = FakeBrowser(
                [{"chat_id": "c1", "title": "Anna"}, {"chat_id": "c2", "title": "Bad"}],
                {"c1": [{"sender": "them", "text": "Привет!"}],
                 "c2": [{"sender": "them", "text": "Не хочу общаться"}]},
            )
            engine = BotEngine(cfg, store, browser, FakeClient())
            engine.poll_once()
            self.assertEqual(browser.sent, [("c1", "Ответ ИИ")])
            self.assertFalse(store.can_reply("c1"))  # waiting for her answer now
            engine.poll_once()                        # no new incoming -> no double text
            self.assertEqual(len(browser.sent), 1)
            self.assertEqual(store.get_chat("c2")["status"], "refused")
            self.assertEqual(browser.deleted, ["c2"])
            self.assertTrue(store.reports(limit=10))
            store.close()

    def _sync_engine(self, td):
        store = Store(Path(td) / "h.db")
        engine = BotEngine(Config(), store, FakeBrowser([], {}), FakeClient())
        return store, engine

    def test_stale_sem_chat_retired_when_api_active(self):
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._sync_engine(td)
            store.upsert_chat("sem:old", "Объявление — «Привет. Тебе скучно?)» 13:21")
            store.record("sem:old", "them", "Привет. Тебе скучно?)")
            chats = [{"chat_id": "api:7", "title": "Anna",
                      "preview": "Совсем другое сообщение"}]
            engine._sync_chat_registry(chats)
            self.assertEqual(store.get_chat("sem:old")["status"], "ignored")
            store.close()

    def test_sem_twin_superseded_by_substring(self):
        with tempfile.TemporaryDirectory() as td:
            store, engine = self._sync_engine(td)
            store.upsert_chat("sem:twin", "Объявление — «Привет. Тебе скучно?)» 13:21")
            store.record("sem:twin", "them", "Что-то ещё")
            chats = [{"chat_id": "api:9", "title": "Anna",
                      "preview": "Привет. Тебе скучно?)"}]
            engine._sync_chat_registry(chats)
            self.assertIsNone(store.get_chat("sem:twin"))
            store.close()


class TestNewFeatures(unittest.TestCase):
    def test_photo_media_suspicious_detection(self):
        self.assertTrue(detect_photo_request("Привет, скинь фото"))
        self.assertTrue(detect_media_message("[фото]"))
        self.assertTrue(detect_media_message("🎙 голосовое сообщение"))
        self.assertFalse(detect_media_message("привет, как дела"))
        sev, _reason = detect_suspicious("мне 16, а тебе?")
        self.assertEqual(sev, "high")
        sev2, _r2 = detect_suspicious("скинь телефон")
        self.assertEqual(sev2, "medium")
        self.assertIsNone(detect_suspicious("люблю гулять в парке"))

    def test_stall_prompt_and_goal_marker(self):
        cfg = GoalConfig()
        self.assertIn("затягивания", build_system_prompt(cfg, mode="stall").lower())
        self.assertIn("этап разговора 1", build_system_prompt(cfg, exchanges=0).lower())

        class MarkerClient:
            def chat(self, system, user):
                return "Хорошо, давай! [[GOAL_ACHIEVED: согласилась общаться дальше]]"
        reply, note = generate_reply_full(MarkerClient(), cfg, [], "давай")
        self.assertNotIn("GOAL_ACHIEVED", reply)
        self.assertEqual(note, "согласилась общаться дальше")

    def test_supervisor_fallbacks(self):
        class DeadClient:
            def chat(self, system, user):
                raise LocalAIError("offline")
        sup = Supervisor(DeadClient(), "цель")
        ok, _ = sup.validate_goal("c", [{"sender": "them", "text": "да, давай"}], "доклад")
        self.assertTrue(ok)
        ok2, _ = sup.validate_goal("c", [{"sender": "them", "text": "не знаю"}], "доклад")
        self.assertFalse(ok2)
        block, _ = sup.review_suspicion("c", "текст", "high", "причина")
        self.assertTrue(block)
        block2, _ = sup.review_suspicion("c", "текст", "medium", "причина")
        self.assertFalse(block2)

    def test_websearch_parse_and_intent(self):
        html_doc = ('<div class="result results_links"><h2 class="result__title">'
                    '<a class="result__a" href="https://example.com/a">Заголовок A</a></h2>'
                    '<a class="result__snippet">Сниппет A</a></div>'
                    '<div class="result results_links"><h2 class="result__title">'
                    '<a class="result__a" href="https://example.com/b">Заголовок B</a></h2>'
                    '<a class="result__snippet">Сниппет B</a></div>')
        results = parse_duckduckgo(html_doc)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["title"], "Заголовок A")
        self.assertTrue(detect_search_intent("поищи погоду на завтра"))
        self.assertFalse(detect_search_intent("как дела?"))

    def test_presence_goal_state_and_actions(self):
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            self.assertTrue(store.presence_active(25))  # no checkin yet -> active
            store.set_checkin(_time.time() - 26 * 60)
            self.assertFalse(store.presence_active(25))
            store.set_checkin()
            self.assertTrue(store.presence_active(25))
            store.upsert_chat("c9")
            store.set_goal_state("c9", "achieved_pending", "договорились")
            self.assertEqual(len(store.pending_goal_chats()), 1)
            apply_goal_action(store, "c9", "take_control")
            self.assertEqual(store.get_chat("c9")["status"], "manual")
            apply_goal_action(store, "c9", "continue")
            self.assertEqual(store.get_chat("c9")["status"], "active")
            self.assertEqual(store.pending_goal_chats(), [])
            count = export_reports(store, Path(td) / "rep.txt")
            self.assertGreaterEqual(count, 2)
            store.close()


class SmartClient:
    """Chat AI + supervisor in one fake."""

    def __init__(self):
        self.last_system = ""
        self.systems = []

    def chat(self, system, user):
        self.last_system = system
        self.systems.append(system)
        if "супервизор" in system:
            if "подозрительн" in system:
                return "МОЖНО\nвыглядит безопасно"
            return "ДА\nцель подтверждена перепиской"
        return "Договорились! [[GOAL_ACHIEVED: собеседник согласился]]"


class TestEngineGoals(unittest.TestCase):
    def _engine(self, td, browser, client, cfg=None):
        store = Store(Path(td) / "h.db")
        cfg = cfg or Config()
        cfg.bot.auto_send = True
        return BotEngine(cfg, store, browser, client), store

    def test_goal_validated_and_pending(self):
        with tempfile.TemporaryDirectory() as td:
            browser = FakeBrowser([{"chat_id": "c1", "title": "A"}],
                                  {"c1": [{"sender": "them", "text": "Привет"}]})
            engine, store = self._engine(td, browser, SmartClient())
            engine.poll_once()
            self.assertEqual(browser.sent[0][1], "Договорились!")  # marker stripped
            self.assertEqual(store.get_chat("c1")["goal_state"], "achieved_pending")
            self.assertTrue(any(r["kind"] == "goal" for r in store.reports()))
            store.close()

    def test_goal_timeout_switches_to_stall(self):
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            browser = FakeBrowser([], {})
            engine, store = self._engine(td, browser, SmartClient())
            store.upsert_chat("c1")
            store.set_goal_state("c1", "achieved_pending", "старая цель",
                                 ts=_time.time() - 10 * 60)
            engine.poll_once()
            self.assertEqual(store.get_chat("c1")["goal_state"], "stall")
            store.close()

    def test_presence_overdue_means_stall_mode(self):
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            client = SmartClient()
            browser = FakeBrowser([{"chat_id": "c1", "title": "A"}],
                                  {"c1": [{"sender": "them", "text": "Привет"}]})
            engine, store = self._engine(td, browser, client)
            store.set_checkin(_time.time() - 26 * 60)
            engine.poll_once()
            self.assertIn("затягивания", "\n".join(client.systems).lower())
            self.assertEqual(len(browser.sent), 1)  # dialogue continues, goal paused
            store.close()

    def test_photo_and_media_replies(self):
        with tempfile.TemporaryDirectory() as td:
            browser = FakeBrowser(
                [{"chat_id": "c1", "title": "A"}, {"chat_id": "c2", "title": "B"}],
                {"c1": [{"sender": "them", "text": "скинь фото"}],
                 "c2": [{"sender": "them", "text": "[фото]"}]})
            engine, store = self._engine(td, browser, FakeClient())
            engine.poll_once()
            sent = dict(browser.sent)
            # No canned "premium" reply anymore: the model itself answers
            # photo requests, following the operator's own prompt.
            self.assertEqual(sent["c1"], "Ответ ИИ")
            self.assertNotIn("премиум", sent["c1"])
            self.assertIn("не грузит", sent["c2"])
            store.close()

    def test_suspicious_high_blocks_offline(self):
        class DeadClient:
            def chat(self, system, user):
                raise LocalAIError("offline")
        with tempfile.TemporaryDirectory() as td:
            browser = FakeBrowser([{"chat_id": "c1", "title": "A"}],
                                  {"c1": [{"sender": "them", "text": "мне 16 лет"}]})
            engine, store = self._engine(td, browser, DeadClient())
            engine.poll_once()
            self.assertEqual(browser.sent, [])
            self.assertEqual(store.get_chat("c1")["status"], "blocked")
            store.close()


class _ZeroLocator:
    def count(self):
        return 0


class _ZeroPage:
    def locator(self, _sel):
        return _ZeroLocator()

    def wait_for_timeout(self, _ms):
        pass

    def inner_text(self, _sel):
        return ""


class TestLoginConfirm(unittest.TestCase):
    def test_manual_login_button_skips_selector_wait(self):
        browser = MaskedLoveBrowser.__new__(MaskedLoveBrowser)
        browser.selectors = {"chat_list": [".never-matches"]}
        browser._page = _ZeroPage()
        confirm = threading.Event()
        confirm.set()  # user pressed «✅ Я залогинился»
        with contextlib.redirect_stdout(io.StringIO()):
            browser.wait_for_login(timeout_sec=5, confirm_event=confirm)  # must return, not raise

    def test_stop_event_interrupts_login_wait(self):
        from masked_love_ai.browser_bot import BrowserBotError
        browser = MaskedLoveBrowser.__new__(MaskedLoveBrowser)
        browser.selectors = {"chat_list": [".never-matches"]}
        browser._page = _ZeroPage()
        stop = threading.Event()
        stop.set()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(BrowserBotError):
                browser.wait_for_login(timeout_sec=60, stop_event=stop)

    def test_engine_passes_login_event_to_browser(self):
        class RunBrowser:
            def __init__(self):
                self.confirm = None
                self.stop_event = None

            def start(self):
                pass

            def open_site(self):
                pass

            def wait_for_login(self, confirm_event=None, stop_event=None):
                self.confirm = confirm_event
                self.stop_event.set()

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            login_event = threading.Event()
            login_event.set()
            browser = RunBrowser()
            engine = BotEngine(Config(), store, browser, FakeClient(),
                               login_event=login_event)
            browser.stop_event = engine.stop_event
            engine.run()
            self.assertIs(browser.confirm, login_event)
            self.assertTrue(any(r["kind"] == "login_done" for r in store.reports()))
            store.close()


class TestFlutterSemantics(unittest.TestCase):
    # Real row shape captured from a live masked.love dump: the bot once
    # mistook the «Мои объявления» header for a chat and read list rows
    # as messages. These fixtures pin the correct behaviour.
    REAL_ROWS = [
        "и ищу человека с кем можно погулять, поговорить о жизни «Приветик» 20:57 1",
        "и ищу человека с кем можно погулять, поговорить о жизни «А какая разница?» 20:52 1",
        "и ищу человека с кем можно погулять, поговорить о жизни «Собеседник удалил чат» 19:06 0",
    ]
    NAV = [
        {"label": "Чат", "role": "button", "x": 10, "y": 820, "w": 100, "h": 40},
        {"label": "Добавить", "role": "button", "x": 180, "y": 820, "w": 100, "h": 40},
        {"label": "Профиль", "role": "button", "x": 340, "y": 820, "w": 100, "h": 40},
    ]

    def list_nodes(self):
        nodes = list(self.NAV)
        nodes.append({"label": "Мои объявления 20", "x": 0, "y": 96, "w": 460, "h": 44})
        for i, label in enumerate(self.REAL_ROWS):
            nodes.append({"label": label, "x": 0, "y": 150 + i * 92, "w": 460, "h": 84})
        return nodes

    def test_pick_chat_tab(self):
        tab = pick_chat_tab(self.list_nodes())
        self.assertIsNotNone(tab)
        self.assertEqual(tab["label"], "Чат")

    def test_parse_real_rows(self):
        parsed = [parse_chat_row(r) for r in self.REAL_ROWS]
        self.assertEqual([p["preview"] for p in parsed],
                         ["Приветик", "А какая разница?", "Собеседник удалил чат"])
        self.assertEqual([p["unread"] for p in parsed], [1, 1, 0])
        self.assertEqual(parsed[0]["time"], "20:57")
        self.assertTrue(all(p["ad"].startswith("и ищу человека") for p in parsed))
        keys = {chat_key(p) for p in parsed}
        self.assertEqual(len(keys), 3)  # distinct chats, distinct ids
        self.assertIn("«Приветик»", chat_display(parsed[0]))

    def test_header_is_not_a_chat(self):
        self.assertTrue(is_ui_label("Мои объявления 20"))
        self.assertIsNone(parse_chat_row("Мои объявления 20"))
        rows = chat_rows_from_nodes(self.list_nodes(), 460, 880)
        self.assertEqual(len(rows), 3)
        self.assertFalse(any("Мои объявления" in r["label"] for r in rows))

    def test_list_screen_guards(self):
        nodes = self.list_nodes()
        self.assertTrue(is_chat_list_screen(nodes))
        self.assertFalse(is_loading(nodes))
        # The list must never be read as a conversation.
        self.assertEqual(message_labels_from_nodes(nodes, 460, 880), [])
        self.assertTrue(is_loading([{"label": "Загрузка...", "x": 0, "y": 400, "w": 100, "h": 20}]))

    def test_open_chat_screen_messages(self):
        nodes = [
            {"label": "Мужчина, 30", "x": 60, "y": 40, "w": 200, "h": 30},
            {"label": "Привет!", "x": 20, "y": 200, "w": 120, "h": 30},
            {"label": "21:40", "x": 400, "y": 235, "w": 40, "h": 14},
            {"label": "Как дела?", "x": 20, "y": 260, "w": 160, "h": 30},
            {"label": "Напишите сообщение", "role": "textbox", "x": 20, "y": 810, "w": 400, "h": 44},
        ]
        self.assertFalse(is_chat_list_screen(nodes))
        self.assertTrue(has_message_input(nodes))
        self.assertEqual(message_labels_from_nodes(nodes, 460, 880),
                         ["Привет!", "Как дела?"])

    def test_chat_rows_from_split_pieces(self):
        # One row split into ad / «preview» / time / badge fragments.
        nodes = list(self.NAV) + [
            {"label": "Ищу человека для прогулок", "x": 70, "y": 118, "w": 300, "h": 18},
            {"label": "21:40", "x": 390, "y": 118, "w": 50, "h": 16},
            {"label": "«Привет, как дела?»", "x": 70, "y": 142, "w": 200, "h": 16},
            {"label": "1", "x": 425, "y": 142, "w": 16, "h": 16},
            {"label": "Ищу человека для прогулок", "x": 70, "y": 198, "w": 300, "h": 18},
            {"label": "20:15", "x": 390, "y": 198, "w": 50, "h": 16},
            {"label": "«Что делаешь?»", "x": 70, "y": 222, "w": 180, "h": 16},
        ]
        rows = chat_rows_from_nodes(nodes, 460, 880)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["preview"], "Привет, как дела?")
        self.assertEqual(rows[0]["unread"], 1)
        self.assertEqual(rows[1]["time"], "20:15")

    def test_chat_rows_from_loose_pieces(self):
        # Time embedded in the ad fragment; preview without «» quotes.
        nodes = list(self.NAV) + [
            {"label": "Ищу человека для прогулок 21:40", "x": 70, "y": 118, "w": 320, "h": 18},
            {"label": "Привет, как дела?", "x": 70, "y": 142, "w": 200, "h": 16},
            {"label": "1", "x": 425, "y": 142, "w": 16, "h": 16},
        ]
        rows = chat_rows_from_nodes(nodes, 460, 880)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["preview"], "Привет, как дела?")
        self.assertEqual(rows[0]["time"], "21:40")
        self.assertNotIn("21:40", rows[0]["ad"])

    def test_merge_chat_rows_across_scrolls(self):
        seen: dict = {}
        order: list = []
        top = chat_rows_from_nodes(self.list_nodes(), 460, 880)
        self.assertEqual(merge_chat_rows(seen, order, top), 3)
        # Scrolled snapshot: same rows (new coords) + one more below.
        extra = dict(top[0])
        extra["preview"] = "Ещё один"
        extra["cy"] = 700.0
        self.assertEqual(merge_chat_rows(seen, order, [top[1], extra]), 1)
        self.assertEqual(len(order), 4)
        self.assertEqual(seen[chat_key(top[1])]["cy"], top[1]["cy"])

    def test_search_box_on_list_is_not_a_composer(self):
        # Regression: the chat list's search field made the bot think it
        # was inside a chat; it then 'went back' off the list and could
        # not find a single chat row to open.
        nodes = self.list_nodes() + [
            {"label": "Поиск по сообщениям", "role": "textbox",
             "x": 16, "y": 64, "w": 428, "h": 40}]
        self.assertEqual(screen_state(nodes, 880), "list")
        self.assertFalse(has_message_input(nodes, 880))
        chat_nodes = [
            {"label": "Привет!", "x": 20, "y": 200, "w": 120, "h": 30},
            {"label": "Напишите сообщение", "role": "textbox",
             "x": 20, "y": 800, "w": 400, "h": 44}]
        self.assertEqual(screen_state(chat_nodes, 880), "chat")
        self.assertTrue(has_message_input(chat_nodes, 880))

    def test_back_prefers_chat_tab_over_history(self):
        browser = MaskedLoveBrowser.__new__(MaskedLoveBrowser)
        browser.selectors = {}
        browser.should_stop = None
        chat_nodes = [
            {"label": "Напишите сообщение", "role": "textbox",
             "x": 20, "y": 790, "w": 400, "h": 44},
            {"label": "Чат", "role": "button", "x": 10, "y": 820, "w": 100, "h": 40},
            {"label": "Добавить", "role": "button", "x": 180, "y": 820, "w": 100, "h": 40},
            {"label": "Профиль", "role": "button", "x": 340, "y": 820, "w": 100, "h": 40}]
        list_nodes = self.list_nodes()
        seq = [chat_nodes, chat_nodes, list_nodes, list_nodes, list_nodes]
        calls = {"go_back": 0, "clicks": []}

        class _Mouse:
            def click(self, x, y):
                calls["clicks"].append((x, y))

            def move(self, x, y):
                pass

            def wheel(self, x, y):
                pass

        class _Page:
            mouse = _Mouse()

            def evaluate(self, script):
                if "innerWidth" in script:
                    return [460, 880]
                return seq.pop(0) if seq else list_nodes

            def locator(self, sel):
                raise RuntimeError("no dom")

            def wait_for_timeout(self, ms):
                pass

            def go_back(self, **kw):
                calls["go_back"] += 1
        browser._page = _Page()
        self.assertTrue(browser._back_to_chats())
        self.assertEqual(calls["go_back"], 0)
        self.assertTrue(calls["clicks"])

    def test_engine_ignores_own_echo(self):
        class ReplyClient:
            def chat(self, system, user):
                return "Новый ответ"
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.record("c1", "me", "Старый мой ответ", replied=True)
            store.conn.execute("UPDATE messages SET ts = ts - 3600")
            store.conn.commit()
            browser = FakeBrowser(
                [{"chat_id": "c1", "title": "A"}],
                {"c1": [{"sender": "them", "text": "Старый мой ответ"},
                        {"sender": "them", "text": "А вот новое"}]})
            cfg = Config()
            cfg.bot.auto_send = True
            engine = BotEngine(cfg, store, browser, ReplyClient())
            engine.poll_once()
            self.assertEqual(browser.sent, [("c1", "Новый ответ")])
            store.close()


class TestChatRegistryFixes(unittest.TestCase):
    def test_reassign_chat_keeps_history_and_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.upsert_chat("sem:old", "Объявление — «Привет» 20:57")
            store.record("sem:old", "them", "Привет")
            store.record("sem:old", "me", "Здравствуй", replied=True)
            self.assertTrue(store.reassign_chat("sem:old", "sem:new"))
            self.assertIsNone(store.get_chat("sem:old"))
            self.assertIsNotNone(store.get_chat("sem:new"))
            # Hashes embed the chat id: dedupe must survive the move.
            self.assertTrue(store.seen("sem:new", "them", "Привет"))
            self.assertTrue(store.seen("sem:new", "me", "Здравствуй"))
            texts = [m["text"] for m in store.history("sem:new")]
            self.assertEqual(texts, ["Привет", "Здравствуй"])
            store.close()

    def test_delete_chat(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.upsert_chat("sem:header", "Мои объявления 20")
            store.record("sem:header", "them", "строка списка, не сообщение")
            store.delete_chat("sem:header")
            self.assertIsNone(store.get_chat("sem:header"))
            self.assertEqual(store.history("sem:header"), [])
            store.close()

    def test_engine_adopts_renamed_flutter_chat(self):
        # Person wrote again -> row id changed. History/settings must
        # move to the new id instead of starting a duplicate chat.
        class ReplyClient:
            def chat(self, system, user):
                return "Ответ на новое"
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.upsert_chat("sem:old", "Объявление — «Старое» 20:00")
            store.record("sem:old", "them", "Старое сообщение")
            store.set_enabled("sem:old", True)
            browser = FakeBrowser(
                [{"chat_id": "sem:new", "title": "Объявление — «Новое» 21:00"}],
                {"sem:new": [{"sender": "them", "text": "Старое сообщение"},
                             {"sender": "them", "text": "Новое сообщение"}]})
            cfg = Config()
            cfg.bot.auto_send = True
            cfg.bot.min_reply_interval_sec = 0
            engine = BotEngine(cfg, store, browser, ReplyClient())
            engine.poll_once()
            self.assertIsNone(store.get_chat("sem:old"))
            self.assertIsNotNone(store.get_chat("sem:new"))
            self.assertEqual(browser.sent, [("sem:new", "Ответ на новое")])
            store.close()

    def test_engine_removes_phantom_header_chat(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            store.upsert_chat("sem:Мои объявления 20", "Мои объявления 20")
            store.record("sem:Мои объявления 20", "them", "строка списка")
            browser = FakeBrowser(
                [{"chat_id": "sem:real", "title": "Объявление — «Привет» 20:57"}],
                {"sem:real": []})
            cfg = Config()
            cfg.bot.auto_send = True
            engine = BotEngine(cfg, store, browser, FakeClient())
            engine.poll_once()
            self.assertIsNone(store.get_chat("sem:Мои объявления 20"))
            self.assertIsNotNone(store.get_chat("sem:real"))
            store.close()

    def test_engine_skips_chat_that_did_not_open(self):
        class ClosedBrowser(FakeBrowser):
            def open_chat(self, chat):
                return False
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            browser = ClosedBrowser(
                [{"chat_id": "sem:x", "title": "T"}],
                {"sem:x": [{"sender": "them", "text": "Привет"}]})
            cfg = Config()
            cfg.bot.auto_send = True
            engine = BotEngine(cfg, store, browser, FakeClient())
            engine.poll_once()  # must not read messages nor send
            self.assertEqual(browser.sent, [])
            self.assertEqual(store.history("sem:x"), [])
            store.close()

    def test_engine_system_labels_are_not_messages(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            browser = FakeBrowser(
                [{"chat_id": "c1", "title": "A"}],
                {"c1": [{"sender": "them", "text": "Сегодня"},
                        {"sender": "them", "text": "Привет, я по объявлению"},
                        {"sender": "them", "text": "Собеседник в сети"}]})
            cfg = Config()
            cfg.bot.auto_send = True
            cfg.bot.min_reply_interval_sec = 0
            engine = BotEngine(cfg, store, browser, FakeClient())
            engine.poll_once()
            texts = [m["text"] for m in store.history("c1")]
            self.assertNotIn("Сегодня", texts)
            self.assertNotIn("Собеседник в сети", texts)
            self.assertIn("Привет, я по объявлению", texts)
            self.assertEqual(browser.sent, [("c1", "Ответ ИИ")])
            store.close()

    def test_engine_system_deleted_chat(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            browser = FakeBrowser(
                [{"chat_id": "c1", "title": "A"}],
                {"c1": [{"sender": "system", "text": "Собеседник удалил чат"}]})
            cfg = Config()
            cfg.bot.auto_send = True
            engine = BotEngine(cfg, store, browser, FakeClient())
            engine.poll_once()
            self.assertEqual((store.get_chat("c1") or {})["status"], "ignored")
            self.assertEqual(browser.sent, [])
            self.assertEqual(store.history("c1"), [])
            store.close()

    def test_engine_sends_screenshot_after_reply(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "h.db")
            shots: list = []
            browser = FakeBrowser(
                [{"chat_id": "c1", "title": "A"}],
                {"c1": [{"sender": "them", "text": "Привет"}]})
            cfg = Config()
            cfg.bot.auto_send = True
            cfg.bot.min_reply_interval_sec = 0
            engine = BotEngine(cfg, store, browser, FakeClient(),
                               on_screenshot=shots.append)
            engine.poll_once()
            self.assertEqual(browser.sent, [("c1", "Ответ ИИ")])
            self.assertEqual(shots, [b"PNGDATA"])
            store.close()

    def test_browser_close_calls_everything(self):
        import masked_love_ai.browser_bot as bb
        browser = MaskedLoveBrowser.__new__(MaskedLoveBrowser)
        calls = []

        class Fake:
            def __init__(self, name):
                self.name = name

            def close(self):
                calls.append(self.name)

            def stop(self):
                calls.append("pw")

        browser._page, browser._context = Fake("page"), Fake("context")
        browser._browser, browser._pw = Fake("browser"), Fake("pw-driver")
        browser.profile_dir = "/tmp/nonexistent-profile"
        browser.should_stop = None
        browser.close()
        self.assertEqual(calls, ["page", "context", "browser", "pw"])
        killed = []
        orig = bb.kill_browsers_for_profile
        bb.kill_browsers_for_profile = lambda p: killed.append(p) or 1
        try:
            browser.force_close()
        finally:
            bb.kill_browsers_for_profile = orig
        self.assertEqual(killed, ["/tmp/nonexistent-profile"])


class TestApiCapture(unittest.TestCase):
    CHAT_LIST = {"data": [
        {"id": 101, "user": {"id": 55, "name": "Anna"},
         "last_message": {"id": 900, "text": "Приветик",
                          "created_at": 1796139000, "user_id": 55},
         "unread_count": 2},
        {"id": 102, "user": {"id": 56, "name": "Миша"},
         "last_message": {"id": 901, "text": "Как дела?",
                          "created_at": 1796139500, "user_id": 56},
         "unread_count": 0}]}

    def test_chat_list_payload(self):
        r = extract_all(self.CHAT_LIST)
        self.assertEqual([(c["api_id"], c["title"], c["unread"]) for c in r["chats"]],
                         [("101", "Anna", 2), ("102", "Миша", 0)])
        self.assertEqual(r["chats"][0]["last_text"], "Приветик")
        bound = {cid: m for cid, m in r["messages"]}
        self.assertEqual(bound["101"]["text"], "Приветик")
        self.assertEqual(bound["101"]["sender"], "them")

    def test_senders_my_id_and_system(self):
        payload = {"me": {"id": 7, "name": "Крис"}, "messages": [
            {"id": 1, "chat_id": 101, "text": "Привет", "is_mine": False,
             "created_at": 1796140000},
            {"id": 2, "chat_id": 101, "text": "И тебе привет", "is_mine": True,
             "created_at": 1796140060},
            {"id": 3, "chat_id": 101, "text": "Снова я", "sender_id": 7,
             "created_at": 1796140100},
            {"id": 4, "chat_id": 101, "text": "Собеседник удалил чат",
             "type": "system", "created_at": 1796140200}]}
        r = extract_all(payload)
        self.assertEqual(r["my_ids"], {"7"})
        self.assertEqual([(m["sender"], m["text"]) for _, m in r["messages"]],
                         [("them", "Привет"), ("me", "И тебе привет"),
                          ("me", "Снова я"), ("system", "Собеседник удалил чат")])

    def test_url_chat_id_and_skeleton(self):
        r = extract_all([{"id": 5, "text": "Привет", "created_at": 1}],
                        url="https://masked.love/api/chats/101/messages")
        self.assertEqual(r["url_chat_id"], "101")
        shape = payload_skeleton({"a": {"b": [1, 2]}}, depth=4)
        self.assertEqual(shape, {"a": {"b": ["num"]}})

    def test_system_message_detection(self):
        for t in ("Сегодня", "Вчера", "20:57", "12 мая", "Собеседник удалил чат",
                  "Собеседник в сети", "прочитано"):
            self.assertTrue(detect_system_message(t), t)
        for t in ("Привет, как дела?", "Я была в сети магазинов вчера",
                  "Сегодня встретимся?", "Давай в 20:57 созвонимся"):
            self.assertFalse(detect_system_message(t), t)
        self.assertEqual(detect_dead_chat("Собеседник удалил чат"), "ignored")

    def _api_browser(self):
        browser = MaskedLoveBrowser.__new__(MaskedLoveBrowser)
        browser._api_chats, browser._api_messages = {}, {}
        browser._api_current, browser._my_ids = None, set()
        browser._api_shapes, browser.selectors = [], {}
        browser._learned = {"list": None, "messages": None, "send": None}
        browser._tpl_fails = {"list": 0, "messages": 0, "send": 0}
        browser._net_seen, browser._net_log = 0, []
        browser._current_chat = None
        browser._api_headers = {}
        browser.last_list_diagnostics = ""

        class _Page:
            def locator(self, sel):
                raise RuntimeError("no dom")

            def evaluate(self, script):
                return []
        browser._page = _Page()
        return browser

    def test_browser_ingest_list_and_read(self):
        browser = self._api_browser()
        browser._ingest(self.CHAT_LIST, "https://masked.love/api/chats")
        chats = browser.list_chats()
        self.assertEqual([c["chat_id"] for c in chats], ["api:101", "api:102"])
        self.assertEqual(chats[0]["title"], "Anna")
        self.assertEqual(chats[0]["unread"], 2)
        browser._ingest({"messages": [
            {"id": 1, "chat_id": 101, "text": "Как дела?", "is_mine": False,
             "created_at": 1796140100},
            {"id": 2, "chat_id": 101, "text": "Нормально", "is_mine": True,
             "created_at": 1796140200}]},
            "https://masked.love/api/chats/101/messages")
        browser._api_current = "101"
        msgs = browser.read_messages()
        self.assertEqual([(m["sender"], m["text"]) for m in msgs],
                         [("them", "Приветик"), ("them", "Как дела?"),
                          ("me", "Нормально")])

    def test_match_row_for_api_chat(self):
        browser = self._api_browser()
        rows = chat_rows_from_nodes(TestFlutterSemantics().list_nodes(), 460, 880)
        row = browser._match_row(
            {"api_id": "101", "preview": "А какая разница?", "title": "Миша"}, rows)
        self.assertIsNotNone(row)
        self.assertEqual(row["preview"], "А какая разница?")
        self.assertIsNone(browser._match_row(
            {"api_id": "999", "preview": "Нет такого", "title": "X"}, rows))


class TestNetprobe(unittest.TestCase):
    def test_decode_ws_payload(self):
        self.assertEqual(decode_ws_payload('42["message",{"a":1}]'),
                         ["message", {"a": 1}])
        self.assertEqual(decode_ws_payload('{"x": 1}'), {"x": 1})
        self.assertEqual(decode_ws_payload('0{"sid":"s"}'), {"sid": "s"})
        self.assertIsNone(decode_ws_payload("2"))
        self.assertIsNone(decode_ws_payload(""))

    def test_replay_headers_filters(self):
        h = replay_headers({"Authorization": "Bearer X", "Cookie": "a=b",
                            "X-App": "1", "Host": "x"})
        self.assertEqual(h, {"Authorization": "Bearer X", "X-App": "1"})

    def test_learn_and_build_send(self):
        learned = {"list": None, "messages": None, "send": None}
        found = extract_all(TestApiCapture.CHAT_LIST)
        self.assertTrue(learn_from_entry(
            learned, method="GET", url="https://x.test/api/chats",
            headers={"Authorization": "Bearer T"}, req_body_text="", found=found))
        self.assertEqual(learned["list"]["url"], "https://x.test/api/chats")
        self.assertEqual(learned["list"]["headers"], {"Authorization": "Bearer T"})
        found_m = extract_all(
            {"messages": [{"id": 1, "chat_id": 42, "text": "hi", "created_at": 1}]},
            url="https://x.test/api/chats/42/messages")
        self.assertTrue(learn_from_entry(
            learned, method="GET", url="https://x.test/api/chats/42/messages",
            headers={}, req_body_text="", found=found_m))
        self.assertIn("{id}", learned["messages"]["url"])
        self.assertTrue(learn_from_entry(
            learned, method="POST", url="https://x.test/api/chats/42/messages",
            headers={}, req_body_text='{"chat_id": 42, "text": "old"}', found=None))
        method, url, headers, body = build_send_request(learned["send"], "43", "Привет")
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://x.test/api/chats/43/messages")
        parsed = json.loads(body)
        self.assertEqual(parsed["text"], "Привет")
        self.assertEqual(parsed["chat_id"], 43)

    def _direct_browser(self):
        page = _FakeApiPage()
        browser = MaskedLoveBrowser.__new__(MaskedLoveBrowser)
        browser.selectors = {}
        browser._page = page
        browser.should_stop = None
        browser._current_chat = None
        browser._api_chats, browser._api_messages = {}, {}
        browser._api_current, browser._my_ids = None, set()
        browser._api_shapes = []
        browser._learned = {
            "list": {"method": "GET", "url": "https://x.test/api/chats",
                     "headers": {}},
            "messages": {"method": "GET",
                         "url": "https://x.test/api/chats/{id}/messages",
                         "headers": {}},
            "send": {"method": "POST",
                     "url": "https://x.test/api/chats/{id}/messages",
                     "headers": {}, "body": {"chat_id": 0, "text": ""},
                     "text_key": "text", "chat_key": "chat_id"}}
        browser._tpl_fails = {"list": 0, "messages": 0, "send": 0}
        browser._net_seen, browser._net_log = 0, []
        browser._api_headers = {"Authorization": "Bearer T"}
        browser.last_list_diagnostics = ""
        browser.last_open_diagnostics = ""
        browser._open_dump_done = False
        return browser, page

    def test_seeded_known_endpoints(self):
        browser, _page = self._direct_browser()
        browser._learned = {"list": None, "messages": None, "send": None}
        browser._learned_path = lambda: __import__("pathlib").Path(
            "/nonexistent-dir-xyz/api_endpoints.json")
        browser._load_learned()
        self.assertIn("api.masked.love/messenger/chats",
                      browser._learned["list"]["url"])
        self.assertIn("{id}", browser._learned["messages"]["url"])
        self.assertIsNone(browser._learned["send"])  # send never seeded

    def test_harvest_auth_from_storage(self):
        browser, _page = self._direct_browser()
        browser._api_headers = {}
        browser._harvest_auth()
        self.assertEqual(browser._api_headers.get("Authorization"),
                         "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig")
        self.assertIn("flutter.device_id",
                      browser._storage_keys["localStorage"])
        snap = browser.schema_snapshot()
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", json.dumps(snap))  # never leaks

    def test_schema_snapshot_is_redacted(self):
        browser, _page = self._direct_browser()
        snap = browser.schema_snapshot()
        blob = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("Bearer", blob)          # no token values
        self.assertNotIn("Приветик", blob)        # no message texts
        self.assertEqual(snap["api_header_names"], ["Authorization"])
        self.assertTrue(snap["probes"])
        self.assertTrue(all("{id}" in p["path"] or "chats" in p["path"]
                            for p in snap["probes"]))

    def test_direct_mode_no_screen_at_all(self):
        browser, page = self._direct_browser()
        chats = browser.list_chats()
        self.assertEqual([c["chat_id"] for c in chats], ["api:101", "api:102"])
        self.assertEqual(chats[0]["title"], "Anna")
        chat = {"chat_id": "api:101", "api_id": "101", "title": "Anna",
                "preview": "Приветик"}
        self.assertTrue(browser.open_chat(chat))
        msgs = browser.read_messages()
        self.assertEqual([(m["sender"], m["text"]) for m in msgs],
                         [("them", "Приветик"), ("them", "Привет"),
                          ("me", "И тебе привет")])
        browser.send_message("Ответ ИИ")
        posts = [f for f in page.fetches if f[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(json.loads(posts[0][2])["text"], "Ответ ИИ")
        self.assertEqual(json.loads(posts[0][2])["chat_id"], 101)
        self.assertEqual(page.clicks, [])  # the screen was never touched


class _FakeApiPage:
    """Page stub whose evaluate() plays the site's API."""

    def __init__(self):
        self.fetches = []
        self.clicks = []

        class _Mouse:
            def click(_s, x, y):
                self.clicks.append((x, y))

            def move(_s, x, y):
                pass

            def wheel(_s, x, y):
                pass
        self.mouse = _Mouse()

    def evaluate(self, script, arg=None):
        if "localStorage" in script:
            return {"ls": {"flutter.access_token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"},
                    "ss": {}, "lsKeys": ["flutter.access_token",
                                         "flutter.device_id"], "ssKeys": []}
        if "__mlNet" in script:
            return []
        if "innerWidth" in script:
            return [460, 880]
        if "await fetch" in script:
            method, url, headers, body = arg
            self.fetches.append((method, url, body))
            if url.endswith("/chats"):
                return {"status": 200, "text": json.dumps(TestApiCapture.CHAT_LIST)}
            if "/messages" in url and method == "POST":
                text = json.loads(body)["text"]
                return {"status": 200, "text": json.dumps(
                    {"id": 500, "chat_id": 101, "text": text, "is_mine": True,
                     "created_at": 1796140300})}
            if "/messages" in url:
                return {"status": 200, "text": json.dumps({"messages": [
                    {"id": 1, "chat_id": 101, "text": "Привет", "is_mine": False,
                     "created_at": 1796140100},
                    {"id": 2, "chat_id": 101, "text": "И тебе привет",
                     "is_mine": True, "created_at": 1796140200}]})}
            return {"status": 404, "text": ""}
        return []

    def locator(self, sel):
        class _Loc:
            def count(self):
                return 0

            @property
            def first(self):
                return self
        return _Loc()

    def wait_for_timeout(self, ms):
        pass

    def on(self, *a, **kw):
        pass


class TestConfig(unittest.TestCase):
    def test_utf8_stdio_reconfigure(self):
        # Frozen exe on en-US Windows gets cp1252 stdio; Russian prints
        # must not crash when stdout is piped to a file/CI log.
        wrapper = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        _ensure_utf8_stdio([wrapper])
        self.assertEqual(wrapper.encoding.lower(), "utf-8")
        wrapper.write("Скачиваю Chromium")
        wrapper.flush()

    def test_defaults_valid(self):
        cfg = Config()
        # default goal is non-empty, so validation passes out of the box
        self.assertEqual(cfg.validate(), [])

    def test_empty_goal_invalid(self):
        cfg = Config()
        cfg.goal.goal = "   "
        self.assertTrue(any("goal" in e for e in cfg.validate()))

    def test_resolve_app_path(self):
        # Relative bot paths (data/...) must land next to the exe/app,
        # absolute paths stay untouched. Critical for the frozen exe,
        # which may be launched from any working directory.
        resolved = Path(resolve_app_path("data/history.db"))
        self.assertTrue(resolved.is_absolute())
        self.assertEqual(resolved, APP_DIR / "data" / "history.db")
        absolute = str(APP_DIR / "x.db")
        self.assertEqual(resolve_app_path(absolute), absolute)

    def test_playwright_browsers_path_is_stable(self):
        # Regression test for the frozen-exe error:
        # "Executable doesn't exist at C:\\TEMP\\_MEI...\\.local-browsers\\..."
        # A custom path is respected; the special value "0" (which points
        # into PyInstaller's temporary _MEI folder) must be overridden
        # with the stable per-user cache used by install-browser too.
        with tempfile.TemporaryDirectory() as td:
            custom = str(Path(td) / "custom-browsers")
            with patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": custom}):
                self.assertEqual(str(playwright_browsers_path()), custom)
                ensured = ensure_playwright_browsers_path()
                self.assertEqual(str(ensured), custom)
                self.assertTrue(ensured.is_dir())
                self.assertEqual(os.environ["PLAYWRIGHT_BROWSERS_PATH"], custom)
            fake_local = str(Path(td) / "Local")
            env = {"PLAYWRIGHT_BROWSERS_PATH": "0", "LOCALAPPDATA": fake_local}
            with patch.dict(os.environ, env), patch.object(config_module.sys, "platform", "win32"):
                resolved = playwright_browsers_path()
                self.assertEqual(resolved.name, "ms-playwright")
                self.assertNotIn("_MEI", str(resolved))
                self.assertNotIn(".local-browsers", str(resolved))


if __name__ == "__main__":
    unittest.main()
