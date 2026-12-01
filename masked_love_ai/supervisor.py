"""The main AI (supervisor) above the per-chat bot AI.

Jobs:
- Validate goal achievements reported by the chat AI. Only a validated
  achievement becomes a user notification with action buttons.
- Review suspicious chats (scams, minors, threats, data fishing) and
  decide: block or keep talking.

Both fall back to deterministic rules when the local AI is offline.
"""
from __future__ import annotations

import logging

from .local_ai import LocalAIClient, LocalAIError

log = logging.getLogger(__name__)

AGREEMENT_WORDS = ("давай", "согласен", "согласна", "договорились", "ок", "хорошо",
                   "да, ", "да!", "конечно", "вай", "го ", "погнали")


class Supervisor:
    def __init__(self, client: LocalAIClient, goal_text: str = ""):
        self.client = client
        self.goal_text = goal_text

    # -- goal validation ------------------------------------------------------
    def validate_goal(self, chat_id: str, history: list[dict], note: str) -> tuple[bool, str]:
        convo = "\n".join(
            f"{'Собеседник' if h.get('sender') == 'them' else 'ИИ'}: {h.get('text', '')}"
            for h in history[-8:])
        system = (
            "Ты — главный ИИ-супервизор бота. Чат-ИИ доложил о достижении цели. "
            "Проверь по переписке, правда ли цель достигнута. "
            "Ответь строго: первая строка — только ДА или НЕТ, вторая строка — короткая причина."
        )
        user = (f"Цель бота: {self.goal_text}\nДоклад чат-ИИ: {note}\n\n"
                f"Переписка:\n{convo}\n\nЦель действительно достигнута?")
        try:
            answer = self.client.chat(system, user).strip()
        except LocalAIError:
            return self._fallback_goal(history, note)
        lines = [ln.strip() for ln in answer.splitlines() if ln.strip()]
        verdict = lines[0].upper() if lines else ""
        reason = lines[1] if len(lines) > 1 else (note or "без пояснений")
        if verdict.startswith("НЕТ"):
            return False, reason
        if verdict.startswith("ДА"):
            return True, reason
        return self._fallback_goal(history, note)

    @staticmethod
    def _fallback_goal(history: list[dict], note: str) -> tuple[bool, str]:
        """Offline heuristic: the interlocutor's last words must agree to something."""
        their = [str(h.get("text", "")).lower() for h in history if h.get("sender") == "them"]
        if not note.strip():
            return False, "пустой доклад чат-ИИ"
        if their and any(w in their[-1] for w in AGREEMENT_WORDS):
            return True, "подтверждено эвристикой (ИИ офлайн): согласие в последнем сообщении"
        return False, "эвристика (ИИ офлайн): явного согласия собеседника не видно"

    # -- suspicious chats -------------------------------------------------------
    def review_suspicion(self, chat_id: str, text: str, severity: str, reason: str) -> tuple[bool, str]:
        system = (
            "Ты — главный ИИ-супервизор бота знакомств. Оцени подозрительное сообщение: "
            "это мошенник / несовершеннолетний / угроза / выманивание данных, или нормальный человек? "
            "Ответь строго: первая строка — только БЛОК или МОЖНО, вторая — короткая причина."
        )
        user = f"Подозрение ({severity}): {reason}\nСообщение: {text}\n\nБлокировать чат?"
        try:
            answer = self.client.chat(system, user).strip()
        except LocalAIError:
            return self._fallback_suspicion(severity, reason)
        lines = [ln.strip() for ln in answer.splitlines() if ln.strip()]
        verdict = lines[0].upper() if lines else ""
        why = lines[1] if len(lines) > 1 else reason
        if verdict.startswith("БЛОК"):
            return True, why
        if verdict.startswith("МОЖНО"):
            return False, why
        return self._fallback_suspicion(severity, reason)

    @staticmethod
    def _fallback_suspicion(severity: str, reason: str) -> tuple[bool, str]:
        if severity == "high":
            return True, f"авто-блок по правилу (ИИ офлайн): {reason}"
        return False, f"разрешено эвристикой (ИИ офлайн), наблюдаем: {reason}"
