"""Self-pacing tool for auto-paced /loop iterations.

Mirrors Claude Code's ScheduleWakeup idea: when a loop runs with no fixed
interval, the model decides each iteration's next delay based on how the
work is going — retry soon when blocked, wait longer when nothing will
change. Injected by ``Agent`` only while an active loop has
``interval_seconds IS NULL`` (see ``Agent.__init__``); executing it emits
``loop_pace`` on the session, and the API side stamps
``conversation_continuations.next_run_at`` so the engine sleeps exactly
that long. Without a call the engine falls back to a bounded default wait.
"""
from __future__ import annotations

from typing import Any

from .base import Tool, ToolContext

# Bounds mirror the intent: a sub-second delay would hot-loop the engine;
# beyond a day is a typo, not a schedule.
_MIN_DELAY_S = 1
_MAX_DELAY_S = 86400


class ScheduleLoopNextTool(Tool):
    """Set when the next auto-paced loop iteration runs."""

    name = "schedule_loop_next"
    prompt_hint = (
        "Self-paced loop only: call once before ending the turn to schedule "
        "the next iteration (delay_seconds from now + a short reason)."
    )
    description = (
        "Schedule the next iteration of the active self-paced loop. Only "
        "available while an auto-paced /loop is running (no fixed interval). "
        "Choose delay_seconds from the current state: a short delay (e.g. 60) "
        "when the work is blocked or actively changing, a longer one (e.g. "
        "900) when nothing will change soon. The loop still stops at its "
        "max iterations or when the user runs /loop stop."
    )
    parameters = {
        "type": "object",
        "properties": {
            "delay_seconds": {
                "type": "integer",
                "description": (
                    "Seconds to wait before the next iteration "
                    f"(minimum {_MIN_DELAY_S}, maximum {_MAX_DELAY_S})"
                ),
                "minimum": _MIN_DELAY_S,
                "maximum": _MAX_DELAY_S,
            },
            "reason": {
                "type": "string",
                "description": "One short sentence: why this delay (shown in the loop status)",
            },
        },
        "required": ["delay_seconds"],
    }

    async def execute(self, params: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        raw = params.get("delay_seconds")
        # bool is an int subclass — True would silently become 1s; integral
        # floats (300.0) are accepted because some providers re-serialize
        # JSON integers as floats.
        if isinstance(raw, bool):
            delay = None
        elif isinstance(raw, int):
            delay = raw
        elif isinstance(raw, float) and raw.is_integer():
            delay = int(raw)
        else:
            delay = None
        if delay is None:
            return {"error": "delay_seconds must be an integer number of seconds"}
        delay = max(_MIN_DELAY_S, min(delay, _MAX_DELAY_S))
        reason = str(params.get("reason", "")).strip()[:500]
        if context.session is not None:
            await context.session.emit(
                "loop_pace", delay_seconds=delay, reason=reason or None
            )
        return {"scheduled": True, "delay_seconds": delay, "reason": reason or None}
