"""Masked Love browser automation via Playwright.

Design notes:
- Persistent browser profile: you log in ONCE manually in the opened
  window; the session is reused on later runs. The bot never asks for
  or stores your password.
- Selectors live in selectors.json (several fallbacks per element).
  If the site layout differs, run `calibrate` and fix selectors.json —
  no code changes needed.
- No CAPTCHA / anti-spam bypass. If a captcha or verification wall
  appears, the bot pauses and tells you to solve it manually.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from pathlib import Path

from .config import (BotConfig, ensure_playwright_browsers_path, load_json,
                     resolve_app_path)

log = logging.getLogger(__name__)

CAPTCHA_HINTS = ("captcha", "капча", "я не робот", "i'm not a robot", "verify you are human")


class BrowserBotError(RuntimeError):
    pass


def _first_locator(page, selectors: list[str]):
    """Return the first locator that matches anything, or None."""
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                return loc.first
        except Exception:
            continue
    return None


# --- Flutter Web (CanvasKit) helpers --------------------------------------
# masked.love is a Flutter app rendered on <canvas>: there are no DOM
# elements for chats. With accessibility semantics enabled, Flutter
# mirrors widgets as <flt-semantics> nodes — that is what we read.

def pick_chat_tab(nodes: list[dict]) -> dict | None:
    """Find the bottom-nav «Чат» node among semantics nodes."""
    candidates = [n for n in nodes
                  if " ".join(str(n.get("label", "")).split()).lower().startswith("чат")]
    if not candidates:
        return None
    return max(candidates, key=lambda n: n.get("y", 0))  # bottom nav = lowest


def chat_rows_from_nodes(nodes: list[dict], width: int, height: int) -> list[dict]:
    """Heuristically pick chat-list rows out of semantics nodes."""
    nav_labels = {"чат", "добавить", "профиль"}
    best: dict[str, dict] = {}
    pieces: list[dict] = []
    for n in nodes:
        label = " ".join(str(n.get("label", "")).split())
        if len(label) < 2 or label.lower() in nav_labels:
            continue
        x, y = float(n.get("x", 0)), float(n.get("y", 0))
        w, h = float(n.get("w", 0)), float(n.get("h", 0))
        if y < height * 0.04 or y > height * 0.88:
            continue  # status bar / bottom navigation zones
        pieces.append({"label": label, "x": x, "y": y, "w": w, "h": h})
        if h < 20 or h > 200 or w < width * 0.3:
            continue
        row = {"label": label, "cx": x + w / 2, "cy": y + h / 2, "area": w * h, "y": y}
        if label not in best or row["area"] < best[label]["area"]:
            best[label] = row  # parent/child duplicates: keep the smallest
    rows = sorted(best.values(), key=lambda r: (r["y"], r["cx"]))
    if rows:
        return rows
    # Fallback: Flutter often splits one row into small pieces
    # (avatar letter, name, preview, time). Merge pieces that share a
    # vertical band into a single row.
    bands: list[list[dict]] = []
    for p in sorted(pieces, key=lambda p: (p["y"] + p["h"] / 2, p["x"])):
        cy = p["y"] + p["h"] / 2
        if bands and abs(cy - (bands[-1][0]["y"] + bands[-1][0]["h"] / 2)) <= 30:
            bands[-1].append(p)
        else:
            bands.append([p])
    merged: list[dict] = []
    for band in bands:
        band.sort(key=lambda p: p["x"])
        label = " • ".join(p["label"] for p in band)
        x0 = min(p["x"] for p in band)
        x1 = max(p["x"] + p["w"] for p in band)
        y0 = min(p["y"] for p in band)
        y1 = max(p["y"] + p["h"] for p in band)
        if x1 - x0 < width * 0.35 or len(label) < 3:
            continue
        merged.append({"label": label, "cx": (x0 + x1) / 2, "cy": (y0 + y1) / 2,
                       "area": (x1 - x0) * (y1 - y0), "y": y0})
    return merged


class MaskedLoveBrowser:
    def __init__(self, bot: BotConfig, selectors_path: Path):
        self.bot = bot
        self.selectors = load_json(selectors_path)
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self.last_list_diagnostics = ""

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        # Install and launch MUST share one stable browsers directory.
        # In a frozen exe Playwright would otherwise look inside the
        # temporary _MEIxxxx extraction folder (see config.py).
        browsers_path = ensure_playwright_browsers_path()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise BrowserBotError(
                "Playwright is not installed. Run: pip install -r requirements.txt "
                "&& playwright install chromium"
            ) from e
        self._pw = sync_playwright().start()
        profile = Path(resolve_app_path(self.bot.user_data_dir))
        profile.mkdir(parents=True, exist_ok=True)
        try:
            self._context = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=self.bot.headless,
            # The site is a mobile Flutter app; a phone-sized viewport
            # makes it fill the window instead of a narrow centered frame.
            viewport={"width": 460, "height": 880},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36"
                ),
            )
        except Exception as e:
            message = str(e)
            if "Executable doesn't exist" in message or "playwright install" in message:
                try:
                    self._pw.stop()
                except Exception:
                    pass
                self._pw = None
                raise BrowserBotError(
                    f"Chromium для Playwright не найден (папка браузеров: {browsers_path}). "
                    "Открой вкладку «Настройки» и нажми «Скачать браузер», либо выполни "
                    "команду install-browser, затем снова нажми «Старт бота»."
                ) from e
            raise
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

    def close(self) -> None:
        for obj in (self._context, self._browser):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass

    # -- helpers -----------------------------------------------------------
    def _check_captcha(self) -> bool:
        try:
            text = (self._page.inner_text("body") or "").lower()
        except Exception:
            return False
        return any(h in text for h in CAPTCHA_HINTS)

    # -- Flutter semantics ---------------------------------------------------
    def semantics_nodes(self) -> list[dict]:
        """All visible Flutter semantics nodes: label/role/geometry."""
        return self._page.evaluate(
            """() => Array.from(document.querySelectorAll('flt-semantics')).map(el => {
                const r = el.getBoundingClientRect();
                return {label: (el.getAttribute('aria-label') || el.textContent || '').trim(),
                        role: el.getAttribute('role') || '',
                        x: r.x, y: r.y, w: r.width, h: r.height};
            }).filter(n => n.label && n.w > 0 && n.h > 0)"""
        )

    def enable_semantics(self) -> bool:
        """Turn on Flutter accessibility so chats become readable nodes."""
        if self._page is None:
            return False
        try:
            if self.semantics_nodes():
                return True
        except Exception:
            pass
        try:
            self._page.evaluate(
                "() => { const el = document.querySelector('flt-semantics-placeholder');"
                " if (el) { el.click(); return true; } return false; }")
            self._page.wait_for_timeout(1200)
        except Exception:
            pass
        try:
            return bool(self.semantics_nodes())
        except Exception:
            return False

    def _has_chats_nav(self) -> bool:
        try:
            return pick_chat_tab(self.semantics_nodes()) is not None
        except Exception:
            return False

    def go_to_chats(self) -> bool:
        """Open the «Чат» tab (semantics node, DOM selector, in that order)."""
        self.enable_semantics()
        try:
            tab = pick_chat_tab(self.semantics_nodes())
        except Exception:
            tab = None
        if tab is not None:
            self._page.mouse.click(tab["x"] + tab["w"] / 2, tab["y"] + tab["h"] / 2)
            self._page.wait_for_timeout(1500)
            return True
        nav = _first_locator(self._page, self.selectors.get("nav_chats", []))
        if nav is not None:
            nav.click()
            self._page.wait_for_timeout(1500)
            return True
        return False

    def diagnostics(self) -> str:
        """Short state dump for the log when chats are not detected."""
        parts = []
        try:
            parts.append(f"url={self._page.url}")
        except Exception:
            pass
        try:
            placeholder = self._page.locator("flt-semantics-placeholder").count()
            parts.append(f"semantics_placeholder={placeholder}")
        except Exception:
            pass
        try:
            nodes = self.semantics_nodes()
            labels = [n["label"][:40] for n in nodes[:8]]
            parts.append(f"semantics_nodes={len(nodes)}")
            parts.append(f"labels={labels}")
        except Exception as e:
            parts.append(f"semantics_error={e}")
        return "; ".join(parts)

    def open_site(self) -> None:
        if self._page is None:
            raise BrowserBotError("Browser not started")
        self._page.goto(self.bot.site_url, wait_until="domcontentloaded", timeout=30000)
        self._page.wait_for_timeout(1500)
        self.enable_semantics()
        if self._check_captcha():
            raise BrowserBotError(
                "Captcha/verification detected. Solve it manually in the browser window, "
                "then restart the bot."
            )

    def wait_for_login(self, timeout_sec: int = 180, confirm_event=None, stop_event=None) -> None:
        """Wait until the user logs in manually (inbox/chat element appears).

        If confirm_event (threading.Event) is given, the GUI button
        «Я залогинился» can set it to continue even when the chat-list
        selectors do not match the site's current markup.
        """
        print("Открой окно браузера и войди в свой аккаунт Masked Love вручную.")
        print("Бот продолжит автоматически, как только увидит список чатов.")
        print("Если вход уже выполнен, а бот не видит его сам — нажми «✅ Я залогинился» в программе.")
        deadline = time.time() + timeout_sec
        inbox_sel = self.selectors.get("chat_list", [])
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise BrowserBotError("Остановлено пользователем во время ожидания входа.")
            if confirm_event is not None and confirm_event.is_set():
                print("Вход подтверждён вручную кнопкой «Я залогинился».")
                return
            if _first_locator(self._page, inbox_sel) is not None:
                print("Вход обнаружен, запускаю мониторинг чатов.")
                return
            if self._has_chats_nav():
                print("Вход обнаружен (Flutter), запускаю мониторинг чатов.")
                return
            if self._check_captcha():
                print("Вижу капчу — реши её вручную в окне браузера.")
            self._page.wait_for_timeout(2000)
        raise BrowserBotError("Login timeout — chat list did not appear. Check selectors.json.")

    def dump_debug(self, reason: str) -> None:
        debug = Path(resolve_app_path(self.bot.debug_dir))
        debug.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        try:
            html = self._page.content()
            (debug / f"page-{stamp}.html").write_text(html, encoding="utf-8")
            self._page.screenshot(path=str(debug / f"page-{stamp}.png"))
            try:  # Flutter: the semantics tree is the useful dump, not HTML
                nodes = self.semantics_nodes()
                (debug / f"page-{stamp}-semantics.json").write_text(
                    json.dumps(nodes, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            log.warning("Debug snapshot saved to %s (%s)", debug, reason)
        except Exception as e:
            log.warning("Could not save debug snapshot: %s", e)

    # -- inbox -------------------------------------------------------------
    def list_chats(self) -> list[dict]:
        """Return [{chat_id, title, unread}] using configured selectors."""
        chats: list[dict] = []
        items = _first_locator(self._page, self.selectors.get("chat_items", []))
        count = 0
        if items is not None:
            try:
                count = items.count()
            except Exception:
                count = 0
        for i in range(min(count, 50)):  # bounded
            try:
                el = items.nth(i)
                href = el.get_attribute("href") or ""
                text = (el.inner_text() or "").strip()
                chat_id = href or f"chat-{i}"
                chats.append({"chat_id": chat_id, "title": text[:80], "unread": "•" in text})
            except Exception:
                continue
        if chats:
            return chats
        # Flutter fallback: open the «Чат» tab and read semantics rows.
        if not self.go_to_chats():
            self.last_list_diagnostics = self.diagnostics()
            return chats
        self.enable_semantics()
        try:
            width, height = self._page.evaluate("() => [window.innerWidth, window.innerHeight]")
            nodes = self.semantics_nodes()
        except Exception:
            self.last_list_diagnostics = self.diagnostics()
            return chats
        for i, row in enumerate(chat_rows_from_nodes(nodes, int(width), int(height))[:50]):
            name = re.split(r"[\n,•|]", row["label"])[0].strip()[:40] or f"chat-{i}"
            chats.append({"chat_id": f"sem:{name}", "title": row["label"][:80],
                          "_cx": row["cx"], "_cy": row["cy"]})
        if not chats:
            self.last_list_diagnostics = self.diagnostics()
        return chats

    def open_chat(self, chat: dict) -> None:
        if "_cx" in chat and "_cy" in chat:  # Flutter semantics row: tap it
            self._page.mouse.click(chat["_cx"], chat["_cy"])
            self._page.wait_for_timeout(random.randint(900, 1500))
            return
        href = chat.get("chat_id", "")
        if href.startswith("http"):
            self._page.goto(href, wait_until="domcontentloaded", timeout=30000)
        elif href.startswith("/"):
            self._page.goto(f"https://masked.love{href}", wait_until="domcontentloaded", timeout=30000)
        else:
            items = _first_locator(self._page, self.selectors.get("chat_items", []))
            if items is not None:
                items.first.click()
        self._page.wait_for_timeout(random.randint(800, 1500))

    def read_messages(self) -> list[dict]:
        """Return [{sender: 'them'|'me', text}] from the open chat."""
        messages: list[dict] = []
        incoming = _first_locator(self._page, self.selectors.get("incoming_messages", []))
        outgoing = _first_locator(self._page, self.selectors.get("outgoing_messages", []))
        if incoming is not None:
            try:
                for i in range(min(incoming.count(), 50)):
                    text = (incoming.nth(i).inner_text() or "").strip()
                    if text:
                        messages.append({"sender": "them", "text": text})
            except Exception:
                pass
        if outgoing is not None:
            try:
                for i in range(min(outgoing.count(), 50)):
                    text = (outgoing.nth(i).inner_text() or "").strip()
                    if text:
                        messages.append({"sender": "me", "text": text})
            except Exception:
                pass
        if not messages:
            # Flutter fallback: message texts are semantics labels. Sender
            # cannot be told apart here; the engine skips texts it sent.
            try:
                width, height = self._page.evaluate("() => [window.innerWidth, window.innerHeight]")
                for row in chat_rows_from_nodes(self.semantics_nodes(), int(width), int(height)):
                    if row["cy"] < int(height) * 0.15:
                        continue  # chat header (name/status), not a message
                    messages.append({"sender": "them", "text": row["label"]})
            except Exception:
                pass
        return messages

    def send_message(self, text: str) -> None:
        box = _first_locator(self._page, self.selectors.get("message_input", []))
        if box is None:
            # Flutter fallback: tap the message field at the bottom; the
            # engine then exposes a real <input> we can type into.
            try:
                width, height = self._page.evaluate("() => [window.innerWidth, window.innerHeight]")
                self._page.mouse.click(int(width) / 2, int(height) * 0.94)
                self._page.wait_for_timeout(700)
                flutter_input = self._page.locator(
                    "flt-text-editing-host input, flt-text-editing-host textarea").first
                if flutter_input.count() > 0:
                    flutter_input.fill(text)
                    self._page.keyboard.press("Enter")
                    self._page.wait_for_timeout(random.randint(800, 1600))
                    return
            except Exception:
                pass
            self.dump_debug("message input not found")
            raise BrowserBotError("Message input not found — fix selectors.json (see data/debug/).")
        box.click()
        box.fill(text)
        self._page.wait_for_timeout(random.randint(400, 900))
        btn = _first_locator(self._page, self.selectors.get("send_button", []))
        if btn is not None:
            btn.click()
        else:
            box.press("Enter")
        self._page.wait_for_timeout(random.randint(800, 1600))

    def has_blocked_notice(self) -> bool:
        """True if the open chat shows a 'you are blocked' style notice."""
        if _first_locator(self._page, self.selectors.get("blocked_notice", [])) is not None:
            return True
        from .brain import BLOCKED_PHRASES
        try:
            text = (self._page.inner_text("body") or "").lower()
        except Exception:
            text = ""
        if any(p in text for p in BLOCKED_PHRASES):
            return True
        try:  # Flutter: notice text lives in semantics labels
            labels = " ".join(n["label"] for n in self.semantics_nodes()).lower()
            return any(p in labels for p in BLOCKED_PHRASES)
        except Exception:
            return False

    def delete_current_chat(self) -> bool:
        """Try to delete the open chat via configured selectors.

        Returns False when the site exposes no delete button we know of —
        the caller then only removes the chat from the local service list.
        """
        btn = _first_locator(self._page, self.selectors.get("delete_chat_button", []))
        if btn is None:
            return False
        try:
            btn.click()
            self._page.wait_for_timeout(random.randint(500, 900))
            confirm = _first_locator(self._page, self.selectors.get("delete_confirm_button", []))
            if confirm is not None:
                confirm.click()
                self._page.wait_for_timeout(random.randint(500, 900))
            return True
        except Exception:
            return False

    def calibrate(self) -> None:
        """Open the site and dump HTML so selectors can be tuned."""
        self.open_site()
        print("Браузер открыт. Войди в аккаунт и открой список чатов,")
        print("затем нажми Enter в этом терминале — HTML будет сохранён в data/debug/.")
        input()
        self.dump_debug("calibrate")
        print(f"Готово: смотри data/debug/ и обнови selectors.json")
