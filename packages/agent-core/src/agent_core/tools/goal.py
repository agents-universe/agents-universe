"""Goal completion tool — signals that the active /goal has been achieved.

Injected by ``Agent`` only while an active goal context is present (see
``Agent.__init__``), mirroring how ``plan_task`` is framework-level
behavior rather than an ordinary declared tool. Executing it emits
``goal_status`` on the session; the API side flips the
``conversation_continuations`` row to ``completed`` and the in-process
engine stops at its next checkpoint.
"""
from __future__ import annotations

from typing import Any

from .base import Tool, ToolContext


class MarkGoalCompleteTool(Tool):
    """Declare the active goal achieved — ends the /goal continuation."""

    name = "mark_goal_complete"
    prompt_hint = (
        "Call exactly once when the Active Goal is fully achieved — do not "
        "announce completion in text alone."
    )
    description = (
        "Report that the active goal has been fully achieved. Only call this "
        "when the stated goal is verifiably complete; the call ends the "
        "autonomous goal-advance loop for this conversation. If the goal is "
        "only partially done or blocked, do NOT call it — keep working or "
        "report the blocker instead."
    )
    parameters = {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "One or two sentences describing how the goal was achieved",
            },
        },
        "required": ["summary"],
    }

    async def execute(self, params: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        summary = str(params.get("summary", "")).strip()[:2000]
        if context.session is not None:
            await context.session.emit("goal_status", status="completed", summary=summary)
        return {"completed": True, "summary": summary}
