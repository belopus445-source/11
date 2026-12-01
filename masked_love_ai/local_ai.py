"""Client for a local LLM running on the user's PC.

Supported backends (all local, no cloud):
  - ollama        -> POST {base}/api/chat          (default http://127.0.0.1:11434)
  - lmstudio      -> POST {base}/v1/chat/completions (http://127.0.0.1:1234)
  - llama_cpp     -> POST {base}/v1/chat/completions (http://127.0.0.1:8080)
  - bionic        -> POST {base}/v1/chat/completions (LM Studio Bionic,
                     Settings -> Local Model API; default http://127.0.0.1:1235)
  - openai_compat -> same as bionic, generic name

Stdlib only (urllib) — no extra dependencies for the AI layer.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

PRESETS: dict[str, str] = {
    "ollama": "http://127.0.0.1:11434",
    "lmstudio": "http://127.0.0.1:1234",
    "llama_cpp": "http://127.0.0.1:8080",
    # Bionic (LM Studio Bionic) Local Model API. Usually port 1235,
    # older setups may show 1234 — copy the Base URL from Bionic's
    # Settings -> Local Model API screen instead of guessing.
    "bionic": "http://127.0.0.1:1235",
    "openai_compat": "http://127.0.0.1:8000",
}


class LocalAIError(RuntimeError):
    pass


# Models that cannot chat (embeddings etc.) and preferred chat families.
_NON_CHAT_HINTS = ("embed", "bge-", "rerank", "whisper", "clip")
_CHAT_FAMILIES = ("qwen", "llama", "gemma", "mistral", "deepseek", "phi",
                  "internlm", "hermes", "command", "solar", "yi-")


def pick_best_model(models: list[str]) -> str | None:
    """Pick a chat model automatically: skip embeddings, prefer chat families."""
    cleaned = [m for m in models if m and m.strip()]
    if not cleaned:
        return None
    chat = [m for m in cleaned
            if not any(h in m.lower() for h in _NON_CHAT_HINTS)]
    if not chat:
        return None
    for family in _CHAT_FAMILIES:
        for model in chat:
            if family in model.lower():
                return model
    return chat[0]


class LocalAIClient:
    def __init__(self, preset: str, base_url: str, model: str,
                 temperature: float = 0.7, max_tokens: int = 220,
                 timeout_sec: float = 60.0):
        self.preset = preset
        self.base_url = (base_url or PRESETS.get(preset, "")).rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout_sec = timeout_sec

    # -- low level ---------------------------------------------------------
    def _post_json(self, url: str, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:500] if e.fp else ""
            raise LocalAIError(f"HTTP {e.code} from {url}: {detail}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LocalAIError(f"Cannot reach local AI at {url}: {e}") from e
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise LocalAIError(f"Local AI returned non-JSON from {url}: {raw[:200]!r}") from e
        if not isinstance(data, dict):
            raise LocalAIError(f"Local AI returned unexpected JSON from {url}")
        return data

    def _get_json(self, url: str) -> dict:
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=min(self.timeout_sec, 10.0)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LocalAIError(f"Cannot reach local AI at {url}: {e}") from e
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise LocalAIError(f"Local AI returned non-JSON from {url}") from e
        return data if isinstance(data, dict) else {}

    def _openai_base(self) -> str:
        return self.base_url if self.base_url.endswith("/v1") else f"{self.base_url}/v1"

    # -- public API --------------------------------------------------------
    def health_check(self) -> tuple[bool, str]:
        """Return (ok, human-readable detail)."""
        try:
            if self.preset == "ollama":
                data = self._get_json(f"{self.base_url}/api/tags")
                models = [m.get("name", "") for m in data.get("models", [])]
                return True, f"Ollama OK, models: {', '.join(models) or 'none'}"
            data = self._get_json(f"{self._openai_base()}/models")
            models = [m.get("id", "") for m in data.get("data", [])]
            return True, f"Server OK, models: {', '.join(models) or 'none'}"
        except LocalAIError as e:
            return False, str(e)

    def auto_model(self) -> str | None:
        """Fetch available models and pick one automatically (None if none)."""
        return pick_best_model(self.list_models())

    def list_models(self) -> list[str]:
        try:
            if self.preset == "ollama":
                data = self._get_json(f"{self.base_url}/api/tags")
                return [m.get("name", "") for m in data.get("models", []) if m.get("name")]
            data = self._get_json(f"{self._openai_base()}/models")
            return [m.get("id", "") for m in data.get("data", []) if m.get("id")]
        except LocalAIError:
            return []

    def chat(self, system: str, user: str) -> str:
        """One completion. Raises LocalAIError on failure."""
        if self.preset == "ollama":
            data = self._post_json(
                f"{self.base_url}/api/chat",
                {
                    "model": self.model,
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "options": {"temperature": self.temperature, "num_predict": self.max_tokens},
                },
            )
            msg = data.get("message") or {}
            text = msg.get("content", "") if isinstance(msg, dict) else ""
        else:
            data = self._post_json(
                f"{self._openai_base()}/chat/completions",
                {
                    "model": self.model,
                    "temperature": self.temperature,
                    "max_tokens": self.max_tokens,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                },
            )
            choices = data.get("choices") or []
            text = ""
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                text = msg.get("content", "") if isinstance(msg, dict) else ""
        text = (text or "").strip()
        if not text:
            raise LocalAIError("Local AI returned an empty reply")
        return text
