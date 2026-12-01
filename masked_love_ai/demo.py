"""Demo mode: fake inbox + real (or fake) local AI. No account needed."""
from __future__ import annotations

import logging
import time

from .brain import generate_reply, fallback_reply
from .config import Config, resolve_app_path
from .local_ai import LocalAIClient, LocalAIError
from .store import Store

log = logging.getLogger(__name__)

FAKE_INBOX = [
    ("chat-anna", "Привет! Видела твою анкету, расскажи о себе 🙂"),
    ("chat-mike", "Hi! What are you looking for here?"),
    ("chat-katya", "Привет, ты из моего города?"),
    ("chat-anna", "А чем занимаешься по жизни?"),
]


def seed_demo_chats(store: Store) -> None:
    """Fill the store with example chats so the GUI has something to show."""
    store.upsert_chat("chat-anna", "Anna")
    store.record("chat-anna", "them", "Привет! Видела твою анкету, расскажи о себе 🙂")
    store.upsert_chat("chat-mike", "Mike")
    store.record("chat-mike", "them", "Hi! What are you looking for here?")
    store.record("chat-mike", "me", "Привет! Тоже смотрю, общаюсь 🙂", replied=True)
    store.upsert_chat("chat-katya", "Katya")
    store.record("chat-katya", "them", "Привет, ты из моего города?")
    store.set_status("chat-old", "refused")
    store.record("chat-old", "them", "Не хочу общаться, не пиши мне")
    store.add_report("Демо-данные загружены: 4 чата, один отказ.", kind="info")


def run_demo(cfg: Config, use_real_ai: bool = True) -> None:
    client = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                           cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
    if use_real_ai:
        ok, detail = client.health_check()
        print(f"[AI] {detail}")
        if not ok:
            print("[AI] Локальный ИИ недоступен — использую шаблонные ответы для демо.")
            print("     Проверь, что сервер запущен (Ollama / LM Studio / Bionic),")
            print("     и что base_url + model в config.json верные. Команда: python main.py check-ai")
    store = Store(resolve_app_path(cfg.bot.db_path))
    print(f"[Цель ИИ] {cfg.goal.goal}\n")
    try:
        for chat_id, text in FAKE_INBOX:
            if store.seen(chat_id, "them", text):
                print(f"[{chat_id}] уже видено, пропускаю")
                continue
            history = store.history(chat_id)
            store.record(chat_id, "them", text)
            print(f"\n[{chat_id}] Собеседник: {text}")
            reply = None
            if use_real_ai:
                try:
                    reply = generate_reply(client, cfg.goal, history, text)
                except LocalAIError as e:
                    print(f"[AI] ошибка: {e} — шаблонный ответ")
                    reply = fallback_reply(text)
            else:
                reply = fallback_reply(text)
            print(f"[{chat_id}] Ответ ИИ: {reply}")
            if cfg.bot.auto_send:
                store.record(chat_id, "me", reply, replied=True)
                print("[demo] auto_send=ON — ответ 'отправлен' (в демо ничего не уходит в сеть)")
            else:
                choice = input("  [Enter] отправить / [e] изменить / [n] пропустить: ").strip().lower()
                if choice == "n":
                    continue
                if choice == "e":
                    reply = input("  Твой текст: ").strip() or reply
                store.record(chat_id, "me", reply, replied=True)
                print("[demo] ответ сохранён в историю")
            time.sleep(0.3)
    finally:
        store.close()
    print("\nДемо завершено.")
