"""Telethon handlers for the Extagram command plugin."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import time
from typing import Any

from .commands import CommandError, is_exact_command, parse_spam

try:
    from telethon import events
except ImportError:  # keep parser imports usable without the optional client
    events = None  # type: ignore[assignment]


@dataclass(frozen=True)
class PluginConfig:
    """Runtime limits for the client-side command handlers."""

    max_spam_count: int = 5
    spam_delay_seconds: float = 0.75

    def __post_init__(self) -> None:
        if not 1 <= self.max_spam_count <= 20:
            raise ValueError("max_spam_count must be between 1 and 20")
        if not 0.0 <= self.spam_delay_seconds <= 30.0:
            raise ValueError("spam_delay_seconds must be between 0 and 30")

    @classmethod
    def from_env(cls) -> "PluginConfig":
        """Read optional limits without reading API credentials."""

        max_count = int(os.getenv("EXTAGRAM_MAX_SPAM", "5"), 10)
        delay = float(os.getenv("EXTAGRAM_SPAM_DELAY", "0.75"))
        return cls(max_spam_count=max_count, spam_delay_seconds=delay)


class ExtagramPlugin:
    """Install bounded, outgoing-only handlers on a Telethon client.

    Inputs: a Telethon client and optional ``PluginConfig``.
    Outputs: `.id`, `.ping`, `.help`, and current-chat `.spam` handlers.
    Side effects: `.spam` sends at most ``max_spam_count`` messages to the
    chat where the command was issued, with a configured delay between sends.
    Concurrency: one spam operation per chat; another operation in that chat
    receives a busy response instead of interleaving messages.
    """

    def __init__(self, client: Any, config: PluginConfig | None = None) -> None:
        self.client = client
        self.config = config or PluginConfig.from_env()
        self._chat_locks: dict[int, asyncio.Lock] = {}

    def install(self) -> "ExtagramPlugin":
        """Register outgoing-only Telethon event handlers."""

        if events is None:
            raise RuntimeError("Telethon is required: pip install -r extagram/requirements.txt")

        self.client.add_event_handler(
            self.on_id,
            events.NewMessage(outgoing=True, pattern=r"(?i)^\.id$"),
        )
        self.client.add_event_handler(
            self.on_ping,
            events.NewMessage(outgoing=True, pattern=r"(?i)^\.ping$"),
        )
        self.client.add_event_handler(
            self.on_help,
            events.NewMessage(outgoing=True, pattern=r"(?i)^\.help$"),
        )
        self.client.add_event_handler(
            self.on_spam,
            events.NewMessage(outgoing=True, pattern=r"(?is)^\.spam(?:\s|$)"),
        )
        return self

    async def _replace_command(self, event: Any, text: str) -> None:
        """Edit the outgoing command, falling back to a response."""

        try:
            await event.edit(text)
        except Exception:
            await event.respond(text)

    async def on_id(self, event: Any) -> None:
        reply = await event.get_reply_message() if getattr(event, "is_reply", False) else None
        lines = [
            f"chat_id: {getattr(event, 'chat_id', None)}",
            f"sender_id: {getattr(event, 'sender_id', None)}",
        ]
        if reply is not None:
            lines.extend([
                f"reply_id: {getattr(reply, 'id', None)}",
                f"reply_sender_id: {getattr(reply, 'sender_id', None)}",
            ])
        await self._replace_command(event, "\n".join(lines))

    async def on_ping(self, event: Any) -> None:
        started = time.perf_counter()
        await self._replace_command(event, "pong")
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        await self._replace_command(event, f"pong {elapsed_ms:.1f} ms")

    async def on_help(self, event: Any) -> None:
        await self._replace_command(
            event,
            "Extagram commands:\n"
            ".id — show chat and sender IDs\n"
            ".ping — measure local handler latency\n"
            ".spam <text> .<count> — repeat in this chat, bounded by config",
        )

    async def on_spam(self, event: Any) -> None:
        raw = getattr(event, "raw_text", "")
        try:
            request = parse_spam(raw, max_count=self.config.max_spam_count)
        except CommandError as exc:
            await self._replace_command(event, f"spam: {exc}")
            return
        if request is None:
            return

        chat_id = getattr(event, "chat_id", None)
        lock_key = int(chat_id) if isinstance(chat_id, int) else 0
        lock = self._chat_locks.setdefault(lock_key, asyncio.Lock())
        if lock.locked():
            await self._replace_command(event, "spam: another operation is running in this chat")
            return

        async with lock:
            await self._replace_command(event, f"sending {request.count} message(s)…")
            for index in range(request.count):
                await event.respond(request.text)
                if index + 1 < request.count:
                    await asyncio.sleep(self.config.spam_delay_seconds)
            await self._replace_command(event, f"sent {request.count} message(s)")


def register(client: Any, config: PluginConfig | None = None) -> ExtagramPlugin:
    """Create and install the plugin on a Telethon client."""

    return ExtagramPlugin(client, config).install()
