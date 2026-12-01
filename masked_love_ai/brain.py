"""Prompt building + reply generation. The 'goal' lives here."""
from __future__ import annotations

import logging
import re

from .config import GoalConfig
from .local_ai import LocalAIClient, LocalAIError

log = logging.getLogger(__name__)

STOP_WORDS = ("стоп", "не пиши", "отвали", "stop", "don't write", "leave me alone")

# Incoming text -> chat is dead: the person refused / asked to stop.
REFUSAL_PHRASES = (
    "не хочу общаться", "не пиши мне", "не пиши больше", "не надо мне писать",
    "прекрати писать", "прекрати мне писать", "отстань", "не интересно",
    "неинтересно", "давай не будем общаться", "я тебя заблокирую",
    "заблокирую тебя", "стоп", "отвали", "not interested", "stop messaging",
    "don't text me", "do not contact", "leave me alone",
)

# Page/notice text -> we were blocked or messages no longer go through.
BLOCKED_PHRASES = (
    "вы заблокированы", "вас заблокировали", "пользователь заблокировал",
    "заблокировал вас", "заблокировала вас", "невозможно отправить сообщение",
    "нельзя отправить сообщение", "сообщение не доставлено",
    "сообщения не доставляются", "blocked you", "you are blocked",
    "user blocked", "message could not be sent", "messages are blocked",
)


def detect_dead_chat(text: str) -> str | None:
    """Return 'blocked' / 'refused' if the chat is over, else None."""
    low = (text or "").lower()
    if any(p in low for p in BLOCKED_PHRASES):
        return "blocked"
    if any(p in low for p in REFUSAL_PHRASES):
        return "refused"
    return None


PHOTO_REQUEST_PHRASES = (
    "скинь фото", "пришли фото", "покажи фото", "кинь фото", "брось фото",
    "скинь фотку", "пришли фотку", "скинь себя", "твоё фото", "твое фото",
    "фото есть", "есть фото", "send photo", "send a photo", "your photo",
    "pic?", "pics",
)

# What the site shows instead of a real photo/voice message.
MEDIA_MARKERS = (
    "[фото]", "[photo]", "[изображение]", "[image]", "[аудио]", "[audio]",
    "[голосовое", "голосовое сообщение", "voice message", "[voice",
    "📷", "🎙", "🎤", "изображение недоступно", "вложение недоступно",
)

PHOTO_REPLY = ("Ой, я бы скинула, но у меня тут фото не отправляются 😅 "
               "У тебя есть премиум? С премиумом вроде можно фотками обмениваться")
MEDIA_REPLY = ("Ой, у меня что-то не грузит совсем 😅 Интернет плохой. "
               "Напиши текстом, ладно?")


def detect_photo_request(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in PHOTO_REQUEST_PHRASES)


def detect_media_message(text: str) -> bool:
    low = (text or "").lower().strip()
    return any(m in low for m in MEDIA_MARKERS)


def detect_suspicious(text: str) -> tuple[str, str] | None:
    """(severity, reason) for chats the supervisor should review."""
    low = (text or "").lower()
    if re.search(r"мне\s*(1[0-7]|[1-9])\b", low) or "несовершеннолет" in low:
        return ("high", "собеседник может быть несовершеннолетним")
    for phrase in ("переведи деньги", "скинь деньги", "нужны деньги",
                   "предоплат", "крипт", "bitcoin", "инвестируй",
                   "гарантированный доход", "заработок без вложений"):
        if phrase in low:
            return ("high", f"похоже на финансовую схему: «{phrase}»")
    for phrase in ("убью", "узнаю твой адрес", "я тебя найду"):
        if phrase in low:
            return ("high", f"угрозы: «{phrase}»")
    for phrase in ("http://", "https://", "t.me/", "скинь телефон",
                   "номер телефона", "твой адрес", "приезжай ко мне",
                   "давай встретимся сегодня", "встретимся сегодня"):
        if phrase in low:
            return ("medium", f"подозрительный запрос: «{phrase}»")
    return None


def goal_stage_instruction(exchanges: int) -> str:
    """Smooth, gradual goal pursuit — never push the goal immediately."""
    if exchanges <= 1:
        return ("Этап разговора 1 (знакомство): просто общайся и узнавай человека. "
                "К цели пока НЕ двигайся вообще.")
    if exchanges <= 4:
        return ("Этап разговора 2: лёгкое сближение. Допустимы мягкие намёки по теме цели, "
                "без давления и без прямых предложений.")
    return ("Этап разговора 3: можно мягко двигаться к цели, но одним маленьким шагом "
            "за ответ, без настойчивости.")


GOAL_MARKER_RE = re.compile(r"\[\[GOAL_ACHIEVED:\s*(.*?)\]\]", re.IGNORECASE | re.DOTALL)


def extract_goal_marker(text: str) -> tuple[str, str | None]:
    """Split a raw reply into (clean reply, goal-achievement note or None)."""
    match = GOAL_MARKER_RE.search(text or "")
    if not match:
        return text, None
    note = match.group(1).strip()
    clean = GOAL_MARKER_RE.sub("", text).strip()
    return clean, (note or "цель достигнута")


def build_system_prompt(goal: GoalConfig, mode: str = "goal", exchanges: int = 0) -> str:
    lang_line = (
        "Отвечай на том же языке, на котором пишет собеседник."
        if goal.language == "auto"
        else f"Отвечай только на языке: {goal.language}."
    )
    parts = [
        "Ты — ассистент, который пишет короткие ответы в анонимном чате знакомств от имени владельца аккаунта.",
    ]
    # The user prompt (role/instructions) goes first — it defines who
    # the model plays and how it behaves; `goal` below is the task.
    if goal.prompt.strip():
        parts.append(f"Промт: {goal.prompt.strip()}")
    parts += [
        f"Цель: {goal.goal.strip()}",
        f"Персона: {goal.persona.strip()}",
        f"Тон: {goal.tone.strip()}",
        lang_line,
    ]
    if mode == "stall":
        parts.append(
            "РЕЖИМ ЗАТЯГИВАНИЯ РАЗГОВОРА: цель сейчас на паузе. НЕ двигайся к цели, "
            "ничего не предлагай и не закрывай договорённости. Просто поддерживай "
            "лёгкий приятный разговор: отвечай, спрашивай мелочи, тяни время."
        )
    else:
        parts.append(goal_stage_instruction(exchanges))
        parts.append(
            "Если (и только если) цель в этом ответе полностью достигнута, добавь в самый "
            "конец служебную метку [[GOAL_ACHIEVED: коротко, что именно произошло]]. "
            "Метка служебная, собеседнику она не показывается."
        )
    if goal.interests.strip():
        parts.append(f"Интересы для разговора: {goal.interests.strip()}")
    parts += [
        f"Границы и правила: {goal.boundaries.strip()}",
        "Правила ответа:",
        "- Только текст сообщения, без кавычек, без префиксов, без пояснений.",
        "- 1–3 коротких предложения, не длиннее "
        f"{goal.max_reply_chars} символов.",
        "- Задай максимум один вопрос за раз.",
        "- Не повторяй дословно предыдущие свои сообщения.",
        "- Если собеседник прямо спрашивает, бот ли ты / ИИ ли ты — ответь честно, что да.",
        "- Если собеседник младше 18 или пишет об этом — не продолжай разговор.",
        "- Не обещай встречу, деньги, подарки и не проси личные данные.",
    ]
    if goal.disclose_ai:
        parts.append("- В начале первого ответа честно укажи, что ты ИИ-ассистент.")
    return "\n".join(parts)


def build_user_prompt(history: list[dict], incoming: str) -> str:
    lines: list[str] = []
    if history:
        lines.append("История диалога (последние сообщения):")
        for item in history[-8:]:
            who = "Собеседник" if item.get("sender") == "them" else "Я"
            text = str(item.get("text", "")).strip()
            if text:
                lines.append(f"{who}: {text}")
        lines.append("")
    lines.append(f"Новое сообщение собеседника: {incoming.strip()}")
    lines.append("Напиши ответ.")
    return "\n".join(lines)


def clean_reply(text: str, max_chars: int) -> str:
    text = text.strip().strip('"').strip()
    # Drop a leading "Ответ:" style prefix if the model added one.
    text = re.sub(r"^(ответ|reply)\s*:\s*", "", text, flags=re.IGNORECASE).strip()
    text = text.strip('"').strip()
    if len(text) > max_chars:
        cut = text[:max_chars].rsplit(" ", 1)[0].strip()
        text = cut if cut else text[:max_chars]
    return text


def is_stop_message(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in STOP_WORDS)


def generate_reply_full(client: LocalAIClient, goal: GoalConfig,
                        history: list[dict], incoming: str,
                        mode: str = "goal", search_context: str = "") -> tuple[str, str | None]:
    """Generate a reply. Returns (reply, goal-achievement note or None)."""
    exchanges = sum(1 for h in history if h.get("sender") == "them")
    system = build_system_prompt(goal, mode=mode, exchanges=exchanges)
    user = build_user_prompt(history, incoming)
    if search_context.strip():
        user += ("\n\nСвежие результаты поиска в интернете (используй, если релевантно, "
                 f"но отвечай своими словами):\n{search_context.strip()}")
    raw = client.chat(system, user)
    clean_raw, note = extract_goal_marker(raw)
    return clean_reply(clean_raw, goal.max_reply_chars), note


def generate_reply(client: LocalAIClient, goal: GoalConfig,
                   history: list[dict], incoming: str) -> str:
    """Generate a reply; raises LocalAIError if the local AI is unavailable."""
    reply, _note = generate_reply_full(client, goal, history, incoming)
    return reply


FALLBACK_TEMPLATES = [
    "Привет! Спасибо за сообщение 🙂 Расскажи, как у тебя дела?",
    "Привет! Интересно звучит. А что ты ищешь здесь?",
    "Привет! Рад знакомству. Чем занимаешься?",
]


def fallback_reply(incoming: str) -> str:
    """Used only when the local AI is offline — keeps the bot from going silent."""
    return FALLBACK_TEMPLATES[abs(hash(incoming)) % len(FALLBACK_TEMPLATES)]
