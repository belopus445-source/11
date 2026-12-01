"""Stdlib-only tests: python -m unittest discover -s tests -v"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from masked_love_ai.assistant import summarize_chats
from masked_love_ai.brain import (build_system_prompt, clean_reply,
                                  detect_dead_chat, is_stop_message)
from masked_love_ai.config import APP_DIR, Config, GoalConfig, resolve_app_path
from masked_love_ai.engine import BotEngine
from masked_love_ai.local_ai import PRESETS, LocalAIClient, LocalAIError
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


class TestConfig(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
