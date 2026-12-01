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


def build_system_prompt(goal: GoalConfig) -> str:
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


def generate_reply(client: LocalAIClient, goal: GoalConfig,
                   history: list[dict], incoming: str) -> str:
    """Generate a reply; raises LocalAIError if the local AI is unavailable."""
    system = build_system_prompt(goal)
    user = build_user_prompt(history, incoming)
    raw = client.chat(system, user)
    return clean_reply(raw, goal.max_reply_chars)


FALLBACK_TEMPLATES = [
    "Привет! Спасибо за сообщение 🙂 Расскажи, как у тебя дела?",
    "Привет! Интересно звучит. А что ты ищешь здесь?",
    "Привет! Рад знакомству. Чем занимаешься?",
]


def fallback_reply(incoming: str) -> str:
    """Used only when the local AI is offline — keeps the bot from going silent."""
    return FALLBACK_TEMPLATES[abs(hash(incoming)) % len(FALLBACK_TEMPLATES)]
