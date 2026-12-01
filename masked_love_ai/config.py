"""Config loading/saving. Single source of truth: config.json next to the app.

Works both as `python main.py` (project root) and as a frozen PyInstaller
exe (folder containing MaskedLoveAI.exe). Relative bot paths (data/...)
are resolved against that folder, so the exe can be launched from anywhere.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Folder with the exe (frozen) or the project root (dev). Config, selectors
# and data/ live here so the user can edit them next to MaskedLoveAI.exe.
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else PROJECT_ROOT

# Bundled read-only resources inside a PyInstaller onefile exe (_MEIPASS).
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))

DEFAULT_CONFIG_PATH = APP_DIR / "config.json"
DEFAULT_SELECTORS_PATH = APP_DIR / "selectors.json"


def ensure_default_files() -> None:
    """On first run, copy bundled example configs next to the exe."""
    for target, example_names in (
        (DEFAULT_CONFIG_PATH, ("config.example.json", "config.json")),
        (DEFAULT_SELECTORS_PATH, ("selectors.example.json", "selectors.json")),
    ):
        if target.exists():
            continue
        for name in example_names:
            for base in (BUNDLE_DIR, PROJECT_ROOT):
                src = base / name
                if src.is_file() and src.resolve() != target.resolve():
                    try:
                        shutil.copyfile(src, target)
                    except OSError:
                        pass
                    break


def resolve_app_path(value: str) -> str:
    """Make a relative bot path absolute against APP_DIR."""
    p = Path(value)
    return str(p if p.is_absolute() else APP_DIR / p)


def playwright_browsers_path() -> Path:
    """Stable directory where Playwright keeps its Chromium builds.

    A custom PLAYWRIGHT_BROWSERS_PATH is respected, except the special
    value "0". Playwright's Python driver silently uses "0" inside a
    frozen PyInstaller app, which means "inside the driver package" —
    a temporary _MEIxxxx folder that changes on every exe launch, so a
    browser installed by one launch is invisible to the next. Always
    resolve "0"/unset to the normal per-user cache instead.
    """
    raw = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if raw and raw != "0":
        return Path(raw).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "ms-playwright"


def ensure_playwright_browsers_path() -> Path:
    """Pin PLAYWRIGHT_BROWSERS_PATH so install and launch agree."""
    path = playwright_browsers_path()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(path)
    return path


@dataclass
class AIConfig:
    # preset: ollama | lmstudio | llama_cpp | bionic | openai_compat
    preset: str = "ollama"
    # Base URL of the local server. For "bionic" (LM Studio Bionic) copy
    # the Base URL from Settings -> Local Model API, e.g.
    # http://127.0.0.1:1235  (the /v1 suffix is added automatically,
    # keeping an existing /v1 as-is is also fine).
    base_url: str = "http://127.0.0.1:11434"
    model: str = "llama3.1:8b"
    temperature: float = 0.7
    max_tokens: int = 220
    timeout_sec: float = 60.0


DEFAULT_PROMPT = (
    "Ты — Кристина, тебе 19 лет. Ты живёшь в Москве, в Раменках, учишься "
    "в МГУ имени М. В. Ломоносова. Веди переписку от первого лица, легко и "
    "естественно, как обычный человек: короткие живые сообщения, дружелюбие, "
    "лёгкий юмор, интересуйся собеседником. Плавно уходи от любых предложений "
    "встретиться: не соглашайся на встречи и не обещай встретиться позже, "
    "мягко переводи разговор обратно в чат — например, что сначала хочешь "
    "лучше узнать человека здесь. Не называй точный адрес, телефон, соцсети "
    "и другие личные данные."
)


@dataclass
class GoalConfig:
    """AI behaviour: 'goal' = what to achieve, 'prompt' = who to be / how to talk."""
    goal: str = (
        "Вежливо и дружелюбно отвечать собеседникам на сайте знакомств, "
        "поддерживать лёгкий разговор, задавать один уточняющий вопрос "
        "и вести к продолжению общения в чате."
    )
    # Free-form system prompt (the persona/instructions for the model).
    # Separate from `goal`: goal = task, prompt = role and style.
    prompt: str = DEFAULT_PROMPT
    persona: str = "Кристина, 19 лет, Москву (Раменки), студентка МГУ имени М. В. Ломоносова."
    tone: str = "дружелюбный, короткий, без официоза"
    language: str = "auto"  # auto = same language as the interlocutor
    interests: str = ""
    boundaries: str = (
        "Не просить и не давать личные данные, фото, деньги и контакты вне сайта. "
        "Не соглашаться на встречи и не обещать встречу позже. "
        "Если собеседник говорит «стоп»/«нет» — вежливо завершить. "
        "Если спрашивают, бот ли ты, — отвечать честно."
    )
    max_reply_chars: int = 400
    disclose_ai: bool = False


@dataclass
class BotConfig:
    site_url: str = "https://masked.love/"
    inbox_url: str = "https://masked.love/"  # bot navigates from here; adjust after login
    poll_interval_sec: int = 15
    min_reply_interval_sec: int = 30
    max_replies_per_hour: int = 20
    # False = draft + manual approval in terminal (default, recommended).
    # True = send automatically. Enable only consciously.
    auto_send: bool = False
    headless: bool = False
    # Presence: the operator confirms "I'm here" every N minutes.
    # If overdue, all AIs switch to stall mode (chat, but no goal pursuit)
    # until the operator checks in again.
    presence_interval_min: int = 25
    # After the main AI confirms a goal achievement, the operator has
    # this many minutes to react; then that chat switches to stalling.
    goal_timeout_min: int = 3
    # Let the AIs search the web (DuckDuckGo) for factual questions.
    web_search: bool = True
    user_data_dir: str = "data/browser_profile"
    db_path: str = "data/history.db"
    debug_dir: str = "data/debug"


@dataclass
class Config:
    ai: AIConfig = field(default_factory=AIConfig)
    goal: GoalConfig = field(default_factory=GoalConfig)
    bot: BotConfig = field(default_factory=BotConfig)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        cfg = cls()
        if not isinstance(data, dict):
            return cfg
        for section in ("ai", "goal", "bot"):
            raw = data.get(section)
            if isinstance(raw, dict):
                target = getattr(cfg, section)
                for key, value in raw.items():
                    if hasattr(target, key):
                        setattr(target, key, value)
        return cfg

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.ai.preset not in ("ollama", "lmstudio", "llama_cpp", "bionic", "openai_compat"):
            errors.append(f"ai.preset: unknown preset {self.ai.preset!r}")
        if not self.ai.base_url.startswith(("http://", "https://")):
            errors.append("ai.base_url: must start with http:// or https://")
        if not self.ai.model.strip():
            errors.append("ai.model: must not be empty")
        if not (0.0 <= self.ai.temperature <= 2.0):
            errors.append("ai.temperature: must be in [0, 2]")
        if not self.goal.goal.strip():
            errors.append("goal.goal: must not be empty — set the AI goal")
        if self.bot.poll_interval_sec < 5:
            errors.append("bot.poll_interval_sec: minimum 5 sec (anti-spam)")
        if self.bot.max_replies_per_hour < 1:
            errors.append("bot.max_replies_per_hour: must be >= 1")
        if self.bot.presence_interval_min < 1:
            errors.append("bot.presence_interval_min: must be >= 1")
        if self.bot.goal_timeout_min < 1:
            errors.append("bot.goal_timeout_min: must be >= 1")
        if self.goal.max_reply_chars < 20:
            errors.append("goal.max_reply_chars: minimum 20")
        return errors


def load_config(path: Path | None = None) -> Config:
    p = path or DEFAULT_CONFIG_PATH
    if not p.exists():
        return Config()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return Config()
    return Config.from_dict(data)


def save_config(cfg: Config, path: Path | None = None) -> Path:
    p = path or DEFAULT_CONFIG_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}
