"""Work 'by code', not by sight: in-page network instrumentation.

A small script injected into the site page wraps fetch / XHR /
WebSocket and records every request the app makes (URL, method,
headers, bodies) into window.__mlNet. The Python side drains that
queue, learns the site's API endpoints from real traffic (chat list,
message history, send-message) and then replays them directly from
inside the logged-in page — reading and sending with zero screen
scanning. The UI path remains only as bootstrap/fallback.
"""
from __future__ import annotations

import json

from .apicapture import CHAT_ID_KEYS, TEXT_KEYS, _chat_id_from_url

# Idempotent: safe to install via add_init_script (runs before the
# app's own JS on every navigation) and again via evaluate().
INIT_SCRIPT = r"""
() => {
  if (window.__mlNetInstalled) return;
  window.__mlNetInstalled = true;
  window.__mlNet = window.__mlNet || [];
  var CAP = 400, MAXBODY = 300000;
  function push(e) { try { if (window.__mlNet.length < CAP) window.__mlNet.push(e); } catch (_) {} }
  function bodyText(t) { try { return typeof t === 'string' ? t.slice(0, MAXBODY) : ''; } catch (_) { return ''; } }

  var ofetch = window.fetch;
  if (ofetch) {
    window.fetch = function (input, init) {
      var url = (input && input.url) || String(input);
      var method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
      var headers = {};
      try {
        var h = (init && init.headers) || (input && input.headers);
        if (h) {
          if (h.forEach) { h.forEach(function (v, k) { headers[k] = v; }); }
          else { for (var k in h) { headers[k] = h[k]; } }
        }
      } catch (_) {}
      var reqBody = (init && init.body) ? bodyText(String(init.body)) : '';
      var p = ofetch.apply(this, arguments);
      try {
        p.then(function (r) {
          try {
            r.clone().text().then(function (t) {
              push({kind: 'fetch', method: method, url: url, status: r.status,
                    ctype: (r.headers.get('content-type') || ''), body: bodyText(t),
                    reqBody: reqBody, headers: headers});
            }, function () {});
          } catch (_) {}
        }, function () {});
      } catch (_) {}
      return p;
    };
  }

  var OXHR = window.XMLHttpRequest;
  if (OXHR) {
    var xopen = OXHR.prototype.open, xsend = OXHR.prototype.send,
        xset = OXHR.prototype.setRequestHeader;
    OXHR.prototype.open = function (m, u) {
      this.__ml = {method: String(m).toUpperCase(), url: String(u), headers: {}};
      return xopen.apply(this, arguments);
    };
    OXHR.prototype.setRequestHeader = function (k, v) {
      try { if (this.__ml) this.__ml.headers[k] = v; } catch (_) {}
      return xset.apply(this, arguments);
    };
    OXHR.prototype.send = function (b) {
      var info = this.__ml || {method: 'GET', url: '', headers: {}};
      info.reqBody = b ? bodyText(String(b)) : '';
      try {
        this.addEventListener('load', function () {
          try {
            push({kind: 'xhr', method: info.method, url: info.url, status: this.status,
                  ctype: (this.getResponseHeader('content-type') || ''),
                  body: bodyText(this.responseText || ''), reqBody: info.reqBody,
                  headers: info.headers});
          } catch (_) {}
        });
      } catch (_) {}
      return xsend.apply(this, arguments);
    };
  }

  var OWS = window.WebSocket;
  if (OWS) {
    var Wrapped = function (url, protocols) {
      var ws = protocols ? new OWS(url, protocols) : new OWS(url);
      try {
        ws.addEventListener('message', function (ev) {
          try {
            if (typeof ev.data === 'string') {
              push({kind: 'ws', url: String(url), body: bodyText(ev.data)});
            } else {
              push({kind: 'ws', url: String(url), body: '', binary: true});
            }
          } catch (_) {}
        });
      } catch (_) {}
      return ws;
    };
    Wrapped.prototype = OWS.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(function (k) {
      try { Wrapped[k] = OWS[k]; } catch (_) {}
    });
    window.WebSocket = Wrapped;
  }
}
"""


def decode_ws_payload(text: str):
    """Parse a WebSocket text frame, tolerating socket.io prefixes
    ('42[\"event\", {...}]', '0{...}') and plain JSON."""
    if not text:
        return None
    s = text.strip()
    starts = sorted({i for i in (s.find("{"), s.find("[")) if i >= 0})
    for i in starts[:3]:
        try:
            return json.loads(s[i:])
        except Exception:
            continue
    return None


def replay_headers(headers: dict) -> dict:
    """Headers worth replaying from inside the page (auth/app headers).
    Cookies are re-sent by the browser itself via credentials:include;
    hop-by-hop headers must never be forged."""
    out = {}
    for k, v in (headers or {}).items():
        lk = str(k).lower()
        if lk in ("authorization", "content-type") or lk.startswith("x-"):
            out[str(k)] = v
    return out


def templatize_url(url: str, chat_id: str) -> tuple[str, bool]:
    if not chat_id or chat_id not in (url or ""):
        return url or "", False
    return url.replace(chat_id, "{id}"), True


def learn_from_entry(learned: dict, *, method: str, url: str, headers: dict,
                     req_body_text: str, found: dict | None) -> bool:
    """Update learned endpoint templates from one captured exchange.

    An endpoint is only trusted once its response actually parsed
    into chats/messages (for reads) or it carries a message text
    (for the send template). Returns True when something changed.
    """
    changed = False
    method = (method or "GET").upper()
    chats = (found or {}).get("chats") or []
    messages = (found or {}).get("messages") or []
    if method == "GET" and chats and not _chat_id_from_url(url):
        prev = learned.get("list")
        if not prev or len(chats) >= prev.get("_count", 0):
            learned["list"] = {"method": "GET", "url": url,
                               "headers": replay_headers(headers),
                               "_count": len(chats)}
            changed = True
    if method == "GET" and messages:
        cid = (found or {}).get("url_chat_id")
        if not cid:
            cid = next((c for c, _m in messages if c), None)
        if cid:
            tpl, ok = templatize_url(url, str(cid))
            if ok:
                h = replay_headers(headers)
                old = learned.get("messages") or {}
                learned["messages"] = {"method": "GET", "url": tpl,
                                        "headers": h or old.get("headers", {})}
                changed = True
    if method in ("POST", "PUT", "PATCH") and req_body_text:
        try:
            body = json.loads(req_body_text)
        except Exception:
            body = None
        if isinstance(body, dict):
            text_key = next((k for k in TEXT_KEYS
                             if isinstance(body.get(k), str)), None)
            chat_key = next((k for k in CHAT_ID_KEYS if k in body), None)
            url_cid = _chat_id_from_url(url)
            low = url.lower()
            if text_key and (chat_key or url_cid or "chat" in low
                             or "message" in low or "dialog" in low):
                tpl_url, _ = templatize_url(url, str(url_cid)) if url_cid \
                    else (url, False)
                h = replay_headers(headers)
                old = learned.get("send") or {}
                learned["send"] = {"method": method, "url": tpl_url,
                                   "headers": h or old.get("headers", {}),
                                   "body": body, "text_key": text_key,
                                   "chat_key": chat_key}
                changed = True
    return changed


def build_send_request(tpl: dict, chat_id: str, text: str):
    """Instantiate a learned send template for (chat_id, text)."""
    body = dict(tpl.get("body") or {})
    body[tpl.get("text_key") or "text"] = text
    chat_key = tpl.get("chat_key")
    if chat_key and chat_key in body:
        orig = body[chat_key]
        if isinstance(orig, int) and str(chat_id).isdigit():
            body[chat_key] = int(chat_id)
        else:
            body[chat_key] = chat_id
    headers = dict(tpl.get("headers") or {})
    headers.setdefault("Content-Type", "application/json")
    url = (tpl.get("url") or "").replace("{id}", str(chat_id))
    return tpl.get("method", "POST"), url, headers, json.dumps(body, ensure_ascii=False)
