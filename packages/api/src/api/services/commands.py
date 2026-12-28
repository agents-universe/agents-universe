"""Lightweight slash-command parsing for the conversation WebSocket.

Only two commands are recognized here — ``/loop`` and ``/goal``. Everything
else (including ``/plan`` and the skill ``/slug`` form) returns ``None`` and
travels to the LLM untouched, so the existing skill matching keeps working.

Commands are split by intent:

- **control** (``stop``, bare status query) — handled without a token spend;
- **start** — create/replace the conversation's continuation row and spawn
  the in-process engine (services/continuation.py).

Parsing is deliberately strict about the command word and lenient about the
rest: an unrecognized shape falls through as a plain message rather than
being swallowed by the command layer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Defaults bound runaway spend: a forgotten stop must not loop forever.
DEFAULT_LOOP_MAX_ITERATIONS = 20
DEFAULT_GOAL_MAX_ITERATIONS = 50

_INTERVAL_RE = re.compile(r"^(\d+)([smh])?$")

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}


@dataclass(frozen=True)
class ParsedCommand:
    """A recognized /loop or /goal command."""

    kind: str  # 'loop' | 'goal'
    action: str  # 'start' | 'stop' | 'status'
    prompt: str = ""
    interval_seconds: int | None = None  # None = auto pacing
    max_iterations: int | None = None


def _parse_interval(token: str) -> int | None:
    """Parse ``30s`` / ``5m`` / ``1h`` / bare seconds. None if not an interval."""
    m = _INTERVAL_RE.match(token)
    if not m:
        return None
    value = int(m.group(1))
    if value <= 0:
        return None
    return value * _UNIT_SECONDS[m.group(2) or "s"]


def _consume(tokens: list[str], rest: str, count: int) -> str:
    """Drop the first ``count`` whitespace-delimited tokens off ``rest``."""
    remainder = rest
    for _ in range(count):
        parts = remainder.split(maxsplit=1)
        remainder = parts[1] if len(parts) == 2 else ""
    return remainder.strip()


def parse_command(content: str) -> ParsedCommand | None:
    """Parse ``/loop``/``/goal`` from an outgoing message.

    Returns None for anything else (pass-through to the agent).
    """
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text.startswith("/"):
        return None
    # First whitespace-delimited token after the slash — a message like
    # "/looping ..." must not read as the loop command.
    head, _, rest = text[1:].partition(" ")
    head = head.lower()
    if head not in ("loop", "goal"):
        return None
    rest = rest.strip()

    if not rest:
        return ParsedCommand(kind=head, action="status")
    if rest.lower() == "stop":
        return ParsedCommand(kind=head, action="stop")

    tokens = rest.split()
    if head == "goal":
        # /goal [--max N] <text...> — the remainder is the goal itself.
        return _parse_goal_start(tokens, rest)

    # /loop [interval|auto] [--max N] <prompt...>
    interval: int | None = None  # None = auto pacing
    idx = 0
    first = tokens[0].lower()
    if first == "auto":
        idx = 1
    else:
        parsed = _parse_interval(first)
        if parsed is not None:
            interval = parsed
            idx = 1
    max_iterations: int | None = None
    if idx < len(tokens) and tokens[idx] == "--max":
        if idx + 1 >= len(tokens) or not tokens[idx + 1].isdigit():
            return None  # malformed --max: pass through as plain text
        max_iterations = max(1, int(tokens[idx + 1]))
        idx += 2
    prompt = _consume(tokens, rest, idx)
    if not prompt:
        # "/loop 5m" with no prompt is malformed — surface as plain text.
        return None
    return ParsedCommand(
        kind="loop",
        action="start",
        prompt=prompt,
        interval_seconds=interval,
        max_iterations=max_iterations or DEFAULT_LOOP_MAX_ITERATIONS,
    )


def _parse_goal_start(tokens: list[str], rest: str) -> ParsedCommand | None:
    idx = 0
    max_iterations: int | None = None
    if tokens[0] == "--max":
        if len(tokens) < 2 or not tokens[1].isdigit():
            return None
        max_iterations = max(1, int(tokens[1]))
        idx = 2
    prompt = _consume(tokens, rest, idx)
    if not prompt:
        return None
    return ParsedCommand(
        kind="goal",
        action="start",
        prompt=prompt,
        interval_seconds=None,
        max_iterations=max_iterations or DEFAULT_GOAL_MAX_ITERATIONS,
    )
