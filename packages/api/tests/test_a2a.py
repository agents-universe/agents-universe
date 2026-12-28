"""A2A protocol surface tests for published agents.

Covers the Agent Card (three paths, gating), JSON-RPC auth, both protocol
dialects (0.3 legacy and v1.0) for send/stream/get/list/cancel, and the
error-code contract. The LLM is replaced with a spy Agent so no external
provider is contacted.
"""
from __future__ import annotations

import asyncio
import json
import uuid

from sqlalchemy import select, update

from test_publish import _make_publish, _mk_key

# ── helpers ──────────────────────────────────────────────────────────────────


def _key_headers(publish_id: str, plain: str) -> dict:
    return {"Authorization": f"Bearer {plain}"}


async def _make_keyed_publish(db, make_project, **kwargs):
    publish, cfg = await _make_publish(db, make_project, **kwargs)
    plain, digest = _mk_key(publish.publish_id)
    from api.models.publish import PublishKey
    db.add(PublishKey(
        publish_id=publish.publish_id, name="k",
        key_hash=digest, key_hint="..." + plain[-4:],
    ))
    await db.commit()
    return publish, plain


def _rpc(method: str, params: dict | None = None, request_id=1) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method,
            "params": params if params is not None else {}}


def _user_msg(text: str = "hello", **extra) -> dict:
    msg = {"role": "ROLE_USER", "messageId": str(uuid.uuid4()),
           "parts": [{"text": text}]}
    msg.update(extra)
    return {"message": msg}


def _legacy_user_msg(text: str = "hello", **extra) -> dict:
    msg = {"role": "user", "messageId": str(uuid.uuid4()),
           "parts": [{"kind": "text", "text": text}]}
    msg.update(extra)
    return {"message": msg}


def _parse_frames(raw: str) -> list[dict]:
    out = []
    for line in raw.split("\n"):
        if line.startswith("data: "):
            out.append(json.loads(line[6:]))
    return out


def _spy_run_turn(captured: dict, *, release: bool = True):
    """Fake run_turn: record the call, emit delta + terminal, release claim.

    The real kernel releases the turn claim in its own finally; the spy
    must too or a second turn on the same conversation hits 409.
    """

    async def _fake(conversation_id, ws, msg, user_id, *, transport=None,
                    interactive=True, actor_user_id=None):
        captured.update({
            "conversation_id": conversation_id,
            "user_id": user_id,
            "actor_user_id": actor_user_id,
            "interactive": interactive,
            "fixed_config_id": msg.get("fixed_config_id"),
            "agent_id": msg.get("agent_id"),
            "content": msg.get("content"),
            "attachments": msg.get("attachments"),
        })
        await transport.send(conversation_id, {"type": "stream_delta", "delta": "a2a reply"})
        await transport.send(conversation_id, {
            "type": "stream_end", "message_id": str(uuid.uuid4()),
            "total_tokens": 0, "stop_reason": "stop",
        })
        if release:
            from api.websocket.manager import manager
            manager.release_turn(conversation_id)

    return _fake


async def _insert_run(db, publish, *, status="completed", thread_id=None,
                      with_messages=True):
    """Create a publish-scoped conversation + run (+ user/assistant messages)."""
    from api.models.conversation import Conversation
    from api.models.conversation import Message as DbMessage
    from api.models.conversation_run import ConversationRun
    from api.models._compat import now_utc

    conv = Conversation(
        conversation_id=str(uuid.uuid4()),
        project_id=publish.project_id,
        user_id=publish.owner_id,
        source="publish",
        publish_id=str(publish.publish_id),
        thread_id=thread_id or f"t-{uuid.uuid4().hex[:6]}",
    )
    db.add(conv)
    await db.commit()
    await db.refresh(conv)

    user_msg = assistant_msg = None
    if with_messages:
        user_msg = DbMessage(conversation_id=conv.conversation_id, role="user",
                             content="question", sequence_num=1)
        assistant_msg = DbMessage(conversation_id=conv.conversation_id,
                                  role="assistant", content="answer",
                                  sequence_num=2)
        db.add_all([user_msg, assistant_msg])
        await db.commit()
        await db.refresh(user_msg)
        await db.refresh(assistant_msg)

    run = ConversationRun(
        conversation_id=conv.conversation_id,
        user_message_id=user_msg.message_id if user_msg else None,
        status=status,
    )
    if status != "running":
        run.ended_at = now_utc()
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return conv, run, assistant_msg


# ── Agent Card ───────────────────────────────────────────────────────────────


async def test_agent_card_three_paths_same_payload(client, db, make_project):
    publish, _ = await _make_keyed_publish(db, make_project)
    paths = [
        f"/api/p/{publish.publish_id}/agent-card.json",
        f"/api/p/{publish.publish_id}/.well-known/agent-card.json",
        f"/api/p/{publish.publish_id}/.well-known/agent.json",
    ]
    payloads = []
    for path in paths:
        r = await client.get(path)
        assert r.status_code == 200, f"{path}: {r.text}"
        payloads.append(r.json())
    assert payloads[0] == payloads[1] == payloads[2]

    card = payloads[0]
    assert card["name"] == "Test publish"
    assert card["supportedInterfaces"][0]["url"].endswith(
        f"/api/p/{publish.publish_id}/a2a")
    # Legacy 0.3 clients read the top-level url.
    assert card["url"] == card["supportedInterfaces"][0]["url"]
    assert card["capabilities"]["streaming"] is True
    assert card["capabilities"]["pushNotifications"] is False
    assert card["securitySchemes"]["publishKey"]["httpAuthSecurityScheme"]["scheme"] == "Bearer"
    assert card["securityRequirements"][0]["schemes"]["publishKey"] == {"list": []}
    assert card["skills"][0]["id"] == publish.agent_slug
    # Card is public metadata: no key material anywhere in it.
    assert "pua_" not in json.dumps(card)


async def test_agent_card_gating(client, db, make_project):
    publish, _ = await _make_keyed_publish(db, make_project)
    # Disabled API → 404 on every card path (indistinguishable from missing).
    publish.api_enabled = False
    await db.commit()
    r = await client.get(f"/api/p/{publish.publish_id}/agent-card.json")
    assert r.status_code == 404
    # Unknown publish → 404.
    r = await client.get(f"/api/p/{uuid.uuid4()}/agent-card.json")
    assert r.status_code == 404
    # Private project cuts discovery off (viewer_id=None like the key API).
    publish.api_enabled = True
    from api.models.project import Project
    proj = (await db.execute(
        select(Project).where(Project.project_id == publish.project_id)
    )).scalar_one()
    proj.visibility = "private"
    await db.commit()
    r = await client.get(f"/api/p/{publish.publish_id}/agent-card.json")
    assert r.status_code == 403


# ── Auth / gating on the JSON-RPC endpoint ───────────────────────────────────


async def test_a2a_requires_matching_key(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    other, other_plain = await _make_keyed_publish(db, make_project)
    body = _rpc("message/send", _legacy_user_msg())

    r = await client.post(f"/api/p/{publish.publish_id}/a2a", json=body)
    assert r.status_code == 401
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, "pua_wrong_xyz"),
        json=body,
    )
    assert r.status_code == 401
    # Another publish's key must not open this endpoint.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, other_plain),
        json=body,
    )
    assert r.status_code == 401
    # Valid key passes auth; an unknown task id is a protocol-level miss.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("tasks/get", {"id": str(uuid.uuid4())}),
    )
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32001


async def test_a2a_disabled_publish_rejected(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    publish.api_enabled = False
    await db.commit()
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("message/send", _legacy_user_msg()),
    )
    assert r.status_code == 403


# ── message/send (legacy dialect) ───────────────────────────────────────────


async def test_send_legacy_dialect(client, db, make_project, monkeypatch):
    publish, plain = await _make_keyed_publish(db, make_project)
    captured: dict = {}
    monkeypatch.setattr("api.services.agent_turn.run_turn",
                        _spy_run_turn(captured))

    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("message/send", _legacy_user_msg("hi there")),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["jsonrpc"] == "2.0" and body["id"] == 1
    result = body["result"]
    # Legacy: the Task object itself, kind-discriminated.
    assert result["kind"] == "task"
    assert result["status"]["state"] == "completed"
    assert result["contextId"]
    assert result["artifacts"][0]["parts"] == [{"kind": "text", "text": "a2a reply"}]

    # The run executed through the ordinary publish machinery.
    assert captured["user_id"] == publish.owner_id
    assert captured["actor_user_id"] == publish.owner_id
    assert captured["interactive"] is False
    assert captured["fixed_config_id"] == publish.model_config_id
    assert captured["agent_id"] == publish.agent_slug
    assert captured["content"] == "hi there"

    # Conversation is publish-scoped on the default thread.
    from api.models.conversation import Conversation
    conv = (await db.execute(
        select(Conversation).where(
            Conversation.conversation_id == captured["conversation_id"])
    )).scalar_one()
    assert conv.source == "publish"
    assert conv.publish_id == str(publish.publish_id)
    assert conv.thread_id == "default"


async def test_send_v1_dialect(client, db, make_project, monkeypatch):
    publish, plain = await _make_keyed_publish(db, make_project)
    captured: dict = {}
    monkeypatch.setattr("api.services.agent_turn.run_turn",
                        _spy_run_turn(captured))

    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("SendMessage", _user_msg("v1 hello")),
    )
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    # v1: SendMessageResponse oneof wrapper, ProtoJSON enum, member parts.
    task = result["task"]
    assert "kind" not in task
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["artifacts"][0]["parts"] == [{"text": "a2a reply"}]
    assert task["artifacts"][0]["artifactId"]
    assert captured["content"] == "v1 hello"


async def test_send_continues_via_context_id(client, db, make_project, monkeypatch):
    publish, plain = await _make_keyed_publish(db, make_project)
    captured: list[dict] = []

    async def _fake(conversation_id, ws, msg, user_id, *, transport=None,
                    interactive=True, actor_user_id=None):
        captured.append({"conversation_id": conversation_id, "content": msg.get("content")})
        await transport.send(conversation_id, {"type": "stream_delta", "delta": "r"})
        await transport.send(conversation_id, {
            "type": "stream_end", "message_id": str(uuid.uuid4()),
            "total_tokens": 0, "stop_reason": "stop",
        })
        from api.websocket.manager import manager
        manager.release_turn(conversation_id)

    monkeypatch.setattr("api.services.agent_turn.run_turn", _fake)
    headers = _key_headers(publish.publish_id, plain)

    # First turn: default thread.
    r = await client.post(f"/api/p/{publish.publish_id}/a2a", headers=headers,
                          json=_rpc("message/send", _legacy_user_msg("one")))
    first_ctx = r.json()["result"]["contextId"]

    # Second turn echoing the contextId lands on the SAME conversation.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a", headers=headers,
        json=_rpc("message/send", _legacy_user_msg("two", contextId=first_ctx)),
    )
    assert r.status_code == 200, r.text
    assert r.json()["result"]["contextId"] == first_ctx
    assert captured[0]["conversation_id"] == captured[1]["conversation_id"]

    # A client-generated contextId partitions into its own thread.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a", headers=headers,
        json=_rpc("message/send", _legacy_user_msg("x", contextId="my-thread")),
    )
    assert r.status_code == 200, r.text
    from api.models.conversation import Conversation
    conv = (await db.execute(
        select(Conversation).where(
            Conversation.conversation_id == r.json()["result"]["contextId"])
    )).scalar_one()
    assert conv.thread_id == "my-thread"
    assert conv.publish_id == str(publish.publish_id)


async def test_send_file_parts_reach_run_turn(client, db, make_project, monkeypatch):
    """Parsed file parts must arrive on msg['attachments'].

    The handlers stash them as inbound_attachments on the transport; the
    spawn path has to read THAT attribute — the transports define no
    .attachments of their own, so a getattr there drops every inbound file.
    """
    publish, plain = await _make_keyed_publish(db, make_project)
    captured: dict = {}
    monkeypatch.setattr("api.services.agent_turn.run_turn",
                        _spy_run_turn(captured))
    headers = _key_headers(publish.publish_id, plain)

    r = await client.post(f"/api/p/{publish.publish_id}/a2a", headers=headers,
                          json=_rpc("message/send", _legacy_user_msg("warmup")))
    ctx = r.json()["result"]["contextId"]

    url = f"/api/media/{publish.project_id}/{ctx}/report.pdf"
    msg = _legacy_user_msg("see attached")
    msg["message"]["parts"].append({
        "kind": "file",
        "file": {"fileUri": url, "name": "report.pdf", "mimeType": "application/pdf"},
    })
    r = await client.post(f"/api/p/{publish.publish_id}/a2a", headers=headers,
                          json=_rpc("message/send", msg, request_id=2))
    assert r.status_code == 200, r.text

    assert captured["attachments"] == [
        {"url": url, "name": "report.pdf", "media_type": "application/pdf"}
    ]


async def test_send_more_than_ten_file_parts_rejected(
    client, db, make_project, monkeypatch
):
    """The ≤10 attachment bound holds on the A2A entry point too."""
    publish, plain = await _make_keyed_publish(db, make_project)
    captured: dict = {}
    monkeypatch.setattr("api.services.agent_turn.run_turn",
                        _spy_run_turn(captured))

    msg = _legacy_user_msg("flood")
    for i in range(11):
        msg["message"]["parts"].append(
            {"kind": "file", "file": {"fileUri": f"/api/media/p/c/f{i}.png"}}
        )
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("message/send", msg),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["error"]["code"] == -32602
    # Fail fast: the rejected message must not consume a run.
    assert captured == {}


# ── message/stream (SSE) ─────────────────────────────────────────────────────


async def test_stream_legacy_dialect_frames(client, db, make_project, monkeypatch):
    publish, plain = await _make_keyed_publish(db, make_project)
    captured: dict = {}
    monkeypatch.setattr("api.services.agent_turn.run_turn",
                        _spy_run_turn(captured))

    async with client.stream(
        "POST", f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("message/stream", _legacy_user_msg("stream me"), request_id=9),
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        raw = ""
        async for line in resp.aiter_lines():
            raw += line + "\n"

    frames = _parse_frames(raw)
    assert frames, raw
    # Every frame is a JSON-RPC envelope echoing the request id.
    assert all(f["jsonrpc"] == "2.0" and f["id"] == 9 for f in frames)
    results = [f["result"] for f in frames]

    # 1) stream begins with the Task object (legacy kind-discriminated).
    assert results[0]["kind"] == "task"
    assert results[0]["status"]["state"] == "working"
    # 2) deltas arrive as append artifact updates.
    artifact_frames = [r for r in results if r.get("kind") == "artifact-update"]
    assert artifact_frames, results
    assert artifact_frames[0]["append"] is True
    assert artifact_frames[0]["artifact"]["parts"] == [{"kind": "text", "text": "a2a reply"}]
    # 3) terminal status update closes the stream.
    status_frames = [r for r in results if r.get("kind") == "status-update"]
    assert status_frames and status_frames[-1]["final"] is True
    assert status_frames[-1]["status"]["state"] == "completed"
    # Nothing may follow the terminal frame.
    assert results[-1] is status_frames[-1]

    assert captured["interactive"] is False
    assert captured["content"] == "stream me"


async def test_stream_v1_dialect_frames(client, db, make_project, monkeypatch):
    publish, plain = await _make_keyed_publish(db, make_project)
    monkeypatch.setattr("api.services.agent_turn.run_turn",
                        _spy_run_turn({}))

    async with client.stream(
        "POST", f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("SendStreamingMessage", _user_msg("go"), request_id=5),
    ) as resp:
        assert resp.status_code == 200
        raw = ""
        async for line in resp.aiter_lines():
            raw += line + "\n"

    results = [f["result"] for f in _parse_frames(raw)]
    # v1: wrapper objects, no kind fields, ProtoJSON enums.
    assert "task" in results[0]
    assert results[0]["task"]["status"]["state"] == "TASK_STATE_WORKING"
    assert "kind" not in results[0]["task"]
    updates = [r["artifactUpdate"] for r in results if "artifactUpdate" in r]
    assert updates and updates[0]["append"] is True
    assert updates[0]["artifact"]["parts"] == [{"text": "a2a reply"}]
    statuses = [r["statusUpdate"] for r in results if "statusUpdate" in r]
    assert statuses[-1]["status"]["state"] == "TASK_STATE_COMPLETED"


# ── tasks/get ────────────────────────────────────────────────────────────────


async def test_get_task_scoped_and_serialized(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    other, _ = await _make_keyed_publish(db, make_project)
    conv, run, asst = await _insert_run(db, publish)

    # Foreign publish's run must be indistinguishable from a missing one.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("tasks/get", {"id": run.run_id}),
    )
    # This run IS ours — valid.
    assert r.status_code == 200 and "result" in r.json(), r.text

    other_conv, other_run, _ = await _insert_run(db, other)
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("tasks/get", {"id": other_run.run_id}),
    )
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32001

    # Legacy dialect serialization: artifact + history + state.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("tasks/get", {"id": run.run_id, "historyLength": 10},
                  request_id=3),
    )
    task = r.json()["result"]
    assert task["kind"] == "task"
    assert task["status"]["state"] == "completed"
    assert task["id"] == run.run_id
    assert task["contextId"] == conv.conversation_id
    assert task["artifacts"][0]["artifactId"] == asst.message_id
    assert task["artifacts"][0]["parts"] == [{"kind": "text", "text": "answer"}]
    assert [m["role"] for m in task["history"]] == ["user", "agent"]

    # historyLength: 0 → no history key at all.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("tasks/get", {"id": run.run_id, "historyLength": 0}),
    )
    assert "history" not in r.json()["result"]


async def test_get_task_running_maps_to_working(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    _conv, run, _ = await _insert_run(db, publish, status="running",
                                      with_messages=False)
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("GetTask", {"id": run.run_id}),
    )
    task = r.json()["result"]
    assert task["status"]["state"] == "TASK_STATE_WORKING"
    assert "artifacts" not in task  # no reply to show mid-run


# ── tasks/list ───────────────────────────────────────────────────────────────


async def test_list_tasks_scoped_and_paginated(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    other, _ = await _make_keyed_publish(db, make_project)
    _c1, r1, _ = await _insert_run(db, publish)
    _c2, r2, _ = await _insert_run(db, publish, status="failed")
    await _insert_run(db, other)  # must never appear

    headers = _key_headers(publish.publish_id, plain)
    r = await client.post(f"/api/p/{publish.publish_id}/a2a", headers=headers,
                          json=_rpc("tasks/list", {}, request_id=2))
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    ids = {t["id"] for t in result["tasks"]}
    assert ids == {r1.run_id, r2.run_id}
    assert result["nextPageToken"] == ""

    # pageSize=1 → one task + a cursor; second page holds the rest.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a", headers=headers,
        json=_rpc("tasks/list", {"pageSize": 1}, request_id=3),
    )
    page1 = r.json()["result"]
    assert len(page1["tasks"]) == 1
    assert page1["nextPageToken"] == "1"
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a", headers=headers,
        json=_rpc("tasks/list", {"pageSize": 1, "pageToken": page1["nextPageToken"]}),
    )
    page2 = r.json()["result"]
    assert len(page2["tasks"]) == 1
    assert page2["nextPageToken"] == ""

    # Status filter (either casing) narrows the page.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a", headers=headers,
        json=_rpc("tasks/list", {"status": "TASK_STATE_FAILED"}),
    )
    filtered = r.json()["result"]
    assert [t["id"] for t in filtered["tasks"]] == [r2.run_id]

    # Unrecognized status → -32602, not a 500.
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a", headers=headers,
        json=_rpc("tasks/list", {"status": "TASK_STATE_RUNNING"}),
    )
    assert r.json()["error"]["code"] == -32602


# ── tasks/cancel ─────────────────────────────────────────────────────────────


async def test_cancel_running_task(client, db, make_project, monkeypatch):
    publish, plain = await _make_keyed_publish(db, make_project)
    _conv, run, _ = await _insert_run(db, publish, status="running",
                                      with_messages=False)

    from api.websocket.manager import manager
    signals: list[tuple[str, str]] = []

    def _signal(conversation_id, *, reason="abort_signal"):
        signals.append((conversation_id, reason))
        # The real kernel unwinds into `interrupted`; simulate that transition
        # asynchronously so the cancel poll observes it on its first re-read.

        async def _flip():
            from api.database import AsyncSessionLocal
            from api.models._compat import now_utc
            from api.models.conversation_run import ConversationRun
            async with AsyncSessionLocal() as session:
                await session.execute(
                    update(ConversationRun)
                    .where(ConversationRun.run_id == run.run_id)
                    .values(status="interrupted", ended_at=now_utc())
                )
                await session.commit()

        asyncio.get_running_loop().create_task(_flip())

    monkeypatch.setattr(manager, "signal_abort", _signal)
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("CancelTask", {"id": run.run_id}),
    )
    assert r.status_code == 200, r.text
    task = r.json()["result"]
    # The abort signal flipped the run to `interrupted` before the poll's
    # first re-read, so the returned task reflects the cancellation.
    assert task["status"]["state"] == "TASK_STATE_CANCELED"
    assert signals and signals[0][0] == _conv.conversation_id
    # monkeypatch restores manager.signal_abort at teardown.


async def test_cancel_terminal_task_rejected(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    _conv, run, _ = await _insert_run(db, publish, status="completed")
    r = await client.post(
        f"/api/p/{publish.publish_id}/a2a",
        headers=_key_headers(publish.publish_id, plain),
        json=_rpc("tasks/cancel", {"id": run.run_id}),
    )
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32002


# ── protocol errors / capability refusal ─────────────────────────────────────


async def test_unknown_method_and_refusals(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    headers = _key_headers(publish.publish_id, plain)
    url = f"/api/p/{publish.publish_id}/a2a"

    cases = {
        "bogus/method": -32601,
        "SubscribeToTask": -32004,
        "tasks/resubscribe": -32004,
        "tasks/pushNotificationConfig/set": -32003,
        "CreateTaskPushNotificationConfig": -32003,
        "GetExtendedAgentCard": -32004,
    }
    for method, expected in cases.items():
        r = await client.post(url, headers=headers, json=_rpc(method, {"id": "x"}))
        assert r.status_code == 200, f"{method}: {r.text}"
        assert r.json()["error"]["code"] == expected, method


async def test_version_header_gate(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    headers = _key_headers(publish.publish_id, plain)
    url = f"/api/p/{publish.publish_id}/a2a"

    r = await client.post(url, headers={**headers, "A2A-Version": "9.9"},
                          json=_rpc("tasks/get", {"id": "x"}))
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32009

    r = await client.post(url, headers={**headers, "A2A-Version": "0.3"},
                          json=_rpc("tasks/get", {"id": "x"}))
    assert r.json()["error"]["code"] == -32001  # passes the version gate


async def test_malformed_jsonrpc(client, db, make_project):
    publish, plain = await _make_keyed_publish(db, make_project)
    headers = {**_key_headers(publish.publish_id, plain),
               "Content-Type": "application/json"}
    url = f"/api/p/{publish.publish_id}/a2a"

    r = await client.post(url, headers=headers, content="{not json")
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32700

    r = await client.post(url, headers=headers, json={"foo": "bar"})
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32600

    # Missing message → -32602 with a structured reason.
    r = await client.post(url, headers=headers, json=_rpc("message/send", {}))
    assert r.json()["error"]["code"] == -32602

    # Non-user role is refused.
    bad = {"message": {"role": "ROLE_ASSISTANT", "messageId": "m",
                       "parts": [{"text": "hi"}]}}
    r = await client.post(url, headers=headers, json=_rpc("message/send", bad))
    assert r.json()["error"]["code"] == -32602


# ── management API surfaces A2A URLs ─────────────────────────────────────────


async def test_publish_api_returns_a2a_urls(client, db, make_project, as_user):
    publish, _ = await _make_publish(db, make_project)
    async with as_user("test-user"):
        r = await client.get(f"/api/publishes/{publish.publish_id}")
    assert r.status_code == 200
    a2a = r.json()["a2a"]
    assert a2a["card_url"].endswith(f"/api/p/{publish.publish_id}/agent-card.json")
    assert a2a["endpoint_url"].endswith(f"/api/p/{publish.publish_id}/a2a")
