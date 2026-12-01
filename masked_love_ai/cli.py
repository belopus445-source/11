"""CLI: setup wizard, check-ai, demo, calibrate, run, install-browser."""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import time

from .brain import generate_reply, fallback_reply, is_stop_message
from .config import (DEFAULT_CONFIG_PATH, DEFAULT_SELECTORS_PATH, Config,
                     ensure_default_files, load_config, resolve_app_path,
                     save_config)
from .local_ai import PRESETS, LocalAIClient, LocalAIError
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    ans = input(f"{prompt}{suffix}: ").strip()
    return ans or default


def cmd_setup(_args) -> int:
    cfg = load_config()
    print("=== Настройка Masked Love AI ===\n")
    print("Локальный ИИ (выбери пресет):")
    print("  1) ollama     — Ollama, http://127.0.0.1:11434")
    print("  2) lmstudio   — LM Studio, http://127.0.0.1:1234")
    print("  3) llama_cpp  — llama.cpp server, http://127.0.0.1:8080")
    print("  4) bionic     — LM Studio Bionic, http://127.0.0.1:1235 (порт смотри в Bionic: Settings → Local Model API)")
    print("  5) openai_compat — любой другой локальный OpenAI-совместимый сервер")
    choice = _ask("Пресет", "1")
    presets = ["ollama", "lmstudio", "llama_cpp", "bionic", "openai_compat"]
    cfg.ai.preset = presets[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= 5 else cfg.ai.preset
    cfg.ai.base_url = _ask("Base URL", PRESETS.get(cfg.ai.preset, cfg.ai.base_url))
    cfg.ai.model = _ask("Модель", cfg.ai.model)
    print("\nЦель ИИ — что должен делать ассистент в переписке:")
    cfg.goal.goal = _ask("Цель", cfg.goal.goal)
    cfg.goal.persona = _ask("Персона (кто ты в переписке)", cfg.goal.persona)
    cfg.goal.tone = _ask("Тон", cfg.goal.tone)
    cfg.goal.language = _ask("Язык ответов (auto или ru/en/...)", cfg.goal.language)
    cfg.goal.interests = _ask("Интересы для разговора (можно пусто)", cfg.goal.interests)
    auto = _ask("Авто-отправка без подтверждения? (y/N)", "N")
    cfg.bot.auto_send = auto.lower() == "y"
    path = save_config(cfg)
    print(f"\nСохранено в {path}")
    errors = cfg.validate()
    if errors:
        print("Проверь конфиг:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("Конфиг валиден. Дальше: check-ai")
    return 0


def cmd_install_browser(_args) -> int:
    """Download the Chromium build Playwright needs (~170 MB, once)."""
    try:
        from playwright._impl._driver import compute_driver_executable, get_driver_env
    except ImportError:
        print("Playwright не установлен. Для исходников: pip install -r requirements.txt")
        return 1
    exe, cli_js = compute_driver_executable()
    print("Скачиваю Chromium для бота (один раз, ~170 МБ)...")
    print("Браузер встанет в профиль пользователя, рядом с exe ничего не пишется.")
    result = subprocess.run([exe, cli_js, "install", "chromium"], env=get_driver_env())
    if result.returncode == 0:
        print("Chromium установлен. Теперь можно запускать: run")
    else:
        print(f"Установка завершилась с кодом {result.returncode}.")
        print("Проверь интернет и свободное место, затем повтори: install-browser")
    return result.returncode


def cmd_check_ai(_args) -> int:
    cfg = load_config()
    client = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                           cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
    ok, detail = client.health_check()
    print(f"Пресет: {cfg.ai.preset}  URL: {client.base_url}  Модель: {cfg.ai.model}")
    print(f"Health: {'OK' if ok else 'FAIL'} — {detail}")
    if not ok:
        print("\nЧто проверить:")
        print("  - запущен ли сервер локального ИИ (Ollama / LM Studio / Bionic)")
        print("  - верны ли base_url и порт в config.json")
        print("  - не занят ли порт другим приложением")
        return 1
    models = client.list_models()
    if models:
        print(f"Доступные модели: {', '.join(models)}")
    try:
        test = client.chat("Ты отвечаешь коротко.", "Напиши: тест связи")
        print(f"Тестовый ответ: {test!r}")
    except LocalAIError as e:
        print(f"Тестовый запрос упал: {e}")
        return 1
    print("Локальный ИИ работает.")
    return 0


def cmd_demo(args) -> int:
    from .demo import run_demo
    cfg = load_config()
    if args.goal:
        cfg.goal.goal = args.goal
    if args.no_ai:
        run_demo(cfg, use_real_ai=False)
    else:
        run_demo(cfg, use_real_ai=True)
    return 0


def cmd_calibrate(_args) -> int:
    from .browser_bot import MaskedLoveBrowser
    cfg = load_config()
    bot = MaskedLoveBrowser(cfg.bot, DEFAULT_SELECTORS_PATH)
    try:
        bot.start()
        bot.calibrate()
    finally:
        bot.close()
    return 0


def _approve(chat_id: str, incoming: str, draft: str) -> str | None:
    print(f"\n[{chat_id}] Собеседник: {incoming}")
    print(f"[{chat_id}] Черновик ИИ: {draft}")
    choice = input("  [Enter] отправить / [e] изменить / [n] пропустить / [q] выход: ").strip().lower()
    if choice == "q":
        raise KeyboardInterrupt
    if choice == "n":
        return None
    if choice == "e":
        edited = input("  Твой текст: ").strip()
        return edited or draft
    return draft


def cmd_run(args) -> int:
    from .browser_bot import BrowserBotError, MaskedLoveBrowser

    cfg = load_config()
    if args.goal:
        cfg.goal.goal = args.goal
    if args.auto_send:
        cfg.bot.auto_send = True
    errors = cfg.validate()
    if errors:
        print("Ошибки конфига:")
        for e in errors:
            print(f"  - {e}")
        print("Запусти: python main.py setup")
        return 1

    client = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                           cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
    ok, detail = client.health_check()
    print(f"[AI] {detail}")
    if not ok:
        print("[AI] Локальный ИИ недоступен. Бот будет использовать шаблонные ответы.")
        print("     Запусти сервер ИИ или проверь config.json (python main.py check-ai)")

    store = Store(resolve_app_path(cfg.bot.db_path))
    browser = MaskedLoveBrowser(cfg.bot, DEFAULT_SELECTORS_PATH)
    print(f"[Цель ИИ] {cfg.goal.goal}")
    print(f"[Режим] {'АВТО-ОТПРАВКА' if cfg.bot.auto_send else 'черновики + подтверждение'}")
    print("[Стоп] Ctrl+C\n")
    try:
        browser.start()
        browser.open_site()
        browser.wait_for_login()
        while True:
            if browser._check_captcha():
                print("Капча/проверка — решаю вручную не могу, жду тебя в браузере...")
                time.sleep(10)
                continue
            chats = browser.list_chats()
            if not chats:
                browser.dump_debug("chat list empty")
                print("Список чатов не найден — проверь selectors.json (python main.py calibrate)")
            for chat in chats:
                chat_id = chat["chat_id"]
                if store.replies_last_hour() >= cfg.bot.max_replies_per_hour:
                    print(f"Достигнут лимит {cfg.bot.max_replies_per_hour} ответов/час, пауза 60с")
                    time.sleep(60)
                if time.time() - store.last_reply_ts(chat_id) < cfg.bot.min_reply_interval_sec:
                    continue
                browser.open_chat(chat)
                for msg in browser.read_messages():
                    if msg["sender"] != "them":
                        store.record(chat_id, "me", msg["text"], replied=True)
                        continue
                    if store.seen(chat_id, "them", msg["text"]):
                        continue
                    store.record(chat_id, "them", msg["text"])
                    if is_stop_message(msg["text"]):
                        print(f"[{chat_id}] «стоп» — не отвечаю")
                        continue
                    history = store.history(chat_id)
                    try:
                        draft = generate_reply(client, cfg.goal, history, msg["text"])
                    except LocalAIError as e:
                        print(f"[AI] {e} — шаблонный ответ")
                        draft = fallback_reply(msg["text"])
                    final = draft if cfg.bot.auto_send else _approve(chat_id, msg["text"], draft)
                    if final is None:
                        continue
                    browser.send_message(final)
                    store.record(chat_id, "me", final, replied=True)
                    store.mark_replied(chat_id, "them", msg["text"])
                    print(f"[{chat_id}] Отправлено: {final}")
            time.sleep(cfg.bot.poll_interval_sec)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
    except BrowserBotError as e:
        print(f"Ошибка браузера: {e}")
        return 1
    finally:
        browser.close()
        store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="MaskedLoveAI", description="Masked Love + local AI assistant")
    p.add_argument("--goal", default="", help="Override the AI goal for this run")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="Interactive setup wizard (AI preset, model, goal)")
    sub.add_parser("check-ai", help="Test connection to the local AI")
    sub.add_parser("install-browser", help="Download Chromium for the bot (once, ~170 MB)")
    d = sub.add_parser("demo", help="Demo with fake inbox (no account needed)")
    d.add_argument("--no-ai", action="store_true", help="Demo without local AI (templates only)")
    sub.add_parser("calibrate", help="Open browser and dump page HTML to tune selectors")
    r = sub.add_parser("run", help="Run the real bot on masked.love (manual login)")
    r.add_argument("--auto-send", action="store_true", help="Send replies without approval")
    return p


def _menu() -> int:
    """Interactive menu for a double-clicked exe (no console arguments)."""
    actions = {
        "1": ("setup", "Настройка: локальный ИИ, модель и ЦЕЛЬ"),
        "2": ("check-ai", "Проверить подключение к локальному ИИ"),
        "3": ("install-browser", "Скачать браузер Chromium (один раз)"),
        "4": ("demo", "Демо без аккаунта"),
        "5": ("run", "Запуск бота на masked.love"),
    }
    print("=" * 56)
    print(" Masked Love AI — локальный ИИ отвечает на masked.love")
    print("=" * 56)
    print(f" Конфиг: {DEFAULT_CONFIG_PATH}")
    print(" Сначала: 1) настройка -> 2) проверка ИИ -> 3) браузер -> 5) запуск\n")
    for key, (_cmd, label) in actions.items():
        print(f"  {key}) {label}")
    print("  0) Выход")
    choice = input("\nВыбери пункт: ").strip()
    if choice not in actions:
        return 0
    cmd = actions[choice][0]
    print()
    return main([cmd])


def main(argv: list[str] | None = None) -> int:
    ensure_default_files()
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {"setup": cmd_setup, "check-ai": cmd_check_ai, "demo": cmd_demo,
                "calibrate": cmd_calibrate, "run": cmd_run,
                "install-browser": cmd_install_browser}
    if args.cmd in handlers:
        return handlers[args.cmd](args)
    # Double-clicked exe: no arguments and a real console -> friendly menu.
    if getattr(sys, "frozen", False) and not argv and len(sys.argv) <= 1:
        try:
            return _menu()
        except (EOFError, KeyboardInterrupt):
            return 0
    parser.print_help()
    print("\nБыстрый старт: setup  ->  check-ai  ->  install-browser  ->  run")
    print("Или просто запусти exe без аргументов — откроется меню.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
