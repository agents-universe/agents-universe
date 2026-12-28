"""In-conversation continuation engine (/loop, /goal).

Engine drives real DB rows + the real turn claim; ``run_turn`` and the
engine spawner are patched so no LLM call ever happens. The schema side is
covered for free — conftest migrates the full Alembic chain (including the
conversation_continuations revision) to build the test DB.
"""
from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select

from api.models.agent import Agent
from api.models.conversation import Conversation, ConversationContinuation
from api.services import continuation
from api.services.commands import ParsedCommand
from api.websocket.manager import manager


async def _make_conversation(client, db, project) -> str:
    slug = f"cont-tester-{uuid.uuid4().hex[:8]}"
    db.add(Agent(slug=slug, display_name="Cont Tester", is_system=True))
    await db.commit()
    resp = await client.post(
        f"/api/projects/{project.project_id}/conversations",
        json={"agent_id": slug},
    )
    assert resp.status_code == 200
    return resp.json()["conversation_id"]


async def _row(db, conversation_id: str) -> ConversationContinuation | None:
    result = await db.execute(
        select(ConversationContinuation).where(
            ConversationContinuation.conversation_id == conversation_id
        ).order_by(ConversationContinuation.created_at.desc())
    )
    return result.scalars().first()


def _cmd(kind: str = "loop", **kw) -> ParsedCommand:
    defaults = dict(
        kind=kind,
        action="start",
        prompt="check deploy",
        interval_seconds=None,
        max_iterations=2,
    )
    defaults.update(kw)
    return ParsedCommand(**defaults)


async def test_start_replaces_existing_active_row(client, db, make_project, monkeypatch):
    """One active continuation per conversation — starting the other kind stops it."""
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    await continuation.start(cid, _cmd("loop"), "test-user")
    await continuation.start(cid, _cmd("goal", prompt="ship it", max_iterations=50), "test-user")

    db.expire_all()
    rows = list(
        (
            await db.execute(
                select(ConversationContinuation).where(
                    ConversationContinuation.conversation_id == cid
                )
            )
        ).scalars().all()
    )
    assert len(rows) == 2
    by_kind = {r.kind: r for r in rows}
    assert by_kind["loop"].status == "stopped"
    assert by_kind["goal"].status == "active"
    assert by_kind["goal"].prompt == "ship it"
    assert by_kind["goal"].max_iterations == 50


async def test_stop_flips_row_and_returns_payload(client, db, make_project, monkeypatch):
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    await continuation.start(cid, _cmd("loop"), "test-user")
    payload = await continuation.stop(cid, "loop")
    assert payload is not None
    assert payload["status"] == "stopped"
    assert payload["kind"] == "loop"

    # Stopping again finds nothing active.
    assert await continuation.stop(cid, "loop") is None
    # Wrong kind never touches the row.
    assert await continuation.stop(cid, "goal") is None


async def test_status_endpoint_and_get_status(client, db, make_project, monkeypatch):
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    resp = await client.get(f"/api/conversations/{cid}/continuation")
    assert resp.status_code == 200
    assert resp.json() is None

    await continuation.start(cid, _cmd("goal", prompt="make it green"), "test-user")
    resp = await client.get(f"/api/conversations/{cid}/continuation")
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "goal"
    assert body["status"] == "active"
    assert body["prompt"] == "make it green"


async def test_rest_stop_endpoint(client, db, make_project, monkeypatch):
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    project = await make_project()
    cid = await _make_conversation(client, db, project)
    await continuation.start(cid, _cmd("loop"), "test-user")

    resp = await client.post(
        f"/api/conversations/{cid}/continuation/stop?kind=loop"
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "stopped"

    # Bad kind is rejected.
    resp = await client.post(
        f"/api/conversations/{cid}/continuation/stop?kind=nope"
    )
    assert resp.status_code == 400


async def test_loop_engine_runs_to_max_then_stops(client, db, make_project, monkeypatch):
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    prompts: list[str] = []

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        assert conversation_id == cid
        assert kwargs.get("interactive") is False
        prompts.append(msg["content"])
        # Real run_turn releases the claim in its finally; fakes must too or
        # the engine's next _wait_idle would wait on a claim it holds itself.
        manager.release_turn(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    await continuation.start(cid, _cmd("loop", max_iterations=2), "test-user")

    await asyncio.wait_for(continuation._engine_loop(cid), timeout=10)

    assert len(prompts) == 2
    assert prompts[0] == "[循环 · 1/2] check deploy"
    assert prompts[1] == "[循环 · 2/2] check deploy"

    db.expire_all()
    row = await _row(db, cid)
    assert row is not None
    assert row.status == "stopped"  # loop exhaustion = stopped, not completed
    assert row.iterations_done == 2


async def test_goal_engine_stops_when_tool_completes(client, db, make_project, monkeypatch):
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    prompts: list[str] = []

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        prompts.append(msg["content"])
        manager.release_turn(conversation_id)
        # Simulate mark_goal_complete landing through forward_events.
        await continuation.complete_goal(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    await continuation.start(
        cid, _cmd("goal", prompt="make it green", max_iterations=50), "test-user"
    )

    await asyncio.wait_for(continuation._engine_loop(cid), timeout=10)

    assert len(prompts) == 1
    # First goal iteration carries the bare goal text (reads as the user's
    # opening message); completion flips the row before a second fires.
    assert prompts[0] == "make it green"

    db.expire_all()
    row = await _row(db, cid)
    assert row is not None
    assert row.status == "completed"
    assert row.iterations_done == 1


async def test_goal_engine_continuation_prompt_format(client, db, make_project, monkeypatch):
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    prompts: list[str] = []

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        prompts.append(msg["content"])
        manager.release_turn(conversation_id)
        if len(prompts) >= 2:
            await continuation.complete_goal(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    await continuation.start(
        cid, _cmd("goal", prompt="make it green"), "test-user"
    )
    await asyncio.wait_for(continuation._engine_loop(cid), timeout=10)

    assert len(prompts) == 2
    assert prompts[0] == "make it green"
    assert prompts[1].startswith("[目标推进 · 2/2]")
    assert "make it green" in prompts[1]
    assert "mark_goal_complete" in prompts[1]


async def test_engine_waits_out_a_held_claim(client, db, make_project, monkeypatch):
    """Never interleave with a user turn — wait for the claim, then run."""
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    prompts: list[str] = []

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        prompts.append(msg["content"])
        manager.release_turn(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    await continuation.start(cid, _cmd("loop", max_iterations=1), "test-user")

    # Hold the claim as if a user turn were mid-flight.
    assert await manager.claim_turn(cid)
    engine = asyncio.create_task(continuation._engine_loop(cid))
    await asyncio.sleep(0.15)
    assert prompts == []  # still waiting, not interleaved

    manager.release_turn(cid)
    continuation.notify_turn_end(cid)  # what run_turn's teardown would do
    await asyncio.wait_for(engine, timeout=10)

    assert len(prompts) == 1
    manager.release_turn(cid)  # idempotent; engine's run_turn never released


async def test_engine_interval_paces_iterations(client, db, make_project, monkeypatch):
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    stamps: list[float] = []

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        import time as _time
        stamps.append(_time.monotonic())
        manager.release_turn(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    await continuation.start(
        cid, _cmd("loop", interval_seconds=1, max_iterations=2), "test-user"
    )

    await asyncio.wait_for(continuation._engine_loop(cid), timeout=15)
    assert len(stamps) == 2
    # Pacing is from run START: the gap between starts must cover the interval.
    assert stamps[1] - stamps[0] >= 0.9


async def test_stop_wakes_a_sleeping_engine(client, db, make_project, monkeypatch):
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        manager.release_turn(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    # Long interval: without the wake-up the engine would sleep for hours.
    await continuation.start(
        cid, _cmd("loop", interval_seconds=3600, max_iterations=5), "test-user"
    )

    engine = asyncio.create_task(continuation._engine_loop(cid))
    await asyncio.sleep(0.1)  # let the first iteration finish and park in sleep
    payload = await continuation.stop(cid, "loop")
    assert payload is not None

    await asyncio.wait_for(engine, timeout=5)  # returns promptly, not in 1h

    db.expire_all()
    row = await _row(db, cid)
    assert row is not None
    assert row.status == "stopped"
    assert row.iterations_done == 1


async def test_ws_command_handler_dispatches_start_and_stop(client, db, make_project, monkeypatch):
    """The WS message-branch glue: parse_command output → continuation ops."""
    from api.services.commands import parse_command
    from api.websocket.handlers import _handle_continuation_command

    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    start_cmd = parse_command("/loop 5m --max 4 poll the build")
    assert start_cmd is not None
    await _handle_continuation_command(cid, start_cmd, "test-user")

    status = await continuation.get_status(cid)
    assert status is not None
    assert status["kind"] == "loop"
    assert status["status"] == "active"
    assert status["interval_seconds"] == 300
    assert status["max_iterations"] == 4
    assert status["prompt"] == "poll the build"

    stop_cmd = parse_command("/loop stop")
    assert stop_cmd is not None
    await _handle_continuation_command(cid, stop_cmd, "test-user")

    status = await continuation.get_status(cid)
    assert status is not None
    assert status["status"] == "stopped"


async def test_soft_deleted_conversation_engine_exits(client, db, make_project, monkeypatch):
    project = await make_project()
    cid = await _make_conversation(client, db, project)

    prompts: list[str] = []

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        prompts.append(msg["content"])
        manager.release_turn(conversation_id)
        # The conversation is soft-deleted mid-flight (rows stay, status flips).
        conv = await db.get(Conversation, conversation_id)
        conv.status = "deleted"
        await db.commit()

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr(continuation, "_spawn", lambda _cid: None)
    await continuation.start(cid, _cmd("loop", max_iterations=5), "test-user")

    await asyncio.wait_for(continuation._engine_loop(cid), timeout=10)
    # One iteration ran; the next _load_active saw the deleted conversation
    # and the engine exited instead of firing into it.
    assert len(prompts) == 1
