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

import hashlib
import json
import logging
import random
import re
import subprocess
import sys
import time
from pathlib import Path

from .brain import detect_system_message
from .config import (BotConfig, ensure_playwright_browsers_path, load_json,
                     resolve_app_path)
from .netprobe import INIT_SCRIPT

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


# UI texts that are page chrome, never a chat with a person. A real chat
# row on masked.love looks like (confirmed from a live semantics dump):
#   "ищу человека с кем можно погулять «Приветик» 20:57 1"
# i.e. ad text + «last message» + HH:MM + unread count, in ONE node.
# The "Мои объявления 20" header must NOT become a chat.
UI_LABEL_PREFIXES = ("мои объявления", "мои анкеты", "объявления",
                     "добавить объявление", "создать объявление")
UI_LABELS = {"чат", "чаты", "добавить", "профиль", "главная", "лента",
             "онлайн", "рядом", "поиск", "настройки", "меню", "назад",
             "загрузка", "подождите", "подождите...", "ещё", "еще"}

ROW_RE = re.compile(
    r"^(?P<ad>.*?)\s*«(?P<msg>[^»]*)»\s+(?P<time>\d{1,2}:\d{2})"
    r"(?:\s+(?P<unread>\d{1,3}))?\s*$")
TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
COUNT_RE = re.compile(r"^\d{1,3}$")


def _norm(label: str) -> str:
    return " ".join(str(label or "").split())


def is_ui_label(label: str) -> bool:
    low = _norm(label).lower()
    if not low or low in UI_LABELS:
        return True
    return any(low.startswith(p) for p in UI_LABEL_PREFIXES)


def parse_chat_row(label: str) -> dict | None:
    """Parse one chat-list row label into {ad, preview, time, unread}."""
    text = _norm(label)
    if len(text) < 3 or is_ui_label(text):
        return None
    m = ROW_RE.match(text)
    if not m:
        return None
    ad = m.group("ad").strip(" •·-")
    unread = int(m.group("unread") or 0)
    return {"ad": ad, "preview": m.group("msg").strip(),
            "time": m.group("time"), "unread": unread}


def chat_key(parsed: dict) -> str:
    """Stable-ish identity of a chat row (changes only with a new message)."""
    raw = f"{parsed.get('ad', '')}|{parsed.get('preview', '')}".lower()
    return "sem:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:14]


def chat_display(parsed: dict) -> str:
    """Human-readable chat title for the GUI."""
    ad = (parsed.get("ad") or "").strip()
    preview = (parsed.get("preview") or "").strip()
    when = (parsed.get("time") or "").strip()
    head = ad[:44] + ("…" if len(ad) > 44 else "") if ad else "Диалог"
    if preview:
        return f"{head} — «{preview[:38]}» {when}".strip()
    return head


def _parse_row_pieces(pieces: list[dict]) -> dict | None:
    """Rebuild a row from split fragments (ad / preview / time / count).

    Tolerant about shapes: the time may be a standalone fragment or
    embedded in the ad text; the preview may lack «» quotes (then it is
    the lowest text fragment under the ad).
    """
    time_s, unread, texts = "", 0, []
    for p in sorted(pieces, key=lambda p: (p["y"], p["x"])):
        label = p["label"]
        if TIME_RE.match(label) and not time_s:
            time_s = label
        elif COUNT_RE.match(label) and len(label) <= 2:
            unread = int(label)
        else:
            texts.append(label)
    if not texts:
        return None
    joined = " ".join(texts)
    m = re.search(r"«([^»]*)»", joined)
    if m:
        preview = m.group(1).strip()
        ad = re.sub(r"«[^»]*»", "", joined).strip(" •·-")
    elif len(texts) >= 2:
        ad = " ".join(texts[:-1]).strip(" •·-")
        preview = texts[-1].strip()
    else:
        ad, preview = texts[0], ""
    if not time_s:
        tm = re.search(r"(\d{1,2}:\d{2})", ad)
        if tm:
            time_s = tm.group(1)
            ad = (ad[:tm.start()] + ad[tm.end():]).strip(" •·-")
    if not time_s or (not ad and not preview) or is_ui_label(ad or joined):
        return None
    return {"ad": ad, "preview": preview, "time": time_s, "unread": unread}


def merge_chat_rows(seen: dict, order: list, rows: list[dict]) -> int:
    """Accumulate rows across snapshots/scrolls; returns new count."""
    added = 0
    for r in rows:
        k = chat_key(r)
        if k not in seen:
            order.append(k)
            added += 1
        seen[k] = r  # freshest coordinates win
    return added


def chat_rows_from_nodes(nodes: list[dict], width: int, height: int) -> list[dict]:
    """Pick chat-list rows out of semantics nodes.

    Primary path: single merged nodes that parse as masked.love rows.
    Fallback: fragments of one row grouped by vertical overlap, then
    parsed structurally. Headers/nav/loading texts never become rows.
    """
    rows: list[dict] = []
    pieces: list[dict] = []
    seen_keys: set[str] = set()
    for n in nodes:
        label = _norm(n.get("label", ""))
        x, y = float(n.get("x", 0)), float(n.get("y", 0))
        w, h = float(n.get("w", 0)), float(n.get("h", 0))
        if y < height * 0.04 or y > height * 0.88:
            continue  # status bar / bottom navigation zones
        parsed = parse_chat_row(label)
        if parsed is not None and w >= width * 0.3 and 16 <= h <= 240:
            key = chat_key(parsed)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rows.append({**parsed, "label": label,
                         "cx": x + w / 2, "cy": y + h / 2, "y": y})
            continue
        if len(label) >= 1 and not is_ui_label(label):
            pieces.append({"label": label, "x": x, "y": y, "w": w, "h": h})
    if rows:
        return sorted(rows, key=lambda r: (r["y"], r["cx"]))
    # Fallback: group fragments of one visual row (ranges close in Y).
    bands: list[dict] = []
    for p in sorted(pieces, key=lambda p: (p["y"], p["x"])):
        if bands and p["y"] - bands[-1]["y1"] <= 10:
            band = bands[-1]
            band["items"].append(p)
            band["y0"] = min(band["y0"], p["y"])
            band["y1"] = max(band["y1"], p["y"] + p["h"])
        else:
            bands.append({"y0": p["y"], "y1": p["y"] + p["h"], "items": [p]})
    for band in bands:
        items = band["items"]
        x0 = min(p["x"] for p in items)
        x1 = max(p["x"] + p["w"] for p in items)
        if x1 - x0 < width * 0.35:
            continue
        parsed = _parse_row_pieces(items)
        if parsed is None:
            continue
        key = chat_key(parsed)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        rows.append({**parsed,
                     "label": f"{parsed['ad']} «{parsed['preview']}» {parsed['time']}".strip(),
                     "cx": (x0 + x1) / 2, "cy": (band["y0"] + band["y1"]) / 2,
                     "y": band["y0"]})
    return sorted(rows, key=lambda r: (r["y"], r["cx"]))


INPUT_HINTS = ("введите сообщение", "напишите сообщение", "написать сообщение",
               "текст сообщения", "ваше сообщение", "сообщение…", "сообщение...",
               "напиши сообщение", "type a message", "write a message")
INPUT_EXACT = {"сообщение", "сообщение...", "сообщение…", "message"}


def has_message_input(nodes: list[dict], height: int = 0) -> bool:
    """True when an open conversation shows its message composer.

    Precise on purpose: the chat LIST can contain a search textbox
    (top of the screen) — mistaking it for the composer once made the
    bot 'go back' out of the list and lose every chat. The composer
    lives at the BOTTOM, so with a known height only bottom nodes
    count; composer-specific hints also count.
    """
    for n in nodes:
        low = _norm(n.get("label", "")).lower()
        is_field = n.get("role") == "textbox" or low in INPUT_EXACT \
            or any(h in low for h in INPUT_HINTS)
        if not is_field:
            continue
        if height:
            cy = float(n.get("y", 0)) + float(n.get("h", 0)) / 2
            if cy < height * 0.62:
                continue  # search field / header input, not the composer
        return True
    return False


def screen_state(nodes: list[dict], height: int = 0) -> str:
    """Classify the visible screen: 'list' | 'chat' | 'other'.

    Chat-list ROWS are the strongest signal (their «msg» HH:MM pattern
    never appears inside a conversation), then the bottom composer,
    then the bottom navigation. This ordering matters: a search box
    on the list must not turn it into a 'chat'.
    """
    row_like = sum(1 for n in nodes if parse_chat_row(n.get("label", "")))
    if row_like >= 1:
        return "list"
    if has_message_input(nodes, height):
        return "chat"
    lows = [_norm(n.get("label", "")).lower() for n in nodes]
    nav_hits = sum(1 for w in ("чат", "добавить", "профиль")
                   if any(l.startswith(w) for l in lows))
    if nav_hits >= 2:
        return "list"
    return "other"


def message_labels_from_nodes(nodes: list[dict], width: int, height: int) -> list[str]:
    """Message bubble texts of an OPEN chat (sender unknown -> 'them').

    Chat-list previews (row pattern), headers, nav and UI texts are
    excluded, so a chat list can never be misread as a conversation.
    """
    out: list[str] = []
    for n in sorted(nodes, key=lambda n: (float(n.get("y", 0)), float(n.get("x", 0)))):
        label = _norm(n.get("label", ""))
        if len(label) < 2 or is_ui_label(label):
            continue
        if detect_system_message(label):
            continue  # date dividers, 'chat deleted', read/online marks
        y = float(n.get("y", 0))
        if y < height * 0.13 or y > height * 0.86:
            continue  # chat header / input zone
        if TIME_RE.match(label) or parse_chat_row(label):
            continue
        if out and out[-1] == label:
            continue  # parent/child duplicate
        out.append(label)
    return out


def is_chat_list_screen(nodes: list[dict], height: int = 0) -> bool:
    """True when the visible screen is the tab/chat-list screen."""
    return screen_state(nodes, height) == "list"


def is_loading(nodes: list[dict]) -> bool:
    """True when Flutter shows a loading state instead of content."""
    for n in nodes:
        low = _norm(n.get("label", "")).lower()
        if "загруз" in low or "подожд" in low or n.get("role") == "progressbar":
            return True
    return False


def kill_browsers_for_profile(profile_dir: str) -> int:
    """Force-kill leftover Chromium processes using our profile dir.

    OS-level only (no Playwright calls), so it is safe to invoke from
    any thread as a last resort when graceful close did not finish.
    Returns how many processes were signalled (best effort).
    """
    if not profile_dir:
        return 0
    try:
        if sys.platform.startswith("win"):
            needle = profile_dir.replace("'", "''")
            cmd = ("Get-CimInstance Win32_Process | Where-Object { "
                   f"$_.CommandLine -and $_.CommandLine.Contains('{needle}') }} | "
                   "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                   "-ErrorAction SilentlyContinue }")
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                            "-Command", cmd], timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return 1
        subprocess.run(["pkill", "-f", f"user-data-dir={profile_dir}"],
                       timeout=10, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        return 1
    except Exception:
        return 0


class MaskedLoveBrowser:
    def __init__(self, bot: BotConfig, selectors_path: Path):
        self.bot = bot
        self.selectors = load_json(selectors_path)
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self.last_list_diagnostics = ""
        # Absolute profile dir: used to force-kill leftover Chromium.
        self.profile_dir = str(Path(resolve_app_path(bot.user_data_dir)))
        # Optional callable set by the engine: True -> abort waits fast.
        self.should_stop = None
        self.last_open_diagnostics = ""
        self._open_dump_done = False
        self._current_chat: dict | None = None
        # Learned site-API endpoints ('by code' mode, see netprobe):
        # {"list": {...}, "messages": {...}, "send": {...}} templates.
        self._learned: dict[str, dict | None] = {"list": None, "messages": None,
                                                 "send": None}
        # Auth/app headers seen on the app's own API calls — replayed
        # on our direct requests (the page session alone may not auth
        # the api.* subdomain).
        self._api_headers: dict = {}
        # Storage key NAMES seen in the page (values never recorded).
        self._storage_keys: dict = {"localStorage": [], "sessionStorage": []}
        self._tpl_fails = {"list": 0, "messages": 0, "send": 0}
        self._net_seen = 0
        self._net_log: list[dict] = []
        # API traffic capture: the reliable reading path (see apicapture).
        self._api_chats: dict[str, dict] = {}
        self._api_messages: dict[str, list[dict]] = {}
        self._api_current: str | None = None
        self._my_ids: set[str] = set()
        self._api_shapes: list[dict] = []

    def _stopped(self) -> bool:
        try:
            return bool(self.should_stop and self.should_stop())
        except Exception:
            return False

    def _wait(self, ms: int) -> bool:
        """Interruptible wait. Returns False when a stop was requested."""
        if self._page is None:
            time.sleep(ms / 1000)
            return not self._stopped()
        deadline = time.time() + ms / 1000
        while time.time() < deadline:
            if self._stopped():
                return False
            try:
                self._page.wait_for_timeout(min(200, max(1, int((deadline - time.time()) * 1000))))
            except Exception:
                time.sleep(0.2)
        return not self._stopped()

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
        try:  # bound every locator wait so Stop never hangs for 30 s
            self._page.set_default_timeout(10000)
        except Exception:
            pass
        self._attach_capture()
        # Work 'by code': instrument the page's own network layer
        # (fetch/XHR/WebSocket) before the app boots, learn its API
        # endpoints from real traffic, then replay them directly.
        try:
            self._context.add_init_script(script=INIT_SCRIPT)
        except Exception:
            pass
        try:
            self._page.evaluate(INIT_SCRIPT)
        except Exception:
            pass
        self._load_learned()

    def close(self) -> None:
        """Graceful close: page -> context -> browser -> driver.

        Every step is guarded AND logged: a silently swallowed failure
        here is exactly how a Chromium window stays open after Stop.
        """
        page, self._page = self._page, None
        if page is not None:
            try:
                page.close()
            except Exception as e:
                log.warning("page.close() failed: %s", e)
        for name in ("_context", "_browser"):
            obj = getattr(self, name)
            setattr(self, name, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception as e:
                    log.warning("%s.close() failed: %s", name, e)
        pw, self._pw = self._pw, None
        if pw is not None:
            try:
                pw.stop()
            except Exception as e:
                log.warning("playwright stop failed: %s", e)

    def force_close(self) -> None:
        """Close, then kill any Chromium still holding our profile."""
        self.close()
        killed = kill_browsers_for_profile(self.profile_dir)
        if killed:
            log.warning("Force-killed leftover Chromium for profile %s", self.profile_dir)

    def screenshot_bytes(self) -> bytes | None:
        """PNG of what the site looks like right now (GUI live view)."""
        if self._page is None:
            return None
        try:
            return self._page.screenshot(type="png")
        except Exception:
            return None

    # -- API traffic capture (the reliable reading path) ---------------------
    # Instead of scanning the canvas UI, we read the JSON the app itself
    # receives: REST responses + WebSocket frames. Server chat ids are
    # stable and senders are exact. Ingestion must NEVER break the bot,
    # so every handler swallows its own errors.
    def _attach_capture(self) -> None:
        try:
            self._page.on("response", self._on_api_response)
        except Exception:
            pass
        try:
            self._page.on("websocket", self._on_api_websocket)
        except Exception:
            pass

    def _on_api_response(self, resp) -> None:
        try:
            if resp.status != 200:
                return
            url = resp.url or ""
            try:
                ctype = (resp.headers or {}).get("content-type", "")
            except Exception:
                ctype = ""
            if "json" not in ctype and "/api" not in url and ".json" not in url:
                return
            text = resp.text()
            if not text or len(text) > 2_000_000:
                return
            self._ingest(json.loads(text), url)
        except Exception:
            pass

    def _on_api_websocket(self, ws) -> None:
        try:
            ws.on("framereceived", self._on_api_frame)
        except Exception:
            pass

    def _on_api_frame(self, payload) -> None:
        try:
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", "ignore")
            if not isinstance(payload, str):
                return
            s = payload.strip()
            if s.startswith(("{", "[")):
                self._ingest(json.loads(s), "ws", via_ws=True)
        except Exception:
            pass

    def _ingest(self, payload, url: str = "", via_ws: bool = False) -> None:
        try:
            from .apicapture import extract_all, payload_skeleton
            found = extract_all(payload, url=url, my_ids=self._my_ids)
            self._my_ids |= {str(x) for x in found.get("my_ids", ())}
            if len(self._api_shapes) < 15:
                self._api_shapes.append(
                    {"url": url[-80:], "shape": payload_skeleton(payload)})
            # Loose messages (no chat id of their own) may only be bound
            # to the open chat when the channel is chat-like — otherwise
            # feed/profile payloads would pollute the conversation.
            allow_bind = via_ws or "chat" in url or "message" in url or "dialog" in url
            for chat in found["chats"]:
                cur = self._api_chats.setdefault(chat["api_id"], dict(chat))
                for k, v in chat.items():
                    if v:
                        cur[k] = v
            for cid, msg in found["messages"]:
                target = cid or found.get("url_chat_id") or (
                    self._api_current if allow_bind else None)
                if not target:
                    continue
                target = str(target)
                lst = self._api_messages.setdefault(target, [])
                if msg.get("id"):
                    if any(m.get("id") == msg["id"] for m in lst):
                        continue
                elif any(m["sender"] == msg["sender"] and m["text"] == msg["text"]
                         for m in lst[-50:]):
                    continue
                lst.append(msg)
                lst.sort(key=lambda m: m.get("ts") or 0)
                del lst[:-200]
                chat = self._api_chats.setdefault(
                    target, {"api_id": target, "title": "", "last_text": "",
                             "unread": 0, "updated": 0.0})
                chat["last_text"] = msg["text"][:200]
                if msg.get("ts"):
                    chat["updated"] = msg["ts"]
            return found
        except Exception:
            return None

    def _refresh_api_view(self) -> None:
        """Nudge the app to refetch its chat list (fills the API cache)."""
        if self._page is None:
            return
        nodes = self._nodes_safe()
        _, height = self._viewport()
        if screen_state(nodes, height) == "chat":
            return  # inside a chat: the engine re-opens chats anyway
        if self._tap_chat_tab(nodes):
            self._wait(1100)
            for _ in range(3):  # trigger lazy list pages, then back up
                self._scroll_list(650)
                if not self._wait(450):
                    break
            self._scroll_list(-3000)
            self._wait(300)

    def _harvest_auth(self) -> None:
        """Find the app's auth token in page storage (Flutter Web keeps
        shared_preferences in localStorage under 'flutter.*' keys).
        The VALUE never leaves memory: it only becomes the replayed
        Authorization header; dumps expose key NAMES only."""
        if self._page is None:
            return
        try:
            data = self._page.evaluate(
                """() => { const out = {ls: {}, ss: {}, lsKeys: [], ssKeys: []};
                     try { for (let i = 0; i < localStorage.length; i++) {
                             const k = localStorage.key(i); out.lsKeys.push(k);
                             if (/token|auth|access|session|jwt/i.test(k))
                               out.ls[k] = localStorage.getItem(k); } } catch (e) {}
                     try { for (let i = 0; i < sessionStorage.length; i++) {
                             const k = sessionStorage.key(i); out.ssKeys.push(k);
                             if (/token|auth|access|session|jwt/i.test(k))
                               out.ss[k] = sessionStorage.getItem(k); } } catch (e) {}
                     return out; }""")
        except Exception:
            return
        if not isinstance(data, dict):
            return
        self._storage_keys = {"localStorage": data.get("lsKeys") or [],
                              "sessionStorage": data.get("ssKeys") or []}
        cands: list[tuple[int, str]] = []
        for store_name in ("ls", "ss"):
            for k, v in (data.get(store_name) or {}).items():
                if not isinstance(v, str) or len(v) < 16:
                    continue
                score = 0
                lk = k.lower()
                if "access" in lk:
                    score += 3
                if "token" in lk:
                    score += 2
                if v.count(".") == 2:  # JWT shape
                    score += 2
                cands.append((score, v))
        if not cands:
            return
        cands.sort(key=lambda t: -t[0])
        token = cands[0][1].strip().strip('"')
        if token:
            self._api_headers["Authorization"] = (
                token if token.lower().startswith("bearer ")
                else f"Bearer {token}")

    # -- 'by code' mode: learn the API, then call it directly --------------
    def pump_network(self) -> None:
        """Drain the in-page capture queue and learn from the traffic."""
        if self._page is None:
            return
        self._harvest_auth()
        try:
            entries = self._page.evaluate(
                "() => { const a = window.__mlNet || []; window.__mlNet = []; return a; }")
        except Exception:
            return
        if not isinstance(entries, list):
            return
        for e in entries[:400]:
            self._ingest_entry(e)

    def _ingest_entry(self, e: dict) -> None:
        try:
            kind = e.get("kind")
            url = e.get("url", "") or ""
            if kind == "ws":
                self._net_seen += 1
                from .netprobe import decode_ws_payload
                payload = decode_ws_payload(e.get("body") or "")
                if payload is not None:
                    self._ingest(payload, url or "ws", via_ws=True)
                self._note_net("WS", url, e)
                return
            method = (e.get("method") or "GET").upper()
            try:  # remember auth headers from ANY app API call
                from .netprobe import replay_headers
                for k, v in replay_headers(e.get("headers") or {}).items():
                    if v:
                        self._api_headers[k] = v
            except Exception:
                pass
            body = e.get("body") or ""
            payload = None
            if body:
                try:
                    payload = json.loads(body)
                except Exception:
                    payload = None
            self._net_seen += 1
            found = self._ingest(payload, url) if payload is not None else None
            from .netprobe import learn_from_entry
            if learn_from_entry(self._learned, method=method, url=url,
                                headers=e.get("headers") or {},
                                req_body_text=e.get("reqBody") or "",
                                found=found):
                self._save_learned()
            self._note_net(method, url, e, payload)
        except Exception:
            pass

    def _note_net(self, method: str, url: str, e: dict, payload=None) -> None:
        try:
            from urllib.parse import urlsplit
            from .apicapture import payload_skeleton
            self._net_log.append({
                "m": method, "path": urlsplit(url).path,
                "st": e.get("status"), "ct": (e.get("ctype") or "")[:40],
                "shape": payload_skeleton(payload) if payload is not None else None})
            del self._net_log[:-60]
        except Exception:
            pass

    def _api_request(self, method: str, url: str, headers: dict | None = None,
                     body: str | None = None):
        """Call the site's API from inside the logged-in page (its own
        session does the auth). Returns (status, parsed_json|None)."""
        if self._page is None:
            return 0, None
        merged = dict(getattr(self, "_api_headers", {}) or {})
        merged.update(headers or {})
        headers = merged
        try:
            res = self._page.evaluate(
                """async ([method, url, headers, body]) => {
                     try {
                       const r = await fetch(url, {method: method,
                         headers: headers || {}, body: body || undefined,
                         credentials: 'include'});
                       const t = await r.text();
                       return {status: r.status, text: t.slice(0, 2000000)};
                     } catch (e) { return {status: 0, text: String(e)}; }
                   }""",
                [method, url, headers or {}, body])
        except Exception:
            return 0, None
        if not isinstance(res, dict):
            return 0, None
        # merged below: app auth headers are the fallback for every call
        payload = None
        try:
            payload = json.loads(res.get("text") or "")
        except Exception:
            payload = None
        if payload is not None:
            self._ingest(payload, url)
        return int(res.get("status") or 0), payload

    def _note_template_result(self, kind: str, ok: bool) -> None:
        if ok:
            self._tpl_fails[kind] = 0
            return
        self._tpl_fails[kind] = self._tpl_fails.get(kind, 0) + 1
        if self._tpl_fails[kind] >= 3 and self._learned.get(kind):
            log.warning("API template '%s' keeps failing — relearning", kind)
            self._learned[kind] = None
            self._save_learned()

    def _fetch_history(self, api_id: str) -> None:
        tpl = self._learned.get("messages")
        if not tpl:
            return
        url = tpl["url"].replace("{id}", str(api_id))
        _status, payload = self._api_request(tpl.get("method", "GET"), url,
                                             tpl.get("headers"))
        self._note_template_result("messages", payload is not None)

    def _api_send(self, text: str) -> bool:
        tpl = self._learned.get("send")
        if not tpl or not self._api_current:
            return False
        from .netprobe import build_send_request
        method, url, headers, body = build_send_request(
            tpl, str(self._api_current), text)
        status, _payload = self._api_request(method, url, headers, body)
        ok = status in (200, 201, 204)
        self._note_template_result("send", ok)
        if ok:
            self.pump_network()  # catch the echo for history/dedup
        return ok

    def _learned_path(self) -> Path:
        return Path(resolve_app_path("data/api_endpoints.json"))

    def _save_learned(self) -> None:
        try:
            p = self._learned_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(self._learned, ensure_ascii=False),
                         encoding="utf-8")
        except Exception:
            pass

    def _load_learned(self) -> None:
        try:
            data = json.loads(self._learned_path().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in ("list", "messages", "send"):
                    if isinstance(data.get(k), dict) and data[k].get("url"):
                        self._learned[k] = data[k]
        except Exception:
            pass
        # Known endpoints, extracted from the site's own app bundle
        # (CI probe of main.dart.js): seed the read-only GETs so 'by
        # code' mode starts immediately; real traffic replaces them
        # with header-carrying learned templates. Send is NOT seeded:
        # its body shape is learned from the app's own send call.
        seeds = {
            "list": {"method": "GET",
                     "url": "https://api.masked.love/messenger/chats",
                     "headers": {}, "seeded": True, "_count": 0},
            "messages": {"method": "GET",
                         "url": "https://api.masked.love/messenger/chat/{id}/history",
                         "headers": {}, "seeded": True},
        }
        for k, tpl in seeds.items():
            if not self._learned.get(k):
                self._learned[k] = tpl

    def api_ready(self) -> bool:
        return all(self._learned.get(k) for k in ("list", "messages", "send"))

    def api_status(self) -> str:
        def has(k):
            tpl = self._learned.get(k)
            if not tpl:
                return "нет"
            return "есть(из кода сайта)" if tpl.get("seeded") else "есть"
        mode = "ПО КОДУ (API сайта)" if self._api_chats else "по экрану (API пока молчит)"
        return (f"режим: {mode}; перехвачено пакетов: {self._net_seen}; "
                f"чатов из API: {len(self._api_chats)}; эндпоинты — список: {has('list')}, "
                f"история: {has('messages')}, отправка: {has('send')}")

    def schema_snapshot(self) -> dict:
        """REDACTED logged-in API schema: methods, paths and JSON shapes
        (field names + types) only — never values, texts or tokens.
        Safe to share for debugging; this is the 'logged-in слепок'."""
        import re as _re
        from urllib.parse import urlsplit
        from .apicapture import payload_skeleton

        def safe_path(url: str) -> str:
            return _re.sub(r"\d{5,}", "{id}", urlsplit(url or "").path)

        self.pump_network()
        mlnet = None
        try:
            mlnet = self._page.evaluate(
                "() => Array.isArray(window.__mlNet) ? window.__mlNet.length : -1")
        except Exception:
            pass
        snap: dict = {
            "kind": "maskedlove api schema (redacted: keys+types only)",
            "learned": {},
            "api_header_names": sorted((getattr(self, "_api_headers", {}) or {}).keys()),
            "storage_key_names": getattr(self, "_storage_keys", {}),
            "netprobe_pending": mlnet,
            "probes": [],
            "recent_requests": [
                {**r, "path": safe_path(r.get("path", ""))}
                for r in self._net_log[-40:]],
        }
        for k, tpl in self._learned.items():
            if tpl:
                snap["learned"][k] = {"method": tpl.get("method"),
                                      "path": safe_path(tpl.get("url", "")),
                                      "seeded": bool(tpl.get("seeded"))}
        tpl = self._learned.get("list")
        if tpl:
            status, payload = self._api_request(
                tpl.get("method", "GET"), tpl["url"], tpl.get("headers"))
            snap["probes"].append({
                "method": tpl.get("method", "GET"), "path": safe_path(tpl["url"]),
                "status": status, "chats_found": len(self._api_chats),
                "shape": payload_skeleton(payload) if payload is not None else None})
        mtpl = self._learned.get("messages")
        for aid in list(self._api_chats)[:2]:
            if not mtpl:
                break
            url = mtpl["url"].replace("{id}", str(aid))
            status, payload = self._api_request(
                mtpl.get("method", "GET"), url, mtpl.get("headers"))
            snap["probes"].append({
                "method": mtpl.get("method", "GET"), "path": safe_path(url),
                "status": status,
                "messages_found": len(self._api_messages.get(str(aid)) or []),
                "shape": payload_skeleton(payload) if payload is not None else None})
        return snap

    def write_api_schema(self) -> str:
        """Save schema_snapshot() to data/debug/api-schema.json."""
        p = Path(resolve_app_path("data/debug/api-schema.json"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.schema_snapshot(),
                                ensure_ascii=False, indent=2, default=str),
                     encoding="utf-8")
        return str(p)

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

    def enable_semantics(self, attempts: int = 4) -> bool:
        """Turn on Flutter accessibility so chats become readable nodes.

        The app loads asynchronously: the placeholder appears before
        the semantics tree is populated, so retry instead of giving up
        after a single click.
        """
        if self._page is None:
            return False
        for attempt in range(attempts):
            try:
                if self.semantics_nodes():
                    return True
            except Exception:
                pass
            try:
                self._page.evaluate(
                    "() => { const el = document.querySelector('flt-semantics-placeholder');"
                    " if (el) { el.click(); return true; } return false; }")
            except Exception:
                pass
            if not self._wait(900 if attempt == 0 else 1400):
                return False
        try:
            return bool(self.semantics_nodes())
        except Exception:
            return False

    def _has_chats_nav(self) -> bool:
        try:
            return pick_chat_tab(self.semantics_nodes()) is not None
        except Exception:
            return False

    def _viewport(self) -> tuple[int, int]:
        try:
            width, height = self._page.evaluate("() => [window.innerWidth, window.innerHeight]")
            return int(width), int(height)
        except Exception:
            return 460, 880

    def _rows_now(self) -> list[dict]:
        try:
            width, height = self._viewport()
            return chat_rows_from_nodes(self.semantics_nodes(), width, height)
        except Exception:
            return []

    def _nodes_safe(self) -> list[dict]:
        try:
            return self.semantics_nodes()
        except Exception:
            return []

    def _state(self) -> str:
        _, height = self._viewport()
        return screen_state(self._nodes_safe(), height)

    def _on_list_screen(self) -> bool:
        return self._state() == "list"

    def _tap_chat_tab(self, nodes: list[dict]) -> bool:
        tab = pick_chat_tab(nodes)
        if tab is not None:
            self._page.mouse.click(tab["x"] + tab["w"] / 2, tab["y"] + tab["h"] / 2)
            return True
        nav = _first_locator(self._page, self.selectors.get("nav_chats", []))
        if nav is not None:
            nav.click()
            return True
        return False

    def _scroll_list(self, dy: int) -> None:
        """Wheel-scroll the (virtualized) chat list on the canvas."""
        try:
            width, height = self._viewport()
            self._page.mouse.move(width / 2, height / 2)
            self._page.mouse.wheel(0, dy)
        except Exception:
            pass

    def _back_to_chats(self) -> bool:
        """Leave an open conversation and return to the chat list.

        Only SAFE exits, in order: a labelled back button, the «Чат»
        bottom tab, and — only when we know we are inside a chat —
        browser history back. No blind corner taps and no history
        jumps from unknown screens: a wrong 'back' is what used to
        throw the bot onto the feed, where no chat row can be found.
        """
        if self._on_list_screen():
            return True
        for n in self._nodes_safe():  # 1) labelled back button
            low = _norm(n.get("label", "")).lower()
            if low == "назад" or low.startswith("назад ") or low == "back":
                self._page.mouse.click(n["x"] + n["w"] / 2, n["y"] + n["h"] / 2)
                if self._wait(900) and self._on_list_screen():
                    return True
                break
        if self._tap_chat_tab(self._nodes_safe()):  # 2) bottom «Чат» tab
            if self._wait(1200) and self._on_list_screen():
                return True
        if self._state() == "chat":  # 3) history back, from a known chat
            try:
                self._page.go_back(wait_until="domcontentloaded", timeout=8000)
            except Exception:
                pass
            if self._wait(900) and self._on_list_screen():
                return True
        return self._on_list_screen()

    def go_to_chats(self) -> bool:
        """Open the «Чат» tab, then WAIT for the list to finish loading."""
        self.enable_semantics()
        _, height = self._viewport()
        nodes = self._nodes_safe()
        if screen_state(nodes, height) == "chat":
            self._back_to_chats()  # we are inside a conversation
            nodes = self._nodes_safe()
        if screen_state(nodes, height) == "list" and self._rows_now():
            return True  # already there
        if not self._tap_chat_tab(nodes):
            return screen_state(nodes, height) == "list"
        # Loading-aware wait: spinner/empty semantics at first is normal.
        deadline = time.time() + 12
        prev_count = -1
        while time.time() < deadline:
            if not self._wait(800):
                return False
            nodes = self._nodes_safe()
            rows = self._rows_now()
            if rows and len(rows) == prev_count:
                return True  # stable, fully rendered
            if rows:
                prev_count = len(rows)
            if screen_state(nodes, height) == "list" and not is_loading(nodes) \
                    and prev_count >= 0:
                return True
        return bool(self._rows_now()) or self._state() == "list"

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
            labels = [n["label"][:40] for n in nodes[:10]]
            _, height = self._viewport()
            parts.append(f"state={screen_state(nodes, height)}")
            parts.append(f"semantics_nodes={len(nodes)}")
            parts.append(f"rows={len(self._rows_now())}")
            parts.append(f"loading={is_loading(nodes)}")
            parts.append(f"api_chats={len(self._api_chats)}")
            parts.append(f"net={self._net_seen}; ep=list:{bool(self._learned.get('list'))}"
                         f"/history:{bool(self._learned.get('messages'))}"
                         f"/send:{bool(self._learned.get('send'))}")
            parts.append(f"labels={labels}")
        except Exception as e:
            parts.append(f"semantics_error={e}")
        return "; ".join(parts)

    def open_site(self) -> None:
        if self._page is None:
            raise BrowserBotError("Browser not started")
        self._page.goto(self.bot.site_url, wait_until="domcontentloaded", timeout=30000)
        # Flutter boots async (CanvasKit download + first frame): wait
        # until the semantics tree actually appears, up to ~20 s.
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.enable_semantics(attempts=1):
                break
            if not self._wait(1000):
                break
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
            self.pump_network()  # learn the API while the user logs in
            if not self._wait(2000):
                raise BrowserBotError("Остановлено пользователем во время ожидания входа.")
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
            try:  # API capture summary: shapes only, no message contents
                summary = {"api_chats": len(self._api_chats),
                           "messages_per_chat": {k: len(v) for k, v
                                                 in self._api_messages.items()},
                           "my_ids": sorted(self._my_ids),
                           "shapes": self._api_shapes}
                (debug / f"page-{stamp}-api.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")
            except Exception:
                pass
            try:  # 'by code' summary: learned endpoints + request shapes
                from urllib.parse import urlsplit
                learned_view = {}
                for k, v in self._learned.items():
                    if v:
                        learned_view[k] = {"method": v.get("method"),
                                           "path": urlsplit(v.get("url", "")).path}
                (debug / f"page-{stamp}-net.json").write_text(
                    json.dumps({"learned": learned_view,
                                "requests": self._net_log,
                                "net_seen": self._net_seen},
                               ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")
            except Exception:
                pass
            log.warning("Debug snapshot saved to %s (%s)", debug, reason)
        except Exception as e:
            log.warning("Could not save debug snapshot: %s", e)

    # -- inbox -------------------------------------------------------------
    def _api_chat_dicts(self) -> list[dict]:
        out: list[dict] = []
        for api_id, c in list(self._api_chats.items())[:50]:
            title = c.get("title") or (c.get("last_text") or "")[:60] \
                or f"Диалог {api_id}"
            out.append({"chat_id": f"api:{api_id}", "title": title[:80],
                        "preview": c.get("last_text", ""),
                        "unread": int(c.get("unread") or 0),
                        "api_id": api_id})
        return out

    def list_chats(self) -> list[dict]:
        """Return [{chat_id, title, unread}] using configured selectors."""
        self.pump_network()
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
        # API path (primary, 'by code'): ask the site's API directly
        # from inside the page; else use whatever traffic already gave
        # us; the screen is only a bootstrap/fallback now.
        tpl = self._learned.get("list")
        if tpl:
            _st, payload = self._api_request(tpl.get("method", "GET"),
                                             tpl["url"], tpl.get("headers"))
            self._note_template_result("list", payload is not None)
        elif self._api_chats:
            try:
                self._refresh_api_view()
            except Exception:
                pass
        if self._api_chats:
            return self._api_chat_dicts()
        # Flutter fallback: open the «Чат» tab and read semantics rows.
        # The list loads asynchronously — a spinner or a half-rendered
        # list on the first look is normal, so poll until rows are
        # stable (or a real timeout passes) instead of trusting the
        # first snapshot. Headers like «Мои объявления» are page chrome
        # and are filtered out by chat_rows_from_nodes().
        if not self.go_to_chats():
            self.last_list_diagnostics = self.diagnostics()
            return chats
        self.enable_semantics()
        seen: dict[str, dict] = {}
        order: list[str] = []
        # Loading-aware: poll until the row count is stable across two
        # snapshots (a half-rendered first snapshot is normal).
        deadline = time.time() + 25
        prev_count = -1
        while time.time() < deadline:
            merge_chat_rows(seen, order, self._rows_now())
            if seen and len(seen) == prev_count:
                break
            prev_count = len(seen)
            if not self._wait(900):
                break
        # The list is VIRTUALIZED: rows below the fold have no semantics
        # nodes until scrolled into view. With 20 chats only the first
        # screenful exists at first — collect the rest by scrolling,
        # then return to the top so coordinates are fresh.
        scrolls = 0
        while scrolls < 8 and not self._stopped():
            before = len(seen)
            self._scroll_list(650)
            scrolls += 1
            if not self._wait(700):
                break
            merge_chat_rows(seen, order, self._rows_now())
            if len(seen) == before:
                break  # no new rows: bottom reached (or no scrolling)
        for _ in range(scrolls + 1):
            self._scroll_list(-3000)
            if not self._wait(150):
                break
        merge_chat_rows(seen, order, self._rows_now())
        for key in order[:50]:
            row = seen[key]
            chats.append({"chat_id": chat_key(row), "title": chat_display(row),
                          "preview": row.get("preview", ""), "time": row.get("time", ""),
                          "unread": int(row.get("unread", 0)),
                          "_cx": row["cx"], "_cy": row["cy"]})
        if not chats:
            self.last_list_diagnostics = self.diagnostics()
        return chats

    def _match_row(self, chat: dict, rows: list[dict]) -> dict | None:
        """Find the on-screen row for a chat (API: by preview text;
        semantics: by derived key)."""
        if "api_id" in chat:
            preview = (chat.get("preview") or "").strip()
            for r in rows:
                rp = (r.get("preview") or "").strip()
                if preview and rp and (rp == preview or rp[:30] == preview[:30]):
                    return r
            title = chat.get("title") or ""
            for r in rows:
                if r.get("preview") and r["preview"] in title:
                    return r
            return None
        target = chat.get("chat_id", "")
        for r in rows:
            if chat_key(r) == target:
                return r
        return None

    def open_chat(self, chat: dict, force_ui: bool = False) -> bool:
        """Open a chat. Returns False only when it clearly did NOT open
        (still on the chat list) — the engine then skips this chat
        instead of reading the list as if it were a conversation."""
        self._current_chat = chat
        if "api_id" in chat or "_cx" in chat:  # canvas UI chat
            # Coordinates from the listing go stale after opening another
            # chat or scrolling, so FIND the row on screen by its id,
            # scrolling the virtualized list when needed.
            if "api_id" in chat:
                self._api_current = str(chat["api_id"])
                if not force_ui and (self._learned.get("messages")
                                     or self._learned.get("send")):
                    # 'By code': reading/replying needs no screen at all —
                    # but only commit to it when the API actually gave us
                    # this chat's data; otherwise fall through to the UI.
                    self._fetch_history(str(chat["api_id"]))
                    aid = str(chat["api_id"])
                    if self._api_messages.get(aid) or \
                            (self._api_chats.get(aid) or {}).get("last_text"):
                        return True
                    log.info("API gave no usable history for %s — UI open", aid)
                if not force_ui and self._page is not None:
                    # The app's own route (seen in the wild):
                    # https://masked.love/messages?id=<chatId> opens the
                    # conversation directly — no row hunting on screen.
                    try:
                        self._page.goto(
                            f"https://masked.love/messages?id={chat['api_id']}",
                            wait_until="domcontentloaded", timeout=30000)
                        self._wait(2500)
                        self.pump_network()
                        self._fetch_history(str(chat["api_id"]))
                        aid = str(chat["api_id"])
                        if self._state() == "chat" or self._api_messages.get(aid):
                            return True
                    except Exception:
                        pass
            target = chat.get("chat_id", "")
            _, height = self._viewport()
            if not self._on_list_screen():
                self._back_to_chats()
            scrolls = 0
            recovered = False
            last_keys: set[str] = set()
            while True:
                rows = self._rows_now()
                row = self._match_row(chat, rows)
                if row is not None:
                    self._page.mouse.click(row["cx"], row["cy"])
                    deadline = time.time() + 10
                    opened = False
                    while time.time() < deadline:
                        if not self._wait(700):
                            return False
                        nodes = self._nodes_safe()
                        if has_message_input(nodes, height):
                            opened = True
                            break
                        if screen_state(nodes, height) != "list" \
                                and not is_loading(nodes):
                            opened = True  # screen changed: conversation open
                            break
                    if not opened:
                        nodes = self._nodes_safe()
                        opened = (has_message_input(nodes, height)
                                  or screen_state(nodes, height) != "list")
                    if not opened:
                        log.warning("Chat %s did not open (still on the list)", target)
                    if opened:
                        self.pump_network()  # history lands in the API cache
                    return opened
                keys = {chat_key(r) for r in rows}
                if scrolls >= 8 or (scrolls > 0 and keys == last_keys):
                    if not recovered:
                        # We may not be on the list at all (a wrong 'back'
                        # earlier, a feed/profile screen...). Re-navigate
                        # to the chats tab once and search again.
                        recovered = True
                        log.warning("Chat row %s not visible (state=%s) — "
                                    "re-opening the chat list", target, self._state())
                        self.go_to_chats()
                        for _ in range(3):  # back to the very top
                            self._scroll_list(-3000)
                            if not self._wait(200):
                                break
                        scrolls = 0
                        last_keys = set()
                        continue
                    log.warning("Chat row %s not found on screen", target)
                    self.last_open_diagnostics = self.diagnostics()
                    if not self._open_dump_done:
                        self._open_dump_done = True
                        self.dump_debug("chat row not found")
                    return False
                last_keys = keys
                self._scroll_list(650)
                scrolls += 1
                if not self._wait(700):
                    return False
        href = chat.get("chat_id", "")
        if href.startswith("http"):
            self._page.goto(href, wait_until="domcontentloaded", timeout=30000)
        elif href.startswith("/"):
            self._page.goto(f"https://masked.love{href}", wait_until="domcontentloaded", timeout=30000)
        else:
            items = _first_locator(self._page, self.selectors.get("chat_items", []))
            if items is not None:
                items.first.click()
        self._wait(random.randint(800, 1500))
        return True

    def read_messages(self) -> list[dict]:
        """Return [{sender: 'them'|'me', text}] from the open chat."""
        self.pump_network()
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
        if self._api_current and self._learned.get("messages"):
            self._fetch_history(str(self._api_current))  # direct, 'by code'
        if not messages and self._api_current:
            # API path (primary): exact messages with exact senders for
            # the chat we just opened. They may still be loading — the
            # app fetches history right after the tap — so wait briefly.
            api_msgs = self._api_messages.get(str(self._api_current)) or []
            deadline = time.time() + 4
            while not api_msgs and time.time() < deadline:
                if not self._wait(600):
                    break
                api_msgs = self._api_messages.get(str(self._api_current)) or []
            messages = [{"sender": m["sender"], "text": m["text"]}
                        for m in api_msgs[-50:]]
        if not messages:
            # Flutter fallback: message texts are semantics labels. Sender
            # cannot be told apart here; the engine skips texts it sent.
            # The chat may still be loading: wait briefly for content.
            # If we are still on the chat LIST, return nothing — reading
            # list rows as messages created phantom chats before.
            try:
                width, height = self._viewport()
                deadline = time.time() + 6
                labels: list[str] = []
                while True:
                    nodes = self.semantics_nodes()
                    if screen_state(nodes, height) == "list":
                        return []
                    labels = message_labels_from_nodes(nodes, width, height)
                    if labels or time.time() >= deadline:
                        break
                    if not self._wait(700):
                        break
                messages = [{"sender": "them", "text": t} for t in labels]
            except Exception:
                pass
        return messages

    def send_message(self, text: str) -> None:
        if self._api_current and self._learned.get("send"):
            if self._api_send(text):
                return  # sent 'by code', no screen interaction at all
            # Direct send failed: fall back to typing in the UI, which
            # needs the conversation actually open on screen.
            if self._current_chat is not None and self._state() != "chat":
                try:
                    self.open_chat(self._current_chat, force_ui=True)
                except Exception:
                    pass
        box = _first_locator(self._page, self.selectors.get("message_input", []))
        if box is None:
            # Flutter fallback: tap the message field at the bottom; the
            # engine then exposes a real <input> we can type into. The
            # field appears asynchronously — poll for it, re-tap once.
            try:
                width, height = self._viewport()
                deadline = time.time() + 6
                retapped = False
                while time.time() < deadline:
                    self._page.mouse.click(int(width) / 2, int(height) * 0.94)
                    if not self._wait(700):
                        break
                    flutter_input = self._page.locator(
                        "flt-text-editing-host input, flt-text-editing-host textarea").first
                    if flutter_input.count() > 0:
                        flutter_input.fill(text)
                        self._page.keyboard.press("Enter")
                        self._wait(random.randint(800, 1600))
                        return
                    if retapped:
                        break
                    retapped = True
            except Exception:
                pass
            self.dump_debug("message input not found")
            raise BrowserBotError("Message input not found — fix selectors.json (see data/debug/).")
        box.click()
        box.fill(text)
        self._wait(random.randint(400, 900))
        btn = _first_locator(self._page, self.selectors.get("send_button", []))
        if btn is not None:
            btn.click()
        else:
            box.press("Enter")
        self._wait(random.randint(800, 1600))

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
            self._wait(random.randint(500, 900))
            confirm = _first_locator(self._page, self.selectors.get("delete_confirm_button", []))
            if confirm is not None:
                confirm.click()
                self._wait(random.randint(500, 900))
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
