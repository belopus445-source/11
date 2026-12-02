"""Autonomous site probe: study masked.love's API from CI (no login).

Opens the public site in headless Chromium, records every network
request the app itself makes (paths, methods, statuses and JSON
*shapes* only — never header values, tokens or message texts), then
downloads the app's JS bundle and extracts API endpoints from the
code. Results land in probe-results/ and are committed back by the
probe-site workflow so they can be studied without the user having
to run or send anything.

Run:  python tools/site_probe.py [url]
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from masked_love_ai.apicapture import payload_skeleton  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "probe-results"
SITE = sys.argv[1] if len(sys.argv) > 1 else "https://masked.love/"

# Header names that must never even be recorded (values never are).
REDACT_QS = {"token", "key", "auth", "session", "password", "sign"}


def safe_url(url: str) -> str:
    """URL with query values replaced by '?' (keys stay visible)."""
    try:
        p = urlsplit(url)
    except Exception:
        return url[:200]
    qs = ""
    if p.query:
        keys = []
        for pair in p.query.split("&"):
            k = pair.split("=", 1)[0]
            keys.append(k + "=?")
        qs = "?" + "&".join(keys)
    return f"{p.scheme}://{p.netloc}{p.path}{qs}"


def body_skeleton(text: str):
    try:
        return payload_skeleton(json.loads(text))
    except Exception:
        return {"_text_len": len(text or "")}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    report: dict = {"site": SITE, "requests": [], "websockets": [],
                    "scripts": [], "errors": [], "storage_keys": [],
                    "cookie_names": [], "final_url": "", "title": ""}
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - CI environment issue
        report["errors"].append(f"playwright import: {exc}")
        _write(report, {})
        return 0

    seen_req: set[str] = set()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(
            viewport={"width": 460, "height": 880},
            locale="ru-RU", timezone_id="Europe/Moscow",
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0 Mobile Safari/537.36"))
        page = ctx.new_page()

        def on_request(req):
            key = f"{req.method} {req.url}"
            if key in seen_req:
                return
            seen_req.add(key)
            entry = {"method": req.method, "url": safe_url(req.url),
                     "resource": req.resource_type,
                     "header_names": sorted((req.headers or {}).keys())}
            try:
                if req.post_data:
                    entry["body"] = body_skeleton(req.post_data)
            except Exception:
                pass
            report["requests"].append(entry)

        def on_response(resp):
            surl = safe_url(resp.url)
            if ".js" in urlsplit(resp.url).path:
                if surl not in report["scripts"]:
                    report["scripts"].append(surl)
            ctype = (resp.headers or {}).get("content-type", "")
            if "json" not in ctype and "text" not in ctype:
                return
            for entry in report["requests"]:
                if entry["url"] == surl and "status" not in entry:
                    entry["status"] = resp.status
                    if "json" in ctype:
                        try:
                            entry["response"] = body_skeleton(resp.text())
                        except Exception:
                            pass
                    break

        def on_ws(ws):
            item = {"url": safe_url(ws.url), "frames": []}
            report["websockets"].append(item)

            def frame(payload):
                if len(item["frames"]) < 40:
                    item["frames"].append(body_skeleton(payload)
                                           if isinstance(payload, str)
                                           else {"_binary_len": len(payload or b"")})

            ws.on("framereceived", lambda p: frame(p.payload))
            ws.on("framesent", lambda p: frame(p.payload))

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("websocket", on_ws)
        page.on("pageerror", lambda e: report["errors"].append(str(e)[:300]))

        try:
            page.goto(SITE, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            report["errors"].append(f"goto: {exc}")
        page.wait_for_timeout(6000)
        # The app itself lives under /home/ (root is a landing page).
        try:
            page.goto("https://masked.love/home/",
                      wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            report["errors"].append(f"goto app: {exc}")
        page.wait_for_timeout(30000)  # Flutter boot + first API calls
        # Poke the UI a bit: the bottom nav (feed / chats) triggers the
        # app to call its list endpoints even before login.
        for fx in (0.12, 0.5, 0.88):
            try:
                page.mouse.click(int(460 * fx), int(880 * 0.96))
            except Exception:
                pass
            page.wait_for_timeout(4000)
        try:
            report["final_url"] = page.url
            report["title"] = page.title()
            report["storage_keys"] = page.evaluate(
                "() => { const o = []; for (let i = 0; i < localStorage.length;"
                " i++) o.push(localStorage.key(i)); return o; }") or []
            report["cookie_names"] = [c.get("name", "") for c in ctx.cookies()]
        except Exception as exc:
            report["errors"].append(f"meta: {exc}")

        findings = _study_js(ctx, report["scripts"], report)
        try:
            page.screenshot(path=str(OUT / "probe.png"))
        except Exception:
            pass
        browser.close()

    _write(report, findings)
    return 0


def _study_js(ctx, scripts: list[str], report: dict) -> dict:
    """Download the app's JS and extract API endpoints from the code."""
    findings: dict = {"urls": [], "paths": [], "snippets": []}
    targets = [s for s in scripts if "main" in s or s.endswith(".js")]
    if not any("main.dart" in t for t in targets):
        targets.append("https://masked.love/main.dart.js")
    for url in targets[:4]:
        try:
            resp = ctx.request.get(url, timeout=60000)
            code = resp.text()
        except Exception as exc:
            report["errors"].append(f"js {url}: {exc}")
            continue
        findings.setdefault("sizes", {})[url] = len(code)
        urls = set(re.findall(r"(?:https?|wss?)://[^\s\"'\\<>]{4,160}", code))
        findings["urls"] = sorted(set(findings["urls"]) | {
            u.rstrip(".,);]") for u in urls})
        paths = set(re.findall(
            r"[\"'`](/(?:[A-Za-z0-9_\-]+/){0,4}[A-Za-z0-9_\-/]{2,80})[\"'`]", code))
        findings["paths"] = sorted(set(findings["paths"]) | {
            p for p in paths if not p.endswith((".png", ".jpg", ".svg",
                                                ".css", ".woff", ".ttf"))})
        if "main.dart" in url:
            findings["messenger"] = _messenger_windows(code)
            findings["base_snippets"] = sorted(set(
                s.replace("\n", " ") for s in
                re.findall(r".{0,60}baseUrl.{0,120}", code)))[:20]
        for kw in ("chat", "message", "dialog", "conversation", "socket",
                   "baseUrl", "apiUrl", "/api"):
            for m in re.finditer(re.escape(kw), code, re.IGNORECASE):
                s = max(0, m.start() - 70)
                snippet = code[s:m.end() + 70].replace("\n", " ")
                if "://" in snippet or "/" in snippet:
                    findings["snippets"].append(snippet)
                if len(findings["snippets"]) >= 400:
                    break
    findings["snippets"] = sorted(set(findings["snippets"]))[:400]
    return findings


def _messenger_windows(code: str) -> dict:
    """For every /messenger/... path in the bundle: nearby HTTP verbs,
    JSON field names and one code window — the API contract."""
    out: dict = {}
    for m in re.finditer(r"/messenger/[A-Za-z0-9/_{}]+", code):
        path = m.group(0)
        win = code[max(0, m.start() - 600):m.end() + 600]
        e = out.setdefault(path, {"verbs": set(), "keys": set(),
                                  "count": 0, "window": win[:500]})
        e["verbs"] |= set(re.findall(r"[\"'](GET|POST|PUT|DELETE|PATCH)[\"']", win))
        e["keys"] |= set(re.findall(r"[\"']([a-zA-Z_]{2,30})[\"']\s*:", win))
        e["count"] += 1
    return {k: {"verbs": sorted(v["verbs"]), "keys": sorted(v["keys"]),
                "count": v["count"], "window": v["window"]}
            for k, v in sorted(out.items())}


def _write(report: dict, findings: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "network.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")
    (OUT / "js_findings.json").write_text(
        json.dumps(findings, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")
    lines = [f"# Site probe: {report.get('site')}",
             f"final_url: {report.get('final_url')}  title: {report.get('title')}",
             f"storage_keys: {report.get('storage_keys')}",
             f"cookies: {report.get('cookie_names')}", "", "## Requests"]
    for r in report["requests"]:
        lines.append(f"- {r.get('method')} {r.get('url')} "
                     f"-> {r.get('status', '?')} ({r.get('resource')})")
    lines += ["", "## WebSockets"]
    for ws in report["websockets"]:
        lines.append(f"- {ws.get('url')} frames={len(ws.get('frames', []))}")
    lines += ["", "## JS urls"]
    lines += [f"- {u}" for u in findings.get("urls", [])]
    lines += ["", "## JS paths"]
    lines += [f"- {p}" for p in findings.get("paths", [])]
    lines += ["", "## Errors"] + [f"- {e}" for e in report["errors"]]
    (OUT / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:60]))


if __name__ == "__main__":
    raise SystemExit(main())
