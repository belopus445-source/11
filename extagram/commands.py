"""Pure command parsing for the Extagram plugin.

The parser has no Telegram dependency, so malformed input can be tested
without a client session or network access.
"""

from __future__ import annotations

from dataclasses import dataclass
import re


class CommandError(ValueError):
    """A command was recognized but its arguments were invalid."""


@dataclass(frozen=True)
class SpamRequest:
    """A bounded request to repeat one message in the current chat."""

    text: str
    count: int


_SPAM_RE = re.compile(
    r"^\.spam[ \t]+(?P<text>.+?)[ \t]+\.(?P<count>[0-9]+)[ \t]*$",
    re.IGNORECASE | re.DOTALL,
)


def parse_spam(raw: str, *, max_count: int = 5) -> SpamRequest | None:
    """Parse ``.spam message .N`` into a bounded request.

    Returns ``None`` for another command. Raises ``CommandError`` for a
    recognized command with an invalid count. ``raw`` is untrusted input and
    is never used as a format string or shell command.
    """

    if not isinstance(raw, str):
        raise TypeError("raw must be str")
    if not isinstance(max_count, int) or isinstance(max_count, bool):
        raise TypeError("max_count must be int")
    if max_count < 1:
        raise ValueError("max_count must be positive")

    match = _SPAM_RE.fullmatch(raw.strip())
    if match is None:
        return None

    text = match.group("text").strip()
    if not text:
        raise CommandError("message is empty")

    count = int(match.group("count"), 10)
    if count < 1:
        raise CommandError("count must be at least 1")
    if count > max_count:
        raise CommandError(f"count exceeds the limit of {max_count}")
    return SpamRequest(text=text, count=count)


def is_exact_command(raw: str, command: str) -> bool:
    """Return whether ``raw`` is exactly a dot-command, ignoring case."""

    return isinstance(raw, str) and raw.strip().casefold() == command.casefold()
