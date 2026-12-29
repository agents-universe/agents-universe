"""In-conversation auto-continuation engine for /loop and /goal.

A conversation may have ONE active continuation row (``conversation_
continuations``, kind ``loop`` or ``goal``). This module owns both the row
mutations and the per-conversation asyncio task that re-feeds prompts into
``run_turn(interactive=False)`` — the same headless-turn machinery the cron
scheduler and channel pipeline use.

Scheduling model (single replica, same assumption as services/scheduler.py):

- **fixed interval** — the bump stamps ``next_run_at = start + interval``;
  the engine sleeps until that instant (pacing from run START, so a slow
  iteration doesn't stack interval + duration);
- **self-paced (``interval_seconds IS NULL``)** — the model calls
  ``schedule_loop_next`` during the iteration (``loop_pace`` event →
  ``pace()`` stamps ``next_run_at``); without a call the engine falls back
  to ``AUTO_FALLBACK_SECONDS``;
- **idle** — an iteration only claims the conversation when no other turn
  holds it; a busy conversation is waited out event-driven (``notify_
  turn_end`` from ``run_turn``'s teardown) with a 1s fallback tick;
- **stop** — any non-``active`` row status stops the engine at its next
  checkpoint; ``/loop stop`` flips the row immediately (the in-flight
  iteration, if any, is allowed to finish rather than aborted mid-stream).

Turn events reach the browser through ``_ManagerTransport``'s manager
multicast, so a live tab streams engine turns exactly like user turns.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select, update

from api.database import AsyncSessionLocal
from api.models.conversation import Conversation, ConversationContinuation

from .commands import ParsedCommand

_log = logging.getLogger("agents_universe.continuation")

# Auto-mode wait when the model never calls schedule_loop_next in an
# iteration — bounded so a pacing-less loop cannot hot-fire token burn.
AUTO_FALLBACK_SECONDS = 60

# Per-conversation engine tasks. Keyed by conversation_id; a finished task
# removes itself, a start() on a live task is a no-op re-check.
_engines: dict[str, asyncio.Task] = {}
# Wakes an engine sleeping out its inter-iteration interval (set by stop()).
_wake_events: dict[str, asyncio.Event] = {}
# Wakes an engine waiting for the conversation to go idle (set by
# notify_turn_end from run_turn's teardown).
_idle_events: dict[str, asyncio.Event] = {}
# Serializes row mutations across start/stop/engine checkpoints.
_lock = asyncio.Lock()
# FastAPI app handed over by lifespan — headless turns read the skill /
# workflow registries and knowledge cache off ws.app.state.
_app: Any = None

_MAX_ENGINE_FAILURES = 3
# Claim-retry tick while another turn holds the conversation.
_BUSY_TICK_S = 1.0


def configure(app: Any) -> None:
    """Receive the FastAPI app (lifespan) for headless run_turn calls."""
    global _app
    _app = app


def notify_turn_end(conversation_id: str) -> None:
    """Wake an engine waiting for the conversation to go idle.

    Called from run_turn's teardown (top-level turns only) AFTER the claim
    is released, so waiters observe is_turn_active() == False immediately.
    """
    ev = _idle_events.get(conversation_id)
    if ev is not None:
        ev.set()


def _payload(row: ConversationContinuation, event_type: str, *, started: bool = False) -> dict:
    return {
        "type": event_type,
        "kind": row.kind,
        "status": row.status,
        "prompt": row.prompt,
        "interval_seconds": row.interval_seconds,
        "max_iterations": row.max_iterations,
        "iterations_done": row.iterations_done,
        "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
        "next_run_at": row.next_run_at.isoformat() if row.next_run_at else None,
        # True only on the /loop|/goal START frame — the client renders the
        # chat confirmation echo from this flag (not from every bump).
        "started": started,
    }


async def _broadcast(
    conversation_id: str, row: ConversationContinuation, *, started: bool = False
) -> None:
    """Push the row's status to every live socket on the conversation."""
    from api.websocket.manager import manager

    event_type = "loop_status" if row.kind == "loop" else "goal_status"
    try:
        await manager.send(conversation_id, _payload(row, event_type, started=started))
    except Exception:
        _log.debug("continuation status broadcast failed for %s", conversation_id, exc_info=True)


async def _load_active(conversation_id: str) -> ConversationContinuation | None:
    """The conversation's active continuation row, if the conversation lives.

    Joined against conversations so a soft-deleted conversation reads as
    "no continuation" and its engine exits instead of firing turns into a
    row the run_turn lookup will reject.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ConversationContinuation)
            .join(Conversation, Conversation.conversation_id == ConversationContinuation.conversation_id)
            .where(
                ConversationContinuation.conversation_id == conversation_id,
                ConversationContinuation.status == "active",
                Conversation.status == "active",
            )
        )
        return result.scalars().first()


async def get_status(conversation_id: str) -> dict | None:
    """Latest continuation row (any status) for the status query / REST GET."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ConversationContinuation)
            .where(ConversationContinuation.conversation_id == conversation_id)
            .order_by(ConversationContinuation.created_at.desc())
            .limit(1)
        )
        row = result.scalars().first()
        if row is None:
            return None
        return _payload(row, "loop_status" if row.kind == "loop" else "goal_status")


async def start(conversation_id: str, cmd: ParsedCommand, user_id: str) -> dict:
    """Create the continuation row (stopping any other active one) and spawn
    the engine. Returns the status payload for the ack."""
    async with _lock:
        async with AsyncSessionLocal() as db:
            existing = (
                await db.execute(
                    select(ConversationContinuation).where(
                        ConversationContinuation.conversation_id == conversation_id,
                        ConversationContinuation.status == "active",
                    )
                )
            ).scalars().first()
            if existing is not None:
                # One active continuation per conversation: starting /goal
                # while a /loop runs replaces it (and vice versa).
                existing.status = "stopped"
                existing.updated_at = _now()
                await db.commit()
                await _broadcast(conversation_id, existing)

            row = ConversationContinuation(
                conversation_id=conversation_id,
                kind=cmd.kind,
                prompt=cmd.prompt,
                interval_seconds=cmd.interval_seconds,
                max_iterations=cmd.max_iterations or 20,
                iterations_done=0,
                status="active",
                created_by=user_id,
                created_at=_now(),
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            payload = _payload(
                row,
                "loop_status" if cmd.kind == "loop" else "goal_status",
                started=True,
            )

    if existing is not None:
        # Wake the engine parked on the REPLACED row: without this it keeps
        # sleeping out the old row's interval before it reads the new one,
        # so a /goal (or new /loop) started over a sleeping /loop would not
        # fire its first iteration until the old slot elapsed — while the
        # ack already said "started". _spawn below is a no-op while that
        # task lives; it takes the new row over on wake.
        ev = _wake_events.get(conversation_id)
        if ev is not None:
            ev.set()

    _spawn(conversation_id)
    await _broadcast(conversation_id, row, started=True)
    return payload


async def stop(conversation_id: str, kind: str) -> dict | None:
    """Stop the conversation's active continuation of ``kind``.

    Returns the stopped row's payload, or None when no such row is active.
    """
    async with _lock:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(ConversationContinuation).where(
                        ConversationContinuation.conversation_id == conversation_id,
                        ConversationContinuation.status == "active",
                        ConversationContinuation.kind == kind,
                    )
                )
            ).scalars().first()
            if row is None:
                return None
            row.status = "stopped"
            row.updated_at = _now()
            await db.commit()
            payload = _payload(row, "loop_status" if kind == "loop" else "goal_status")

    # Wake a sleeping engine so it re-reads the row and exits now rather
    # than after its interval elapses.
    ev = _wake_events.get(conversation_id)
    if ev is not None:
        ev.set()
    await _broadcast(conversation_id, row)
    return payload


async def stop_all(conversation_id: str) -> None:
    """Stop every active continuation of the conversation (delete path)."""
    async with _lock:
        async with AsyncSessionLocal() as db:
            rows = list(
                (
                    await db.execute(
                        select(ConversationContinuation).where(
                            ConversationContinuation.conversation_id == conversation_id,
                            ConversationContinuation.status == "active",
                        )
                    )
                ).scalars().all()
            )
            for row in rows:
                row.status = "stopped"
                row.updated_at = _now()
            await db.commit()
    ev = _wake_events.get(conversation_id)
    if ev is not None:
        ev.set()
    for row in rows:
        await _broadcast(conversation_id, row)


async def pace(conversation_id: str, delay_seconds: int) -> None:
    """Stamp next_run_at from a schedule_loop_next call (auto-paced loop).

    No-op unless an active loop row exists — a stray event from a turn that
    outlived its loop must not reschedule anything. The frame itself already
    went out via forward_events' generic transport send; this only writes the
    row and re-broadcasts the full status so open tabs see the new time.
    """
    try:
        delay = int(delay_seconds)
    except (TypeError, ValueError):
        return
    if delay < 1:
        return
    delay = min(delay, 86400)
    async with _lock:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(ConversationContinuation).where(
                        ConversationContinuation.conversation_id == conversation_id,
                        ConversationContinuation.status == "active",
                        ConversationContinuation.kind == "loop",
                    )
                )
            ).scalars().first()
            if row is None:
                return
            row.next_run_at = _now() + timedelta(seconds=delay)
            row.updated_at = _now()
            await db.commit()
    await _broadcast(conversation_id, row)


async def complete_goal(conversation_id: str) -> None:
    """Flip the active goal row to 'completed' (mark_goal_complete tool)."""
    async with _lock:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(ConversationContinuation).where(
                        ConversationContinuation.conversation_id == conversation_id,
                        ConversationContinuation.status == "active",
                        ConversationContinuation.kind == "goal",
                    )
                )
            ).scalars().first()
            if row is None:
                return
            row.status = "completed"
            row.updated_at = _now()
            await db.commit()
    ev = _wake_events.get(conversation_id)
    if ev is not None:
        ev.set()
    await _broadcast(conversation_id, row)


async def resume_active() -> int:
    """Re-spawn engines for rows left 'active' by a restart. Returns count."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ConversationContinuation)
            .join(Conversation, Conversation.conversation_id == ConversationContinuation.conversation_id)
            .where(
                ConversationContinuation.status == "active",
                Conversation.status == "active",
            )
        )
        rows = list(result.scalars().all())
    for row in rows:
        _spawn(row.conversation_id)
    if rows:
        _log.info("Resumed %d conversation continuation(s)", len(rows))
    return len(rows)


def _spawn(conversation_id: str) -> None:
    existing = _engines.get(conversation_id)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(_engine_loop(conversation_id))
    _engines[conversation_id] = task
    task.add_done_callback(lambda t: _on_engine_done(conversation_id, t))


def _on_engine_done(conversation_id: str, task: asyncio.Task) -> None:
    if _engines.get(conversation_id) is task:
        _engines.pop(conversation_id, None)
        # Trim the per-conversation wait dicts with their engine: they are
        # keyed per conversation and nothing else ever trimmed them, so every
        # conversation ever used leaked its entries for the process lifetime.
        # Only when this task still owns the slot — a successor spawned
        # between completion and this callback may already wait on them;
        # that successor's own done-callback trims instead.
        _wake_events.pop(conversation_id, None)
        _idle_events.pop(conversation_id, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        _log.error(
            "Continuation engine failed for %s: %s", conversation_id, exc, exc_info=exc
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _wait_idle(conversation_id: str) -> bool:
    """Block until no turn holds the conversation.

    Returns False when the continuation stopped while waiting (caller must
    exit without claiming). Event-driven primary — notify_turn_end wakes the
    waiter — with a 1s fallback tick so a missed notification cannot hang
    the engine.
    """
    ev = _idle_events.setdefault(conversation_id, asyncio.Event())
    while True:
        row = await _load_active(conversation_id)
        if row is None:
            return False
        from api.websocket.manager import manager

        if not manager.is_turn_active(conversation_id):
            return True
        ev.clear()
        # Re-check after clear: a turn ending between the first check and
        # the clear would otherwise leave its notification lost.
        if not manager.is_turn_active(conversation_id):
            return True
        try:
            await asyncio.wait_for(ev.wait(), timeout=_BUSY_TICK_S)
        except asyncio.TimeoutError:
            pass


async def _sleep_interval(conversation_id: str, seconds: float, row_id: str) -> None:
    """Sleep out the pacing interval; stop()/replacement wakes it early.

    ``row_id`` is the row the caller read: re-checked AFTER clear() so a
    stop()/start() that landed between that read and this entry is not
    lost to the clear (same double-check pattern as _wait_idle) — a set
    before the clear would otherwise leave the engine parked out the old
    row's full interval, and a set after it wakes the waiter normally.
    """
    ev = _wake_events.setdefault(conversation_id, asyncio.Event())
    ev.clear()
    row = await _load_active(conversation_id)
    if row is None or row.continuation_id != row_id:
        return
    try:
        await asyncio.wait_for(ev.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


def _iteration_prompt(row: ConversationContinuation, n: int) -> str:
    if row.kind == "loop":
        return f"[循环 · {n}/{row.max_iterations}] {row.prompt}"
    if n == 1:
        # The goal text itself reads as the user's opening message.
        return row.prompt
    return (
        f"[目标推进 · {n}/{row.max_iterations}] 检查目标进度并执行下一步。"
        f"目标：{row.prompt}\n"
        "若目标已达成，调用 mark_goal_complete 工具收尾；"
        "若被阻塞，说明阻塞点并调整方案继续推进。"
    )


async def _bump_iteration(
    row_id: str, n: int, interval_seconds: int | None
) -> tuple[datetime, datetime | None]:
    """Stamp iteration n's counters; return (last_run_at, next_run_at).

    The stamps are returned so the caller can mirror them onto its detached
    row before broadcasting — the UPDATE bypasses that instance, and a
    broadcast carrying the pre-bump next_run_at would show the PREVIOUS
    iteration's slot (a past instant) in the plan panel.
    """
    stamped = _now()
    next_run = stamped + timedelta(seconds=interval_seconds) if interval_seconds else None
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(ConversationContinuation)
            .where(ConversationContinuation.continuation_id == row_id)
            .values(
                iterations_done=n,
                last_run_at=stamped,
                next_run_at=next_run,
                updated_at=stamped,
            )
        )
        await db.commit()
    return stamped, next_run


async def _finish(conversation_id: str, row: ConversationContinuation, status: str) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(ConversationContinuation)
            .where(ConversationContinuation.continuation_id == row.continuation_id)
            .values(status=status, updated_at=_now())
        )
        await db.commit()
    row.status = status
    ev = _wake_events.get(conversation_id)
    if ev is not None:
        ev.set()
    await _broadcast(conversation_id, row)


async def _engine_loop(conversation_id: str) -> None:
    """Drive iterations until the row leaves 'active' status."""
    from api.services.agent_turn import run_turn
    from api.services.scheduled_runs import agent_turn_slot_guard
    from api.websocket.manager import manager

    last_start: float | None = None
    failures = 0
    driving: str | None = None

    while True:
        row = await _load_active(conversation_id)
        if row is None:
            return
        if row.continuation_id != driving:
            # A fresh continuation replaced the one this engine started on
            # (start() over an active row takes the parked engine over) —
            # the old row's pacing/failure state must not leak into it.
            driving = row.continuation_id
            last_start = None
            failures = 0

        # Done? Check BEFORE pacing so a finished loop never sleeps out an
        # interval (or the auto-mode fallback) it will not use.
        if row.iterations_done >= row.max_iterations:
            status = "completed" if row.kind == "goal" else "stopped"
            await _finish(conversation_id, row, status)
            return

        # Loop pacing — goal iterations fire back-to-back (keep advancing);
        # loops wait for their next slot:
        #   1. next_run_at set → sleep until it. Fixed intervals stamp it at
        #      the bump (start + interval = pacing from run START); auto mode
        #      gets it from the model's schedule_loop_next (loop_pace event).
        #   2. auto mode with no pace pick → bounded fallback wait.
        if row.kind == "loop":
            if row.next_run_at is not None:
                remain = (row.next_run_at - _now()).total_seconds()
                if remain > 0:
                    await _sleep_interval(conversation_id, remain, row.continuation_id)
                    continue  # re-read row: stop() may have landed during sleep
            elif row.interval_seconds is None and last_start is not None:
                # Previous iteration never called schedule_loop_next.
                await _sleep_interval(conversation_id, AUTO_FALLBACK_SECONDS, row.continuation_id)

        if not await _wait_idle(conversation_id):
            return

        if not await manager.claim_turn(conversation_id):
            # A user turn won the race — never interleave; retry shortly.
            await asyncio.sleep(_BUSY_TICK_S)
            continue

        # Re-read under the claim: stop()/start() may have flipped the row
        # between the idle check and the claim.
        row = await _load_active(conversation_id)
        if row is None:
            manager.release_turn(conversation_id)
            return

        if row.iterations_done >= row.max_iterations:
            manager.release_turn(conversation_id)
            status = "completed" if row.kind == "goal" else "stopped"
            await _finish(conversation_id, row, status)
            return

        # Claim the iteration slot BEFORE run_turn: run_turn's own finally
        # releases the claim it finds (same handoff contract the scheduler
        # relies on). The LLM slot cap keeps engine turns from stampeding
        # alongside scheduled/channel headless turns.
        sem = agent_turn_slot_guard()
        await sem.acquire()
        try:
            # Re-read after the slot wait: stop()/start() may have landed
            # while we queued — never burn a turn on a stopped continuation.
            row = await _load_active(conversation_id)
            if row is None:
                manager.release_turn(conversation_id)
                return
            if row.continuation_id != driving:
                # Replaced while queued (twin of the top-of-loop check).
                driving = row.continuation_id
                last_start = None
                failures = 0
            n = row.iterations_done + 1
            prompt = _iteration_prompt(row, n)
            interval = row.interval_seconds
            user_id = row.created_by

            stamped, next_run = await _bump_iteration(row.continuation_id, n, interval)
            row.iterations_done = n
            row.last_run_at = stamped
            row.next_run_at = next_run
            last_start = time.monotonic()
            await _broadcast(conversation_id, row)

            # Loop iterations keep their prompt verbatim under a turn marker;
            # goal iteration 1 already carries the bare goal text.
            await run_turn(
                conversation_id,
                ws=SimpleNamespace(app=_app),
                # _continuation marks this as an engine iteration: agent_turn
                # injects the self-paced loop block only for these, never for
                # a user's own message while a loop idles between runs.
                msg={"content": prompt, "_continuation": True},
                user_id=user_id,
                interactive=False,
                actor_user_id=user_id,
            )
            failures = 0
        except Exception:
            failures += 1
            # Log from row, not the in-try locals: a failure before the
            # re-read's assignments must not raise UnboundLocalError here
            # and mask the original exception.
            _log.warning(
                "Continuation iteration failed for %s (%s %d/%d, failure %d):",
                conversation_id, row.kind, row.iterations_done, row.max_iterations,
                failures, exc_info=True,
            )
            if failures >= _MAX_ENGINE_FAILURES:
                await _finish(conversation_id, row, "failed")
                return
        finally:
            sem.release()

        # The iteration's own run_turn teardown already notified idle; the
        # loop re-reads the row next pass — stop/completion land there.
