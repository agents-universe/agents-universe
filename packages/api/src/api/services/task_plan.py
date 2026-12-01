"""Latest task-plan lookup shared by the REST endpoint and turn context.

`plan_task` can run repeatedly in one conversation and each run appends new
`agent_tasks` rows (sequence_num restarts at 0 per plan, old rows are never
deleted). Both the task list endpoint and the agent's injected "Current Task
Plan" context must therefore filter to the newest `task_plan_created` event —
ordering by sequence_num alone interleaves old and new plans with duplicate
numbering.
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.task_event import TaskEvent


def _safe_payload(raw: str | None) -> dict:
    """Parse a stored task-event payload defensively.

    A corrupted/truncated row (e.g. written by an older buggy version) must
    not 500 the caller — it degrades to "no usable plan event".
    """
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


async def latest_plan_task_ids(db: AsyncSession, conversation_id: str) -> list[str] | None:
    """Task ids of the newest `task_plan_created` event for the conversation.

    Returns ``None`` when there is no event or its payload is unusable — the
    caller then falls back to all accumulated rows (legacy behaviour). An
    empty list means the newest plan is *genuinely* empty (the planner emits
    `task_plan_created` before its empty-list early return) and the caller
    must return no tasks, not resurrect a previous plan.
    """
    result = await db.execute(
        select(TaskEvent)
        .where(
            TaskEvent.conversation_id == conversation_id,
            TaskEvent.event_type == "task_plan_created",
        )
        .order_by(TaskEvent.sequence.desc())
        .limit(1)
    )
    evt = result.scalar_one_or_none()
    if evt is None:
        return None
    plan_tasks = _safe_payload(evt.payload).get("tasks")
    if not isinstance(plan_tasks, list):
        return None
    return [
        str(t.get("id"))
        for t in plan_tasks
        if isinstance(t, dict) and t.get("id")
    ]
