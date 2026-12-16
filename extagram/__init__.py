"""Small, bounded command plugin for a Telethon Telegram client."""

from .commands import CommandError, SpamRequest, parse_spam
from .plugin import ExtagramPlugin, PluginConfig, register

__all__ = [
    "CommandError",
    "ExtagramPlugin",
    "PluginConfig",
    "SpamRequest",
    "parse_spam",
    "register",
]
