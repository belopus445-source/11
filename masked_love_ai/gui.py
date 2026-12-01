"""Desktop GUI (tkinter, stdlib only — no extra dependencies).

Tabs:
  Чаты          — choose which chats to serve (☑/☐), statuses, pending drafts
  ИИ-ассистент  — separate chat with the assistant that reports on ALL chats
  Настройки     — local AI (incl. Bionic), goal AND prompt, persona, limits
  Бот и лог     — start/stop the bot, event log

The bot itself runs in a worker thread (Playwright sync API stays in
that thread); all widget updates come back through a queue.
"""
from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .assistant import Assistant, export_reports, summarize_chats
from .browser_bot import MaskedLoveBrowser
from .config import (DEFAULT_SELECTORS_PATH, Config, load_config,
                     resolve_app_path, save_config)
from .demo import seed_demo_chats
from .engine import apply_goal_action
from .local_ai import PRESETS, LocalAIClient
from .store import Store

STATUS_RU = {"active": "активен", "blocked": "заблокировал(а)",
             "refused": "отказ", "ignored": "удалён",
             "manual": "контроль у тебя"}


def _state_ru(row: dict) -> str:
    if row["status"] != "active":
        return STATUS_RU.get(row["status"], row["status"])
    if not row["enabled"]:
        return "отключён"
    if row.get("awaiting"):
        return "ждём их ответ"
    if row.get("last_sender") == "them":
        return "нужен мой ответ"
    return "активен"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Masked Love AI — локальный ИИ + masked.love")
        root.geometry("980x640")
        self.cfg: Config = load_config()
        self.store = Store(resolve_app_path(self.cfg.bot.db_path))
        if self.store.last_checkin() is None:
            self.store.set_checkin()
        self.assistant = Assistant(self.cfg, self.store)
        self.queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.login_event = threading.Event()
        self.shot_event = threading.Event()
        self.bot_thread: threading.Thread | None = None
        self.engine = None
        self.browser = None
        self.pending: dict[int, dict] = {}
        self._pending_seq = 0

        # Presence bar: check in every N minutes or all AIs stall.
        top = ttk.Frame(root)
        top.pack(fill="x", padx=6, pady=(6, 0))
        self.presence_label = ttk.Label(top, text="")
        self.presence_label.pack(side="left")
        ttk.Button(top, text="Я тут ✅", command=self._checkin).pack(side="left", padx=6)
        self.pause_btn = ttk.Button(top, text="⏸ Пауза всем ИИ", command=self._toggle_pause)
        self.pause_btn.pack(side="left")
        self.stats_label = ttk.Label(top, text="")
        self.stats_label.pack(side="right")

        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.tab_chats = ttk.Frame(nb)
        self.tab_site = ttk.Frame(nb)
        self.tab_assistant = ttk.Frame(nb)
        self.tab_settings = ttk.Frame(nb)
        self.tab_bot = ttk.Frame(nb)
        nb.add(self.tab_chats, text="Чаты")
        nb.add(self.tab_site, text="Сайт (экран)")
        nb.add(self.tab_assistant, text="ИИ-ассистент (отчёты)")
        nb.add(self.tab_settings, text="Настройки")
        nb.add(self.tab_bot, text="Бот и лог")
        self._build_chats_tab()
        self._build_site_tab()
        self._build_assistant_tab()
        self._build_settings_tab()
        self._build_bot_tab()

        self.refresh_chats()
        for rep in self.store.reports(limit=30):
            self._assistant_append("Отчёт", rep["text"])
        self._assistant_append(
            "Ассистент",
            "Привет! Я отчитываюсь по всем чатам. Спроси: «что по чатам?» "
            "или нажми «Отчёт по всем чатам». События бота будут падать сюда сами.")
        self.root.after(200, self._poll_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------------------------------------------------------- chats
    def _build_chats_tab(self) -> None:
        f = self.tab_chats
        self.tree = ttk.Treeview(
            f, columns=("on", "chat", "status", "last"), show="headings", height=14)
        for col, title, width in (("on", "Обслуживать", 90), ("chat", "Чат", 180),
                                  ("status", "Состояние", 140), ("last", "Последнее сообщение", 520)):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=4, pady=4)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=4, pady=2)
        ttk.Button(bar, text="Обновить", command=self.refresh_chats).pack(side="left")
        ttk.Button(bar, text="Включить выбранный", command=lambda: self._set_selected(True)).pack(side="left", padx=3)
        ttk.Button(bar, text="Отключить выбранный", command=lambda: self._set_selected(False)).pack(side="left")
        ttk.Button(bar, text="Удалить из обслуживания", command=self._ignore_selected).pack(side="left", padx=3)
        ttk.Button(bar, text="Демо-данные", command=self._seed_demo).pack(side="left")
        ttk.Label(f, text="Бот пишет только тем, кто написал первым или ответил нам. "
                          "Если последнее сообщение наше — ждём ответа и повторно не пишем. "
                          "Блок/отказ собеседника → чат удаляется из обслуживания автоматически.",
                  wraplength=940).pack(fill="x", padx=4, pady=2)
        ttk.Label(f, text="Черновики, ждущие подтверждения (режим без авто-отправки):").pack(anchor="w", padx=4)
        self.draft_list = tk.Listbox(f, height=4)
        self.draft_list.pack(fill="x", padx=4)
        bar2 = ttk.Frame(f)
        bar2.pack(fill="x", padx=4, pady=2)
        ttk.Button(bar2, text="Отправить выбранный черновик", command=lambda: self._resolve_draft(True)).pack(side="left")
        ttk.Button(bar2, text="Пропустить черновик", command=lambda: self._resolve_draft(False)).pack(side="left", padx=3)

    def refresh_chats(self) -> None:
        try:
            rows = self.store.list_chat_rows()
        except Exception:
            return
        sel = self.tree.selection()
        for item in self.tree.get_children():
            self.tree.delete(item)
        for r in rows:
            name = (r.get("title") or "").strip() or "Диалог"
            if r.get("last_sender") == "them" and r.get("status") == "active" and r.get("enabled"):
                name = "🔴 " + name  # unread: they wrote last, answer needed
            last = (r.get("last_text") or "")[:70]
            ts = r.get("last_ts") or 0
            if ts:
                clock = time.strftime("%H:%M", time.localtime(ts))
                last = f"{clock} · {last}" if last else clock
            self.tree.insert("", "end", iid=r["chat_id"], values=(
                "☑" if r["enabled"] else "☐", name, _state_ru(r), last))
        if sel:
            try:
                self.tree.selection_set(sel)
            except Exception:
                pass
        served = sum(1 for r in rows if r["enabled"] and r["status"] == "active")
        need = sum(1 for r in rows if r.get("last_sender") == "them" and r["status"] == "active")
        goals = len(self.store.pending_goal_chats())
        self.stats_label.configure(
            text=f"Чатов: {len(rows)} · обслуживается: {served} · ждут ответа: {need} · целей достигнуто: {goals}")
        self._refresh_goals()

    def _selected_chat(self) -> str | None:
        sel = self.tree.selection()
        return sel[0] if sel else None

    def _set_selected(self, enabled: bool) -> None:
        chat_id = self._selected_chat()
        if chat_id:
            self.store.set_enabled(chat_id, enabled)
            self.refresh_chats()

    def _ignore_selected(self) -> None:
        chat_id = self._selected_chat()
        if chat_id:
            self.store.set_status(chat_id, "ignored")
            self._assistant_append("Отчёт", f"Чат {chat_id} удалён из обслуживания вручную.")
            self.refresh_chats()

    def _seed_demo(self) -> None:
        seed_demo_chats(self.store)
        self.refresh_chats()
        self._assistant_append("Отчёт", "Демо-данные загружены во вкладку «Чаты».")

    # ------------------------------------------------------------- site view
    def _build_site_tab(self) -> None:
        f = self.tab_site
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=4, pady=4)
        ttk.Button(bar, text="📸 Снимок сейчас", command=self._request_screenshot).pack(side="left")
        self.shot_auto = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Авто-обновление (каждые ~10 сек и после ответов ИИ)",
                        variable=self.shot_auto).pack(side="left", padx=6)
        ttk.Button(bar, text="Открыть снимок полностью", command=self._open_last_shot).pack(side="left")
        self.shot_status = ttk.Label(
            f, text="Здесь будет РЕАЛЬНЫЙ интерфейс сайта из браузера бота: список чатов, "
                    "открытая переписка и ответы ИИ на месте. Запусти бота во вкладке «Бот и лог».",
            wraplength=940)
        self.shot_status.pack(fill="x", padx=4)
        self.shot_label = ttk.Label(f, text="— нет снимка —")
        self.shot_label.pack(fill="both", expand=True, padx=4, pady=4)
        self._shot_img = None
        self._shot_bytes: bytes | None = None
        self._last_shot_req = 0.0

    def _request_screenshot(self) -> None:
        if self.bot_thread and self.bot_thread.is_alive():
            self.shot_event.set()
            self.shot_status.configure(text="Запросил снимок у браузера бота...")
        else:
            self.shot_status.configure(text="Бот не запущен — снимок сделать некому.")

    def _open_last_shot(self) -> None:
        if not self._shot_bytes:
            return
        try:
            path = resolve_app_path("data/debug/last_shot.png")
            from pathlib import Path
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(self._shot_bytes)
            import os
            import subprocess
            import sys
            if sys.platform.startswith("win"):
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.run(["open", path])
            else:
                subprocess.run(["xdg-open", path])
        except Exception as e:
            self.shot_status.configure(text=f"Не удалось открыть снимок: {e}")

    def _show_screenshot(self, data: bytes) -> None:
        self._shot_bytes = data
        try:
            img = tk.PhotoImage(data=data)
            img = img.subsample(2, 2)  # 460x880 -> 230x440, fits the window
        except Exception:
            self.shot_status.configure(text="Снимок получен, но не отображается (формат кадра).")
            return
        self._shot_img = img  # keep a reference or Tk garbage-collects it
        self.shot_label.configure(image=img, text="")
        self.shot_status.configure(
            text=f"Обновлено в {time.strftime('%H:%M:%S')} — реальный экран сайта: "
                 "чаты, переписка и ответы ИИ видны на месте.")

    # ------------------------------------------------------------ assistant
    def _build_assistant_tab(self) -> None:
        f = self.tab_assistant
        self.assistant_text = tk.Text(f, wrap="word", state="disabled", height=22)
        self.assistant_text.pack(fill="both", expand=True, padx=4, pady=4)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=4, pady=2)
        self.assistant_entry = ttk.Entry(bar)
        self.assistant_entry.pack(side="left", fill="x", expand=True)
        self.assistant_entry.bind("<Return>", lambda _e: self._assistant_send())
        ttk.Button(bar, text="Спросить", command=self._assistant_send).pack(side="left", padx=3)
        ttk.Button(bar, text="Отчёт по всем чатам", command=self._assistant_report).pack(side="left")
        ttk.Button(bar, text="Экспорт отчётов", command=self._export_reports).pack(side="left", padx=3)
        ttk.Label(f, text="🎯 Достигнутые цели — ждут твоего решения "
                          "(без ответа за 3 мин ИИ начнёт затягивать разговор и цель выполнять не будет):",
                  wraplength=940).pack(anchor="w", padx=4, pady=(8, 0))
        self.goal_list = tk.Listbox(f, height=3)
        self.goal_list.pack(fill="x", padx=4)
        bar2 = ttk.Frame(f)
        bar2.pack(fill="x", padx=4, pady=2)
        ttk.Button(bar2, text="🚫 Заблокировать человека",
                   command=lambda: self._goal_action("block")).pack(side="left")
        ttk.Button(bar2, text="👤 Взять контроль себе",
                   command=lambda: self._goal_action("take_control")).pack(side="left", padx=3)
        ttk.Button(bar2, text="▶ Продолжать разговор",
                   command=lambda: self._goal_action("continue")).pack(side="left")

    def _assistant_append(self, who: str, text: str) -> None:
        self.assistant_text.configure(state="normal")
        self.assistant_text.insert("end", f"{who}: {text}\n\n")
        self.assistant_text.see("end")
        self.assistant_text.configure(state="disabled")

    def _assistant_report(self) -> None:
        self._assistant_append("Отчёт по всем чатам", summarize_chats(self.store))

    def _export_reports(self) -> None:
        default = str(self.store.db_path.parent / "reports_export.txt")
        path = filedialog.asksaveasfilename(
            title="Экспорт отчётов", defaultextension=".txt",
            initialfile="reports_export.txt", filetypes=[("Text", "*.txt")])
        if not path:
            return
        count = export_reports(self.store, path)
        self._assistant_append("Отчёт", f"Экспортировано событий: {count} → {path}")

    # ------------------------------------------------------------- presence
    def _checkin(self) -> None:
        was_overdue = not self.store.presence_active(self.cfg.bot.presence_interval_min)
        self.store.set_checkin()
        if was_overdue:
            self.store.add_report("Ты нажал «Я тут» — все ИИ снова выполняют цель.", kind="presence")
            self._assistant_append("Отчёт", "Ты вернулся — все ИИ снова выполняют цель.")
        self._update_presence()

    def _toggle_pause(self) -> None:
        paused = self.store.get_meta("bot_paused", "0") == "1"
        self.store.set_meta("bot_paused", "0" if paused else "1")
        self.pause_btn.configure(text="▶ Снять паузу" if not paused else "⏸ Пауза всем ИИ")
        self._log("Бот поставлен на паузу по всем чатам." if not paused else "Пауза снята.")

    def _update_presence(self) -> None:
        last = self.store.last_checkin()
        interval = self.cfg.bot.presence_interval_min * 60
        if last is None:
            self.presence_label.configure(text="Присутствие: нет данных")
            return
        left = interval - (time.time() - last)
        paused = self.store.get_meta("bot_paused", "0") == "1"
        if paused:
            mode = "⏸ ПАУЗА всем ИИ"
        elif left <= 0:
            mode = "🐌 Режим затягивания (цель на паузе) — нажми «Я тут»"
        else:
            mode = f"🎯 Выполняю цель · до отметки «я тут»: {int(left // 60)} мин"
        self.presence_label.configure(text=mode)

    # ------------------------------------------------------------- goal actions
    def _refresh_goals(self) -> None:
        try:
            pending = self.store.pending_goal_chats()
        except Exception:
            return
        self.goal_list.delete(0, "end")
        for row in pending:
            name = (row.get("title") or "").strip() or row["chat_id"]
            self.goal_list.insert("end", f"{name}: {row['goal_note']}")
        if pending:
            self.goal_list.selection_set(0)

    def _goal_action(self, action: str) -> None:
        sel = self.goal_list.curselection()
        if not sel:
            messagebox.showinfo("Цель", "Сначала выбери чат в списке достигнутых целей.")
            return
        chat_id = self.store.pending_goal_chats()[sel[0]]["chat_id"]
        text = apply_goal_action(self.store, chat_id, action)
        self._assistant_append("Отчёт", text)
        self._log(text)
        self._refresh_goals()
        self.refresh_chats()

    def _assistant_send(self) -> None:
        text = self.assistant_entry.get().strip()
        if not text:
            return
        self.assistant_entry.delete(0, "end")
        self._assistant_append("Ты", text)

        def work():
            try:
                answer = self.assistant.ask(text)
            except Exception as e:
                answer = f"Ошибка ассистента: {e}"
            self.queue.put(("assistant", answer))
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------- settings
    def _build_settings_tab(self) -> None:
        f = self.tab_settings
        cfg = self.cfg
        row = 0

        def label(text):
            nonlocal row
            ttk.Label(f, text=text).grid(row=row, column=0, sticky="nw", padx=4, pady=2)

        def entry(value, width=60):
            nonlocal row
            e = ttk.Entry(f, width=width)
            e.insert(0, value)
            e.grid(row=row, column=1, sticky="w", padx=4, pady=2)
            row += 1
            return e

        def text_box(value, height=4, width=78):
            nonlocal row
            t = tk.Text(f, height=height, width=width, wrap="word")
            t.insert("1.0", value)
            t.grid(row=row, column=1, sticky="w", padx=4, pady=2)
            row += 1
            return t

        label("Пресет ИИ")
        self.f_preset = ttk.Combobox(f, values=list(PRESETS.keys()), width=20, state="readonly")
        self.f_preset.set(cfg.ai.preset)
        self.f_preset.grid(row=row, column=1, sticky="w", padx=4, pady=2)
        self.f_preset.bind("<<ComboboxSelected>>", self._preset_changed)
        row += 1
        label("Base URL (для Bionic — из Settings → Local Model API)")
        self.f_base_url = entry(cfg.ai.base_url)
        label("Модель (сама выберется по кнопке «Проверить ИИ»)")
        self.f_model = ttk.Combobox(f, width=58)
        self.f_model.set(cfg.ai.model)
        self.f_model.grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        label("Цель (что делать)")
        self.f_goal = text_box(cfg.goal.goal, height=3)
        label("ПРОМТ (роль и поведение ИИ)")
        self.f_prompt = text_box(cfg.goal.prompt, height=6)
        label("Персона")
        self.f_persona = entry(cfg.goal.persona)
        label("Тон")
        self.f_tone = entry(cfg.goal.tone)
        label("Язык (auto или ru/en)")
        self.f_language = entry(cfg.goal.language)
        label("Границы")
        self.f_boundaries = text_box(cfg.goal.boundaries, height=3)
        label("Макс. длина ответа")
        self.f_max_chars = entry(str(cfg.goal.max_reply_chars), width=10)
        label("Ответов в час (лимит)")
        self.f_max_hour = entry(str(cfg.bot.max_replies_per_hour), width=10)
        label("Отметка «я тут» каждые (мин)")
        self.f_presence = entry(str(cfg.bot.presence_interval_min), width=10)
        label("Минут на реакцию по цели")
        self.f_goal_timeout = entry(str(cfg.bot.goal_timeout_min), width=10)
        self.f_web = tk.BooleanVar(value=cfg.bot.web_search)
        ttk.Checkbutton(f, text="Разрешить ИИ поиск в интернете",
                        variable=self.f_web).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        self.f_auto = tk.BooleanVar(value=cfg.bot.auto_send)
        ttk.Checkbutton(f, text="Авто-отправка ответов (без подтверждения черновиков)",
                        variable=self.f_auto).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        bar = ttk.Frame(f)
        bar.grid(row=row, column=1, sticky="w", padx=4, pady=6)
        ttk.Button(bar, text="Сохранить настройки", command=self._save_settings).pack(side="left")
        ttk.Button(bar, text="Проверить ИИ", command=self._check_ai).pack(side="left", padx=4)
        ttk.Button(bar, text="Скачать браузер", command=self._install_browser).pack(side="left")
        self.settings_status = ttk.Label(f, text="")
        self.settings_status.grid(row=row + 1, column=1, sticky="w", padx=4)

    def _preset_changed(self, _e=None) -> None:
        preset = self.f_preset.get()
        if preset in PRESETS:
            self.f_base_url.delete(0, "end")
            self.f_base_url.insert(0, PRESETS[preset])

    @staticmethod
    def _text(widget: tk.Text) -> str:
        return widget.get("1.0", "end").strip()

    def _collect_settings(self) -> Config:
        cfg = self.cfg
        cfg.ai.preset = self.f_preset.get()
        cfg.ai.base_url = self.f_base_url.get().strip()
        cfg.ai.model = self.f_model.get().strip()
        cfg.goal.goal = self._text(self.f_goal)
        cfg.goal.prompt = self._text(self.f_prompt)
        cfg.goal.persona = self.f_persona.get().strip()
        cfg.goal.tone = self.f_tone.get().strip()
        cfg.goal.language = self.f_language.get().strip() or "auto"
        cfg.goal.boundaries = self._text(self.f_boundaries)
        try:
            cfg.goal.max_reply_chars = max(20, int(self.f_max_chars.get()))
            cfg.bot.max_replies_per_hour = max(1, int(self.f_max_hour.get()))
            cfg.bot.presence_interval_min = max(1, int(self.f_presence.get()))
            cfg.bot.goal_timeout_min = max(1, int(self.f_goal_timeout.get()))
        except ValueError:
            pass
        cfg.bot.web_search = bool(self.f_web.get())
        cfg.bot.auto_send = bool(self.f_auto.get())
        return cfg

    def _save_settings(self) -> None:
        cfg = self._collect_settings()
        errors = cfg.validate()
        if errors:
            messagebox.showwarning("Проверь настройки", "\n".join(errors))
            return
        path = save_config(cfg)
        self.assistant = Assistant(cfg, self.store)
        self.settings_status.configure(text=f"Сохранено: {path}")
        self._log(f"Настройки сохранены: {path}")

    def _check_ai(self) -> None:
        cfg = self._collect_settings()

        def work():
            client = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                                   cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
            ok, detail = client.health_check()
            models = client.list_models() if ok else []
            picked = client.auto_model() if ok else None
            self.queue.put(("check_ai", ok, detail, models, picked))
        threading.Thread(target=work, daemon=True).start()
        self.settings_status.configure(text="Проверяю подключение к локальному ИИ...")

    def _install_browser(self) -> None:
        def work():
            from .cli import cmd_install_browser
            code = cmd_install_browser(None)
            self.queue.put(("log", f"Установка браузера завершена, код {code}"))
        threading.Thread(target=work, daemon=True).start()
        self._log("Скачиваю Chromium (это один раз)...")

    # ------------------------------------------------------------------ bot
    def _build_bot_tab(self) -> None:
        f = self.tab_bot
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=4, pady=4)
        self.btn_start = ttk.Button(bar, text="Старт бота", command=self._start_bot)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(bar, text="Стоп", command=self._stop_bot, state="disabled")
        self.btn_stop.pack(side="left", padx=4)
        self.btn_login = ttk.Button(bar, text="✅ Я залогинился", command=self._confirm_login, state="disabled")
        self.btn_login.pack(side="left", padx=4)
        self.bot_status = ttk.Label(bar, text="Бот остановлен")
        self.bot_status.pack(side="left", padx=8)
        ttk.Label(f, text="При первом старте откроется браузер — войди в Masked Love вручную один раз. "
                          "Если уже вошёл, а программа вход не засчитала — нажми «✅ Я залогинился». "
                          "Ответы ИИ требуют запущенный локальный ИИ (Ollama / Bionic).",
                  wraplength=940).pack(fill="x", padx=4)
        self.log_text = tk.Text(f, wrap="word", state="disabled", height=24)
        self.log_text.pack(fill="both", expand=True, padx=4, pady=4)

    def _log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _start_bot(self) -> None:
        if self.bot_thread and self.bot_thread.is_alive():
            return
        self._save_settings()
        cfg = self.cfg
        self.stop_event = threading.Event()
        self.login_event = threading.Event()
        self.shot_event = threading.Event()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_login.configure(state="normal")
        self.bot_status.configure(text="Бот запускается... открой браузер и войди в аккаунт")
        self._log("Запуск бота. Цель: " + cfg.goal.goal)

        def work():
            from .engine import BotEngine
            store2 = Store(resolve_app_path(cfg.bot.db_path))
            browser = MaskedLoveBrowser(cfg.bot, DEFAULT_SELECTORS_PATH)
            client = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                                   cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
            engine = BotEngine(cfg, store2, browser, client, approve=self._gui_approve,
                               on_event=lambda k, c, t: self.queue.put(("event", k, c, t)),
                               stop_event=self.stop_event, login_event=self.login_event,
                               on_screenshot=lambda b: self.queue.put(("screenshot", b)),
                               screenshot_event=self.shot_event)
            self.browser = browser
            self.engine = engine
            try:
                engine.run()
            except Exception as e:
                self.queue.put(("log", f"Ошибка бота: {e}"))
            finally:
                store2.close()
                self.queue.put(("bot_stopped",))
        self.bot_thread = threading.Thread(target=work, daemon=True)
        self.bot_thread.start()

    def _confirm_login(self) -> None:
        self.login_event.set()
        self.btn_login.configure(state="disabled")
        self.bot_status.configure(text="Вход подтверждён вручную, запускаю мониторинг...")
        self._log("Вход подтверждён кнопкой «✅ Я залогинился».")
        self._assistant_append("Отчёт", "Вход в Masked Love подтверждён вручную кнопкой «Я залогинился».")

    def _stop_bot(self) -> None:
        self.stop_event.set()
        self.login_event.set()  # wake up the login wait so it can exit at once
        self.btn_login.configure(state="disabled")
        self.btn_stop.configure(state="disabled")
        self.bot_status.configure(text="Останавливаю бота...")
        for p in self.pending.values():
            p["result"] = None
            p["event"].set()
        self._log("Останавливаю бота... (браузер закроется после текущей операции)")
        self.root.after(3000, self._watch_bot_stopped)
        self.root.after(8000, self._watchdog_close_browser)

    def _watch_bot_stopped(self) -> None:
        if self.bot_thread and self.bot_thread.is_alive() and self.stop_event.is_set():
            self.bot_status.configure(text="Всё ещё останавливается — жду завершения операции браузера...")
            self.root.after(3000, self._watch_bot_stopped)

    def _force_close_browser(self) -> None:
        """Last resort: kill leftover Chromium holding our profile dir."""
        profile = getattr(self.browser, "profile_dir", "") if self.browser else ""
        if profile:
            from .browser_bot import kill_browsers_for_profile
            if kill_browsers_for_profile(profile):
                self._log("Принудительно закрыл оставшиеся окна браузера.")

    def _watchdog_close_browser(self) -> None:
        if self.bot_thread and self.bot_thread.is_alive() and self.stop_event.is_set():
            self._force_close_browser()

    # ------------------------------------------------------- draft approval
    def _gui_approve(self, chat_id: str, incoming: str, draft: str) -> str | None:
        self._pending_seq += 1
        pid = self._pending_seq
        item = {"chat_id": chat_id, "incoming": incoming, "draft": draft,
                "event": threading.Event(), "result": draft}
        self.pending[pid] = item
        self.queue.put(("draft", pid))
        while not item["event"].wait(0.5):
            if self.stop_event.is_set():
                return None
        self.pending.pop(pid, None)
        return item["result"]

    def _refresh_drafts(self) -> None:
        self.draft_list.delete(0, "end")
        for pid, p in self.pending.items():
            self.draft_list.insert("end", f"#{pid} {p['chat_id']}: «{p['incoming'][:30]}» → {p['draft'][:60]}")
        if self.pending:
            self.draft_list.selection_set(0)

    def _resolve_draft(self, send: bool) -> None:
        sel = self.draft_list.curselection()
        if not sel:
            return
        ids = list(self.pending.keys())
        pid = ids[sel[0]]
        item = self.pending[pid]
        item["result"] = item["draft"] if send else None
        item["event"].set()
        self._refresh_drafts()

    # ---------------------------------------------------------------- queue
    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.queue.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._log(msg[1])
                elif kind == "assistant":
                    self._assistant_append("Ассистент", msg[1])
                elif kind == "event":
                    _k, _cid, text = msg[1], msg[2], msg[3]
                    self._log(text)
                    self._assistant_append("Отчёт", text)
                    if _k == "goal":
                        messagebox.showinfo("🎯 Цель достигнута", text)
                    if _k == "login_wait":
                        self.btn_login.configure(state="normal")
                        self.bot_status.configure(text="Ожидание входа в браузере... если уже вошёл — нажми «✅ Я залогинился»")
                    if _k == "login_done":
                        self.btn_login.configure(state="disabled")
                        self.bot_status.configure(text="Бот работает, мониторинг чатов активен")
                    self.refresh_chats()
                elif kind == "draft":
                    self._refresh_drafts()
                    self._log("Новый черновик ждёт подтверждения во вкладке «Чаты».")
                elif kind == "check_ai":
                    ok, detail, models, picked = msg[1], msg[2], msg[3], msg[4]
                    text = ("OK: " if ok else "НЕДОСТУПЕН: ") + detail
                    if models:
                        self.f_model.configure(values=models)
                        text += f"\nМодели: {', '.join(models)}"
                    if picked:
                        # Auto-select: fill the field and persist, no typing needed.
                        self.f_model.set(picked)
                        self.cfg = self._collect_settings()
                        self.cfg.ai.model = picked
                        save_config(self.cfg)
                        self.assistant = Assistant(self.cfg, self.store)
                        text += f"\n✅ Модель выбрана автоматически: {picked} (сохранено)"
                    elif ok and not models:
                        text += "\n⚠ Сервер отвечает, но список моделей пуст — сначала загрузи модель в Bionic/LM Studio/Ollama."
                    self.settings_status.configure(text=text[:400])
                    self._log("Проверка ИИ: " + text)
                elif kind == "screenshot":
                    self._show_screenshot(msg[1])
                elif kind == "bot_stopped":
                    self.btn_start.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    self.btn_login.configure(state="disabled")
                    self.bot_status.configure(text="Бот остановлен")
                    self.refresh_chats()
        except queue.Empty:
            pass
        if (self.shot_auto.get() and self.bot_thread and self.bot_thread.is_alive()
                and time.time() - self._last_shot_req > 10):
            self._last_shot_req = time.time()
            self.shot_event.set()
        self._update_presence()
        self.root.after(200, self._poll_queue)

    def _on_close(self) -> None:
        try:
            self._stop_bot()
            self._force_close_browser()  # the browser must not outlive the app
            self.store.close()
        except Exception:
            pass
        self.root.destroy()


def run_gui() -> int:
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0
