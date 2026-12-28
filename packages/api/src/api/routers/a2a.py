"""A2A (Agent2Agent) protocol surface for published agents.

Two route groups:

- **Agent Card** (public): ``GET /api/p/{id}/agent-card.json`` plus the
  two well-known aliases clients auto-discover. Served only while the
  publish's API toggle is on — a disabled publish must not advertise an
  endpoint that would reject every call.
- **JSON-RPC endpoint** (API-key auth): ``POST /api/p/{id}/a2a``. One
  dispatcher for both protocol dialects (v1.0 PascalCase and 0.3 legacy);
  the dialect of the request's method name decides how every outbound
  frame is rendered.

Every run goes through the exact same runtime as the plain publish SSE
API: bounded semaphore, per-conversation turn claim, abort event, the
publisher's pinned model config. A2A is a protocol adapter, not a second
execution path.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import func, select

from api.database import get_db
from api.errors import api_error
from api.json_utils import dumps as json_dumps
from api.models._compat import now_utc
from api.services.a2a import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    UNSUPPORTED_OPERATION,
    VERSION_NOT_SUPPORTED,
    RpcInvalidParams,
    RpcTaskNotCancelable,
    RpcTaskNotFound,
    artifact_from_collector,
    artifact_from_message,
    artifact_update_event,
    build_agent_card,
    is_supported_version,
    normalize_state,
    out_message,
    out_task,
    out_text_part,
    parse_inbound_message,
    resolve_method,
    rpc_error,
    rpc_result,
    send_result,
    status_update_event,
)
from api.services.publish import (
    SSEStream,
    CollectingTransport,
    _get_publish_agent,
    _serialize_publish_messages,
    get_or_create_publish_conversation,
    is_terminal_stream_end,
    require_publish_project_open,
)

_log = logging.getLogger("agents_universe.a2a")

router = APIRouter()

# Poll cadence/timeout while waiting for the turn's conversation_runs row:
# run_turn inserts it right after persisting the user message, so the row
# normally lands in milliseconds; the bound keeps a kernel that dies before
# create_run from stalling the first stream frame forever.
_RUN_ROW_TIMEOUT = 10.0
_RUN_ROW_POLL = 0.05

# Default/maximum history returned with a task (historyLength semantics:
# 0 → omit, unset → default, >0 → capped).
_HISTORY_DEFAULT = 50
_HISTORY_MAX = 500

_TASK_STATE_FROM_RUN: dict[str, str] = {
    "running": "TASK_STATE_WORKING",
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "interrupted": "TASK_STATE_CANCELED",
}
# Keyed by normalize_state's output (the legacy lowercase form), so both
# "failed" and "TASK_STATE_FAILED" client filters resolve identically.
_RUN_FROM_STATE: dict[str, str] = {
    "working": "running",
    "completed": "completed",
    "failed": "failed",
    "canceled": "interrupted",
}


# ── Agent Card (public) ─────────────────────────────────────────────────────


@router.get("/api/p/{publish_id}/agent-card.json")
@router.get("/api/p/{publish_id}/.well-known/agent-card.json")
@router.get("/api/p/{publish_id}/.well-known/agent.json")
async def get_agent_card(publish_id: str, db=Depends(get_db)):
    """Agent Card for one publish (v1.0 path + both well-known aliases).

    404 for a missing or API-disabled publish, so a disabled agent is
    indistinguishable from a nonexistent one (same rule as the embedded
    page). A private project cuts the card off too — discovery must not
    leak that the publish exists when its resources are locked down.
    """
    from api.models.publish import AgentPublish

    result = await db.execute(
        select(AgentPublish).where(
            AgentPublish.publish_id == publish_id,
            AgentPublish.api_enabled == True,  # noqa: E712
        )
    )
    publish = result.scalar_one_or_none()
    if publish is None:
        raise api_error(404, "PUBLISH_NOT_FOUND", "Publish not found")
    await require_publish_project_open(db, publish, None)
    agent = await _get_publish_agent(db, publish)
    card = build_agent_card(publish, agent)
    body = json_dumps(card, ensure_ascii=False)
    etag = '"' + hashlib.sha256(body.encode("utf-8")).hexdigest()[:32] + '"'
    return JSONResponse(
        content=card,
        headers={
            "Cache-Control": "public, max-age=300",
            "ETag": etag,
        },
    )


# ── JSON-RPC endpoint ───────────────────────────────────────────────────────


@router.post("/api/p/{publish_id}/a2a")
async def a2a_rpc(publish_id: str, request: Request, db=Depends(get_db)):
    """JSON-RPC 2.0 endpoint (API-key auth); SSE for the streaming method.

    Auth and resource failures stay HTTP-level (401/403/404/409/429 — the
    spec allows HTTP status codes for auth and system errors); protocol
    failures answer HTTP 200 with a JSON-RPC error envelope.
    """
    from api.routers.publish import _authorize_publish_key

    publish = await _authorize_publish_key(request, db, publish_id)

    try:
        body = await request.json()
    except Exception:
        return _rpc_response(rpc_error(None, PARSE_ERROR, "Invalid JSON payload"))
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" \
            or not isinstance(body.get("method"), str):
        request_id = body.get("id") if isinstance(body, dict) else None
        return _rpc_response(rpc_error(request_id, INVALID_REQUEST, "Invalid Request"))
    request_id = body.get("id")
    if not is_supported_version(request.headers.get("a2a-version")):
        return _rpc_response(rpc_error(
            request_id, VERSION_NOT_SUPPORTED, "A2A protocol version is not supported",
            reason="VERSION_NOT_SUPPORTED",
            version=request.headers.get("a2a-version"),
        ))

    method = body["method"]
    op, dialect, refused = resolve_method(method)
    if refused is not None:
        code, message = refused
        return _rpc_response(rpc_error(
            request_id, code, message,
            reason="UNSUPPORTED_OPERATION" if code == -32004
            else "PUSH_NOTIFICATION_NOT_SUPPORTED",
            method=method,
        ))
    if op is None:
        return _rpc_response(rpc_error(
            request_id, METHOD_NOT_FOUND, "Method not found",
            reason="METHOD_NOT_FOUND", method=method,
        ))

    params = body.get("params") or {}
    try:
        if op == "send":
            return await _handle_send(db, publish, request, request_id, params, dialect)
        if op == "stream":
            return await _handle_stream(db, publish, request, request_id, params, dialect)
        if op == "get":
            return await _handle_get(db, publish, request_id, params, dialect)
        if op == "list":
            return await _handle_list(db, publish, request_id, params, dialect)
        if op == "cancel":
            return await _handle_cancel(db, publish, request_id, params, dialect)
        # subscribe: no live fan-out — one SSE consumer owns the run's queue.
        return _rpc_response(rpc_error(
            request_id, UNSUPPORTED_OPERATION, "SubscribeToTask is not supported",
            reason="UNSUPPORTED_OPERATION", method=method,
        ))
    except RpcInvalidParams as exc:
        return _rpc_response(rpc_error(
            request_id, INVALID_PARAMS, exc.message,
            reason=exc.reason, **exc.metadata,
        ))
    except RpcTaskNotFound as exc:
        return _rpc_response(rpc_error(
            request_id, -32001, "Task not found",
            reason="TASK_NOT_FOUND", taskId=exc.task_id,
        ))
    except RpcTaskNotCancelable as exc:
        return _rpc_response(rpc_error(
            request_id, -32002, "Task is not in a cancelable state",
            reason="TASK_NOT_CANCELABLE", taskId=exc.task_id,
        ))


def _rpc_response(payload: dict) -> JSONResponse:
    # HTTP 200 for protocol-level outcomes: the JSON-RPC envelope carries
    # the outcome, and a non-200 would hide the error object from clients
    # that only parse the body on 200.
    return JSONResponse(content=payload, status_code=200)


# ── Shared run plumbing (mirrors routers/publish.publish_stream) ────────────


async def _resolve_conversation(db, publish, inbound) -> str:
    """Pick the conversation for this message: task → context → default thread.

    An emitted ``contextId`` IS a conversation id; a client-generated one
    (first message, or a thread name the client invented) falls through to
    the thread namespace so multi-thread callers can partition history
    without ever having seen a server id.
    """
    from api.models.conversation import Conversation

    if inbound.task_id:
        _run, conv = await _load_run_scoped(db, publish, inbound.task_id)
        return str(conv.conversation_id)
    if inbound.context_id:
        conv = (await db.execute(
            select(Conversation).where(Conversation.conversation_id == inbound.context_id)
        )).scalar_one_or_none()
        if (conv is not None and conv.publish_id == str(publish.publish_id)
                and conv.source == "publish"):
            return str(conv.conversation_id)
        return await get_or_create_publish_conversation(
            db, publish,
            thread_id=inbound.context_id,
            title=f"发布会话: {publish.agent_slug}/{inbound.context_id}",
        )
    return await get_or_create_publish_conversation(
        db, publish,
        thread_id="default",
        title=f"发布会话: {publish.agent_slug}/default",
    )


async def _load_run_scoped(db, publish, task_id: str):
    """Load (run, conversation) for an A2A task id, publish-scoped.

    A run belonging to another publish raises the same not-found as a
    missing id — the caller must not learn whether someone else's task
    exists (spec 3.3.2 resource-error rule).
    """
    from api.models.conversation import Conversation
    from api.models.conversation_run import ConversationRun

    run = (await db.execute(
        select(ConversationRun).where(ConversationRun.run_id == task_id)
    )).scalar_one_or_none()
    if run is None:
        raise RpcTaskNotFound(task_id)
    conv = (await db.execute(
        select(Conversation).where(Conversation.conversation_id == run.conversation_id)
    )).scalar_one_or_none()
    if conv is None or conv.publish_id != str(publish.publish_id) \
            or conv.source != "publish":
        raise RpcTaskNotFound(task_id)
    return run, conv


async def _begin_run(db, publish, conversation_id: str) -> None:
    """Take the bounded permit + turn claim for one A2A run.

    Any failure before the run task exists must give the permit back —
    a leaked permit permanently shrinks the global cap (same ownership
    rule as publish_stream's pre-task block).
    """
    import api.routers.publish as publish_router
    from api.websocket.manager import manager

    try:
        await asyncio.wait_for(
            publish_router._publish_semaphore.acquire(), timeout=10.0
        )
    except asyncio.TimeoutError:
        raise api_error(429, "PUBLISH_TOO_MANY_RUNS", "Too many concurrent runs")
    try:
        if not await manager.claim_turn(conversation_id):
            raise api_error(
                409, "CONVERSATION_ALREADY_RUNNING",
                "This conversation already has a running turn",
            )
    except BaseException:
        publish_router._publish_semaphore.release()
        raise
    # SSE never opens a WS, so no abort event exists (WS turns get one from
    # connect()). Without it run_turn's abort watcher is never created and
    # cancel is a silent no-op.
    manager.ensure_abort_event(conversation_id)
    manager.reset_abort(conversation_id)


async def _spawn_run(request, publish, conversation_id: str, transport) -> asyncio.Task:
    """Start run_turn as a background task under the publisher's config."""
    import api.routers.publish as publish_router
    from api.services.agent_turn import run_turn  # call-time: patchable by tests

    async def _run():
        try:
            await run_turn(
                conversation_id,
                ws=SimpleNamespace(app=request.app),
                msg={
                    "content": transport_text(transport),
                    "fixed_config_id": publish.model_config_id,
                    "agent_id": publish.agent_slug,
                    # File parts stashed by the handlers — the transports
                    # have no .attachments attribute of their own, so a
                    # getattr here would silently drop every inbound file.
                    "attachments": transport_attachments(transport),
                },
                user_id=publish.owner_id,
                transport=transport,
                interactive=False,
                actor_user_id=publish.owner_id,
            )
        finally:
            if isinstance(transport, CollectingTransport):
                # A crashed run must never leave the JSON waiter hanging.
                transport.finished.set()
            # No release_turn: run_turn's own finally released the claim
            # before its final await — only the permit goes back here.
            publish_router._publish_semaphore.release()

    task = asyncio.create_task(_run())

    def _consume(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            _log.error("a2a run task failed", exc_info=exc)

    task.add_done_callback(_consume)
    return task


def transport_text(transport) -> str:
    """The inbound text stashed on the transport by the handler."""
    return getattr(transport, "inbound_text", "") or ""


def transport_attachments(transport) -> list:
    return getattr(transport, "inbound_attachments", None) or []


def _check_attachments(inbound, conversation_id: str, publish) -> None:
    """Cheap ownership check for media refs (deep validation stays kernel-side)."""
    ref_prefix = f"/api/media/{publish.project_id}/{conversation_id}/"
    for att in inbound.attachments:
        if not att["url"].startswith(ref_prefix):
            raise RpcInvalidParams(
                "Attachment does not belong to this publish thread — "
                "upload it via the publish upload API first",
                reason="ATTACHMENT_MISMATCH",
            )


def _history_limit(raw, default: bool = True) -> int | None:
    """historyLength semantics (spec 3.2.4): 0 → None (omit), unset → default."""
    if raw is None:
        return _HISTORY_DEFAULT if default else None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise RpcInvalidParams("historyLength must be an integer")
    if value < 0:
        raise RpcInvalidParams("historyLength must be >= 0")
    if value == 0:
        return None
    return min(value, _HISTORY_MAX)


async def _build_history(db, conversation_id: str, limit: int | None, dialect: str,
                         context_id: str) -> list[dict] | None:
    if limit is None:
        return None
    messages = await _serialize_publish_messages(db, None, conversation_id, limit=limit)
    return [
        out_message(m["message_id"], m["role"], m["content"], dialect,
                    context_id=context_id)
        for m in messages
    ]


async def _find_run_id(db, conversation_id: str, since, task: asyncio.Task) -> str | None:
    """Resolve the turn's run row id, waiting briefly for create_run.

    Polls until the row lands, the run task ends (a kernel that never
    inserted one), or the bound expires — never blocks the stream forever.
    """
    from api.models.conversation_run import ConversationRun

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _RUN_ROW_TIMEOUT
    while True:
        found = (await db.execute(
            select(ConversationRun.run_id)
            .where(
                ConversationRun.conversation_id == conversation_id,
                ConversationRun.started_at >= since,
            )
            .order_by(ConversationRun.started_at.desc(), ConversationRun.run_id.desc())
            .limit(1)
        )).scalar_one_or_none()
        if found:
            return str(found)
        if task.done() or loop.time() >= deadline:
            return None
        await asyncio.sleep(_RUN_ROW_POLL)


def _collector_outcome(collector: CollectingTransport, dialect: str) -> tuple[str, dict | None]:
    """Map a finished blocking run to (state, optional status message)."""
    if collector.error is not None:
        text = collector.error.get("message") or "Agent execution failed"
        return "TASK_STATE_FAILED", out_message(
            str(uuid.uuid4()), "assistant", text, dialect)
    end = collector.stream_end
    if end is None:
        return "TASK_STATE_FAILED", out_message(
            str(uuid.uuid4()), "assistant", "Agent execution failed", dialect)
    if end.get("stop_reason") in ("aborted", "interrupted"):
        return "TASK_STATE_CANCELED", None
    return "TASK_STATE_COMPLETED", None


# ── op: send (blocking) ─────────────────────────────────────────────────────


async def _handle_send(db, publish, request, request_id, params, dialect):
    inbound = parse_inbound_message(params)
    # Validate everything that can fail BEFORE _begin_run takes the permit —
    # a raise after the claim would leak the semaphore slot and the turn.
    configuration = params.get("configuration") if isinstance(params.get("configuration"), dict) else {}
    history_limit = _history_limit((configuration or {}).get("historyLength"))
    conversation_id = await _resolve_conversation(db, publish, inbound)
    _check_attachments(inbound, conversation_id, publish)
    await _begin_run(db, publish, conversation_id)

    collector = CollectingTransport()
    collector.inbound_text = inbound.text
    collector.inbound_attachments = inbound.attachments
    started = now_utc()
    task = await _spawn_run(request, publish, conversation_id, collector)

    try:
        await collector.finished.wait()
    except BaseException:
        # Client disconnect must stop the run too, or it keeps burning the
        # publisher's model quota for a reply nobody will read.
        from api.websocket.manager import manager
        manager.signal_abort(conversation_id, reason="a2a_send_client_disconnect")
        task.cancel()
        raise

    run_id = await _find_run_id(db, conversation_id, started, task) or str(uuid.uuid4())
    state, status_message = _collector_outcome(collector, dialect)
    artifact = artifact_from_collector(collector, dialect)
    history = await _build_history(db, conversation_id, history_limit, dialect,
                                   context_id=conversation_id)
    task_obj = out_task(
        task_id=run_id,
        context_id=conversation_id,
        state=state,
        dialect=dialect,
        status_message=status_message,
        artifacts=[artifact] if artifact else None,
        history=history,
    )
    return _rpc_response(rpc_result(request_id, send_result(task_obj, dialect)))


# ── op: stream (SSE) ────────────────────────────────────────────────────────


async def _handle_stream(db, publish, request, request_id, params, dialect):
    inbound = parse_inbound_message(params)
    conversation_id = await _resolve_conversation(db, publish, inbound)
    _check_attachments(inbound, conversation_id, publish)
    await _begin_run(db, publish, conversation_id)

    stream = SSEStream()
    stream.inbound_text = inbound.text
    stream.inbound_attachments = inbound.attachments
    started = now_utc()
    # Task first: the run row poll below must not hold the permit without
    # a live owner that would release it if the poll itself fails.
    task = await _spawn_run(request, publish, conversation_id, stream)

    run_id = await _find_run_id(db, conversation_id, started, task) or str(uuid.uuid4())
    return StreamingResponse(
        _drain_a2a_stream(stream, task, request_id, dialect, run_id, conversation_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _a2a_frame(request_id: Any, result: dict) -> str:
    return f"data: {json_dumps(rpc_result(request_id, result), ensure_ascii=False)}\n\n"


def _convert_stream_event(
    evt: dict, dialect: str, task_id: str, context_id: str, artifact_id: str,
) -> tuple[dict | None, bool]:
    """Map one kernel event to (A2A stream result, is_terminal)."""
    etype = evt.get("type")
    if etype == "stream_delta" and not evt.get("task_id"):
        delta = evt.get("delta") or ""
        if not delta:
            return None, False
        artifact = {"artifactId": artifact_id,
                    "parts": [out_text_part(delta, dialect)]}
        return artifact_update_event(
            task_id=task_id, context_id=context_id, artifact=artifact,
            dialect=dialect, append=True,
        ), False
    if is_terminal_stream_end(evt):
        if evt.get("stop_reason") in ("aborted", "interrupted"):
            state = "TASK_STATE_CANCELED"
        else:
            state = "TASK_STATE_COMPLETED"
        return status_update_event(
            task_id=task_id, context_id=context_id, state=state,
            dialect=dialect, final=True,
        ), True
    if etype == "error" and evt.get("terminal"):
        status_message = out_message(
            str(uuid.uuid4()), "assistant",
            evt.get("message") or "Agent execution failed", dialect,
        )
        return status_update_event(
            task_id=task_id, context_id=context_id, state="TASK_STATE_FAILED",
            dialect=dialect, final=True, status_message=status_message,
        ), True
    # thinking/tool/subtask frames have no A2A counterpart (v1 scope) and
    # non-terminal errors are informational — all skipped.
    return None, False


async def _drain_a2a_stream(
    stream: SSEStream, task: asyncio.Task, request_id: Any,
    dialect: str, task_id: str, context_id: str,
):
    """Yield A2A SSE frames until the turn's terminal event, then close."""
    from api.websocket.manager import manager

    artifact_id = str(uuid.uuid4())
    saw_terminal = False
    try:
        # Stream MUST begin with the Task object (spec 3.1.2).
        first = out_task(task_id=task_id, context_id=context_id,
                         state="TASK_STATE_WORKING", dialect=dialect)
        yield _a2a_frame(request_id, send_result(first, dialect))
        while True:
            try:
                evt = await asyncio.wait_for(stream.queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if task.done():
                    break
                continue
            result, terminal = _convert_stream_event(
                evt, dialect, task_id, context_id, artifact_id)
            if result is not None:
                yield _a2a_frame(request_id, result)
            if terminal:
                saw_terminal = True
                break
        if not saw_terminal:
            # task.done() can fire while the terminal frame is still sitting
            # in the queue — drain what landed before deciding the turn has
            # no terminal (nothing may be emitted AFTER a terminal frame).
            while not stream.queue.empty():
                try:
                    evt = stream.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                result, terminal = _convert_stream_event(
                    evt, dialect, task_id, context_id, artifact_id)
                if result is not None:
                    yield _a2a_frame(request_id, result)
                if terminal:
                    saw_terminal = True
                    break
        if not saw_terminal:
            # The run ended without a terminal frame (crash before the
            # kernel could emit one) — close the stream with a status the
            # client can act on instead of silence. (task.exception() also
            # marks the exception retrieved.)
            if task.cancelled():
                state, msg = "TASK_STATE_CANCELED", None
            else:
                state = "TASK_STATE_FAILED"
                msg = out_message(str(uuid.uuid4()), "assistant",
                                  "Agent execution failed", dialect)
                if task.done() and task.exception() is None:
                    # Normal end we simply failed to see a terminal frame for.
                    state, msg = "TASK_STATE_FAILED", out_message(
                        str(uuid.uuid4()), "assistant",
                        "Agent execution ended without a result", dialect)
            yield _a2a_frame(request_id, status_update_event(
                task_id=task_id, context_id=context_id, state=state,
                dialect=dialect, final=True, status_message=msg,
            ))
    except BaseException:
        # Client disconnect reaches the generator as CancelledError at an
        # await (ASGI cancelling the response task) or GeneratorExit at the
        # yield (framework closing the suspended generator). Stop the run
        # either way, or it keeps burning quota for a reader that is gone.
        manager.signal_abort(context_id, reason="a2a_sse_client_disconnect")
        task.cancel()
        raise


# ── op: get ─────────────────────────────────────────────────────────────────


async def _handle_get(db, publish, request_id, params, dialect):
    if not isinstance(params, dict) or not params.get("id"):
        raise RpcInvalidParams("params.id is required")
    run, conv = await _load_run_scoped(db, publish, str(params["id"]))
    state = _TASK_STATE_FROM_RUN.get(run.status, "TASK_STATE_SUBMITTED")

    artifacts = None
    if run.status != "running":
        msg = await _assistant_reply_of_run(db, str(conv.conversation_id), run)
        if msg is not None:
            artifact = artifact_from_message(msg, dialect)
            artifacts = [artifact] if artifact else None

    history_limit = _history_limit(params.get("historyLength"))
    history = await _build_history(db, str(conv.conversation_id), history_limit,
                                   dialect, context_id=str(conv.conversation_id))
    task_obj = out_task(
        task_id=str(run.run_id),
        context_id=str(conv.conversation_id),
        state=state,
        dialect=dialect,
        artifacts=artifacts,
        history=history,
        status_timestamp=run.ended_at or run.started_at,
    )
    return _rpc_response(rpc_result(request_id, task_obj))


async def _assistant_reply_of_run(db, conversation_id: str, run):
    """The assistant Message produced by *run* (precise when possible).

    Prefers the first assistant reply after the run's user message —
    a window by timestamp alone could bleed into the next turn's reply.
    """
    from api.models.conversation import Message as DbMessage

    if run.user_message_id:
        user_msg = (await db.execute(
            select(DbMessage).where(DbMessage.message_id == run.user_message_id)
        )).scalar_one_or_none()
        if user_msg is not None:
            return (await db.execute(
                select(DbMessage)
                .where(
                    DbMessage.conversation_id == conversation_id,
                    DbMessage.role == "assistant",
                    DbMessage.sequence_num > user_msg.sequence_num,
                )
                .order_by(DbMessage.sequence_num.asc())
                .limit(1)
            )).scalar_one_or_none()
    # Fallback (legacy runs without a user_message_id): first assistant
    # message at/after the run started.
    return (await db.execute(
        select(DbMessage)
        .where(
            DbMessage.conversation_id == conversation_id,
            DbMessage.role == "assistant",
            DbMessage.created_at >= run.started_at,
        )
        .order_by(DbMessage.created_at.asc(), DbMessage.sequence_num.asc())
        .limit(1)
    )).scalar_one_or_none()


# ── op: list ────────────────────────────────────────────────────────────────


async def _handle_list(db, publish, request_id, params, dialect):
    if not isinstance(params, dict):
        params = {}

    try:
        page_size = int(params.get("pageSize") or 50)
    except (TypeError, ValueError):
        raise RpcInvalidParams("pageSize must be an integer")
    page_size = max(1, min(page_size, 100))
    page_token = params.get("pageToken") or ""
    if page_token:
        try:
            offset = int(page_token)
            if offset < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise RpcInvalidParams("pageToken must be a non-negative integer cursor")
    else:
        offset = 0

    from api.models.conversation import Conversation
    from api.models.conversation_run import ConversationRun

    filters = [
        Conversation.publish_id == str(publish.publish_id),
        Conversation.source == "publish",
    ]
    if params.get("contextId"):
        filters.append(Conversation.conversation_id == str(params["contextId"]))
    if params.get("status") is not None:
        normalized = normalize_state(str(params["status"]))
        if normalized is None:
            # Unrecognized state value: the spec's REST binding answers with
            # a validation error — mirror it.
            raise RpcInvalidParams(
                f"Invalid status value '{params['status']}'",
                reason="INVALID_STATUS",
            )
        run_status = _RUN_FROM_STATE.get(normalized)
        if run_status is None:
            # Legal state our runs never occupy (submitted / input-required /
            # auth-required / rejected) → an empty page, not an error.
            return _rpc_response(rpc_result(request_id, {
                "tasks": [], "nextPageToken": "",
            }))
        filters.append(ConversationRun.status == run_status)

    base = (
        select(ConversationRun)
        .join(Conversation, ConversationRun.conversation_id == Conversation.conversation_id)
        .where(*filters)
    )
    total = (await db.execute(
        select(func.count()).select_from(
            ConversationRun.__table__.join(
                Conversation.__table__,
                ConversationRun.conversation_id == Conversation.conversation_id,
            )
        ).where(*filters)
    )).scalar_one() or 0

    result = await db.execute(
        base.order_by(ConversationRun.started_at.desc(), ConversationRun.run_id.desc())
        .offset(offset).limit(page_size)
    )
    runs = result.scalars().all()

    include_artifacts = bool(params.get("includeArtifacts"))
    history_limit = _history_limit(params.get("historyLength"))
    tasks = []
    for run in runs:
        conv_id = str(run.conversation_id)
        artifacts = None
        if include_artifacts and run.status != "running":
            msg = await _assistant_reply_of_run(db, conv_id, run)
            if msg is not None:
                artifact = artifact_from_message(msg, dialect)
                artifacts = [artifact] if artifact else None
        history = await _build_history(db, conv_id, history_limit, dialect,
                                       context_id=conv_id)
        tasks.append(out_task(
            task_id=str(run.run_id),
            context_id=conv_id,
            state=_TASK_STATE_FROM_RUN.get(run.status, "TASK_STATE_SUBMITTED"),
            dialect=dialect,
            artifacts=artifacts,
            history=history,
            status_timestamp=run.ended_at or run.started_at,
        ))
    next_offset = offset + len(runs)
    next_token = str(next_offset) if next_offset < total else ""
    return _rpc_response(rpc_result(request_id, {
        "tasks": tasks,
        "nextPageToken": next_token,
    }))


# ── op: cancel ──────────────────────────────────────────────────────────────


async def _handle_cancel(db, publish, request_id, params, dialect):
    if not isinstance(params, dict) or not params.get("id"):
        raise RpcInvalidParams("params.id is required")
    run, conv = await _load_run_scoped(db, publish, str(params["id"]))
    if run.status != "running":
        raise RpcTaskNotCancelable(str(params["id"]))

    from api.models.conversation_run import ConversationRun
    from api.websocket.manager import manager

    manager.signal_abort(str(conv.conversation_id), reason="a2a_cancel")
    # Best effort: give the kernel a moment to unwind into its terminal
    # transition; if it is still working after the bound, report WORKING
    # (the client's own stream, if any, will deliver the final state).
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while loop.time() < deadline:
        await asyncio.sleep(0.05)
        # populate_existing: the request session already loaded this run in
        # _load_run_scoped, and the identity map would otherwise hand back
        # the stale "running" state written before the abort landed.
        fresh = (await db.execute(
            select(ConversationRun)
            .where(ConversationRun.run_id == run.run_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if fresh is not None and fresh.status != "running":
            run = fresh
            break
    state = _TASK_STATE_FROM_RUN.get(run.status, "TASK_STATE_WORKING")
    task_obj = out_task(
        task_id=str(run.run_id),
        context_id=str(conv.conversation_id),
        state=state,
        dialect=dialect,
        status_timestamp=run.ended_at or run.started_at,
    )
    return _rpc_response(rpc_result(request_id, task_obj))
