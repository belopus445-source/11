"""Operator assistant: a separate chat where the AI reports on ALL chats.

The assistant sees a live summary of every served chat (status, who is
waiting for a reply, blocks/refusals, recent reports) and answers the
operator's questions about them. Bot events (sent replies, blocks,
refusals, deletions) are written to the reports feed by the engine and
shown in the same pane.
"""
from __future__ import annotations

import logging
import time

from .config import Config
from .local_ai import LocalAIClient, LocalAIError
from .store import Store
from .websearch import detect_search_intent, format_results, search

log = logging.getLogger(__name__)

ASSISTANT_SYSTEM = (
    "Ты — ИИ-ассистент оператора бота знакомств. Твоя работа — отчитываться "
    "по ВСЕМ чатам: кто написал, кому ответили, кто ждёт ответа, кто "
    "заблокировал или отказался. Отвечай коротко и по делу, на русском, "
    "опираясь только на сводку ниже. Если данных не хватает — так и скажи."
)


def summarize_chats(store: Store) -> str:
    """Deterministic text summary of every known chat (works without AI)."""
    rows = store.list_chat_rows()
    if not rows:
        return "Чатов пока нет. Запусти бота (Вкладка «Бот» → Старт) или нажми «Демо-данные»."
    active = [r for r in rows if r["status"] == "active" and r["enabled"]]
    waiting_me = [r for r in rows if r["status"] == "active" and r.get("awaiting")]
    need_reply = [r for r in rows if r["status"] == "active" and r.get("last_sender") == "them"]
    dead = [r for r in rows if r["status"] in ("blocked", "refused", "ignored")]
    lines = [
        f"Всего чатов: {len(rows)}. Обслуживается: {len(active)}. "
        f"Ждут моего ответа: {len(need_reply)}. Ждём ответа собеседника: {len(waiting_me)}. "
        f"Удалено/закрыто: {len(dead)}."
    ]
    for r in rows[:30]:
        state = r["status"] if r["status"] != "active" else (
            "ждём их ответ" if r.get("awaiting") else
            "нужен мой ответ" if r.get("last_sender") == "them" else "активен")
        if not r["enabled"] and r["status"] == "active":
            state = "отключён вручную"
        last = (r.get("last_text") or "").strip()
        lines.append(f"- {r['chat_id']} [{state}] {last}".rstrip())
    reps = store.reports(limit=5)
    if reps:
        lines.append("Последние события:")
        for rep in reps:
            stamp = time.strftime("%H:%M", time.localtime(rep["ts"]))
            lines.append(f"  {stamp} {rep['text']}")
    return "\n".join(lines)


class Assistant:
    """Chat with the operator assistant (falls back to the raw summary)."""

    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.client = LocalAIClient(cfg.ai.preset, cfg.ai.base_url, cfg.ai.model,
                                    cfg.ai.temperature, cfg.ai.max_tokens, cfg.ai.timeout_sec)
        self.history: list[dict] = []

    def ask(self, user_text: str) -> str:
        summary = summarize_chats(self.store)
        system = f"{ASSISTANT_SYSTEM}\n\nСводка по чатам сейчас:\n{summary}"
        if self.cfg.bot.web_search and detect_search_intent(user_text):
            results = search(user_text)
            if results:
                system += ("\n\nРезультаты поиска в интернете по запросу оператора "
                           f"(ответь на их основе и укажи источник):\n{format_results(results)}")
            else:
                system += "\n\nПоиск в интернете по запросу оператора ничего не дал (возможно, нет сети)."
        convo = self.history[-6:]
        prompt_lines = [f"{'Оператор' if h['sender'] == 'user' else 'Ассистент'}: {h['text']}"
                        for h in convo]
        prompt_lines.append(f"Оператор: {user_text}")
        prompt_lines.append("Ассистент:")
        try:
            answer = self.client.chat(system, "\n".join(prompt_lines))
        except LocalAIError:
            answer = ("Локальный ИИ сейчас недоступен, вот сводка по чатам:\n\n" + summary)
        self.history.append({"sender": "user", "text": user_text})
        self.history.append({"sender": "assistant", "text": answer})
        return answer


def export_reports(store: Store, path, limit: int = 500) -> int:
    """Write the report feed to a text file. Returns the number of lines."""
    from pathlib import Path
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    reps = store.reports(limit=limit)
    lines = []
    for rep in reps:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(rep["ts"]))
        lines.append(f"[{stamp}] ({rep['kind']}) {rep['text']}")
    p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)
