"""CLI: setup wizard, check-ai, demo, calibrate, run, install-browser."""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import time

from .brain import generate_reply, fallback_reply, is_stop_message
from .config import (DEFAULT_CONFIG_PATH, DEFAULT_SELECTORS_PATH, Config,
                     ensure_default_files, ensure_playwright_browsers_path,
                     load_config, resolve_app_path, save_config)
from .local_ai import PRESETS, LocalAIClient, LocalAIError, pick_best_model
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


def _ensure_utf8_stdio(streams=None) -> None:
    """Make console output UTF-8 even on non-Russian Windows locales.

    A frozen exe inherits the system code page (cp1252 on en-US Windows);
    printing Russian text into a pipe/file then crashes with
    UnicodeEncodeError. Reconfigure once at startup.
    """
    for stream in streams or (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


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
    # Auto-detect the model so the user does not have to type its id.
    probe = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                          cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
    probe_ok, _detail = probe.health_check()
    if probe_ok:
        auto = probe.auto_model()
        if auto:
            print(f"Нашёл модель на сервере и подставил сам: {auto}")
            cfg.ai.model = auto
    cfg.ai.model = _ask("Модель", cfg.ai.model)
    print("\nЦель ИИ — что должен делать ассистент в переписке:")
    cfg.goal.goal = _ask("Цель", cfg.goal.goal)
    cfg.goal.prompt = _ask("Промт (роль и поведение ИИ)", cfg.goal.prompt)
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
    # Same stable folder the frozen exe will use at launch time. Without
    # this, the installer and the launcher look in different places and
    # the bot reports "Executable doesn't exist at C:\\TEMP\\_MEI...".
    browsers_path = ensure_playwright_browsers_path()
    env = get_driver_env()
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_path)
    print("Скачиваю Chromium для бота (один раз, ~170 МБ)...")
    print(f"Папка браузеров: {browsers_path}")
    result = subprocess.run([exe, cli_js, "install", "chromium"], env=env)
    if result.returncode == 0:
        print("Chromium установлен. Проверка: browser-check, запуск: run")
    else:
        print(f"Установка завершилась с кодом {result.returncode}.")
        print("Проверь интернет и свободное место, затем повтори: install-browser")
    return result.returncode


def cmd_browser_check(_args) -> int:
    """Launch the downloaded Chromium once (headless) to prove it works."""
    from .browser_bot import BrowserBotError, MaskedLoveBrowser

    cfg = load_config()
    cfg.bot.headless = True
    browsers_path = ensure_playwright_browsers_path()
    browser = MaskedLoveBrowser(cfg.bot, DEFAULT_SELECTORS_PATH)
    try:
        browser.start()
        print(f"Chromium запускается нормально. Папка браузеров: {browsers_path}")
        return 0
    except BrowserBotError as e:
        print(f"Ошибка браузера: {e}")
        return 1
    except Exception as e:
        print(f"Ошибка запуска Chromium: {e}")
        print("Попробуй заново: install-browser, затем browser-check")
        return 1
    finally:
        browser.close()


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
    picked = pick_best_model(models)
    if picked and cfg.ai.model not in models:
        print(f"Модель «{cfg.ai.model}» у сервера не найдена — автоматически выбираю: {picked}")
        cfg.ai.model = picked
        client.model = picked
        save_config(cfg)
        print("Сохранил выбор в config.json — вводить вручную ничего не нужно.")
    elif not models:
        print("Сервер отвечает, но список моделей пуст — сначала загрузи модель в Bionic/LM Studio/Ollama.")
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


def cmd_api_schema(_args) -> int:
    """Logged-in API schema snapshot (redacted) -> data/debug/api-schema.json."""
    from .browser_bot import MaskedLoveBrowser

    cfg = load_config()
    bot = MaskedLoveBrowser(cfg.bot, DEFAULT_SELECTORS_PATH)
    try:
        bot.start()
        try:
            bot.wait_for_login(timeout_sec=300)
        except Exception as e:
            print(f"Вход не подтвердился автоматически ({e}).")
            print("Всё равно пробую снять слепок — если браузер уже залогинен, получится.")
        bot.list_chats()  # warm the API cache / learned endpoints
        bot.pump_network()  # harvest token from page storage + traffic
        bot.list_chats()  # second pass now carries the Authorization header
        path = bot.write_api_schema()
        print(f"\n✅ Залогиненный слепок схемы сохранён: {path}")
        print("Внутри ТОЛЬКО методы, пути и названия полей (без значений,")
        print("текстов и токенов) — этот файл можно безопасно прислать для отладки.")
        print("НЕ отправляй: data/browser_profile, data/api_endpoints.json, history.db")
        return 0
    finally:
        bot.close()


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

    from .engine import BotEngine
    store = Store(resolve_app_path(cfg.bot.db_path))
    browser = MaskedLoveBrowser(cfg.bot, DEFAULT_SELECTORS_PATH)
    print(f"[Цель ИИ] {cfg.goal.goal}")
    print(f"[Режим] {'АВТО-ОТПРАВКА' if cfg.bot.auto_send else 'черновики + подтверждение'}")
    print("[Стоп] Ctrl+C\n")
    engine = BotEngine(cfg, store, browser, client, approve=_approve,
                       on_event=lambda kind, cid, text: print(f"[{kind}] {text}"))
    try:
        engine.run()
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
    except BrowserBotError as e:
        print(f"Ошибка браузера: {e}")
        return 1
    finally:
        store.close()
    return 0


def cmd_gui(_args) -> int:
    try:
        from .gui import run_gui
    except ImportError as e:
        print(f"GUI недоступен: {e}")
        print("Нужен tkinter (в Windows-Python он встроен). Консольные команды работают и без него.")
        return 1
    try:
        return run_gui()
    except Exception as e:
        print(f"GUI не запустился: {e}")
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="MaskedLoveAI", description="Masked Love + local AI assistant")
    p.add_argument("--goal", default="", help="Override the AI goal for this run")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="Interactive setup wizard (AI preset, model, goal)")
    sub.add_parser("check-ai", help="Test connection to the local AI")
    sub.add_parser("install-browser", help="Download Chromium for the bot (once, ~170 MB)")
    sub.add_parser("browser-check", help="Launch Chromium once to verify the install")
    d = sub.add_parser("demo", help="Demo with fake inbox (no account needed)")
    d.add_argument("--no-ai", action="store_true", help="Demo without local AI (templates only)")
    sub.add_parser("calibrate", help="Open browser and dump page HTML to tune selectors")
    sub.add_parser("api-schema", help="Logged-in API schema snapshot (redacted) to data/debug/api-schema.json")
    sub.add_parser("gui", help="Desktop GUI: chats, assistant, settings, bot control")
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
    _ensure_utf8_stdio()
    ensure_default_files()
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {"setup": cmd_setup, "check-ai": cmd_check_ai, "demo": cmd_demo,
                "calibrate": cmd_calibrate, "run": cmd_run, "gui": cmd_gui,
                "install-browser": cmd_install_browser,
                "api-schema": cmd_api_schema,
                "browser-check": cmd_browser_check}
    if args.cmd in handlers:
        return handlers[args.cmd](args)
    # Double-clicked exe: no arguments -> GUI (console menu as fallback).
    if getattr(sys, "frozen", False) and not argv and len(sys.argv) <= 1:
        try:
            return cmd_gui(args)
        except Exception as e:
            print(f"GUI не запустился ({e}), открываю меню.")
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
