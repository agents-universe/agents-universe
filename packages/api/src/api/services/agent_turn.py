"""Agent turn execution — the shared, transport-agnostic core.

``run_turn`` runs one agent turn (credential loading, context building,
``agent.run()`` + event persistence) and forwards session events to a
*transport*. The WebSocket handler calls it with the WS manager as transport
(broadcast to the live socket, tolerant of a dead connection); the published-
agent SSE path will call it with an SSE event stream as transport.

The extracted turn replaces the old inline body of ``_handle_message``; the
caller owns the conversation-lookup and access gate that used to precede it
(nothing here touches auth — the handler's per-turn checks stay put).

Signature notes:

- ``ws`` is kept positional (third arg) so the existing tests that drive
  ``_handle_message(conversation_id, _ws(), msg, "test-user")`` pass
  unchanged. It is only used for ``ws.app.state`` (process registries) and as
  a last-resort send target when the transport has no live connection.
- ``transport`` is an object with ``send(conversation_id, data) -> bool``
  (the manager doubles as one) or None for the plain WS path.
- ``interactive`` gates human-interaction tools: a headless published run
  must degrade to a readable error instead of blocking on a prompt.
- ``actor_user_id`` is the user whose per-conversation history is read and
  written on this turn. It differs from ``user_id`` only on the SSO published
  page path, where the viewer owns the conversation but the run executes as
  the publisher (credentials + ownership). Defaults to ``user_id``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid as _uuid_mod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TYPE_CHECKING

from ..logging_setup import correlation_ctx_var, request_id_var
from ..websocket import manager as _manager_mod  # module — for _SEND_TIMEOUT_S
from ..websocket.manager import manager

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    # api.services.delegation imports run_turn from this module; the annotation
    # below is a string (PEP 563), so a runtime import would only create a cycle.
    from .delegation import DelegationContext

_log = logging.getLogger("agents_universe.ws")

# Reserved config_id for the composer's "auto" option: routes each turn by
# task complexity across the user's tiered model configs. Resolved below to a
# real config_id before provider_override, so the literal never reaches
# agent.run().
_AUTO_CONFIG_ID = "auto"

# Strong references for fire-and-forget background tasks — the event loop
# keeps only weak references, so an unreferenced task can be garbage
# collected mid-await. The set self-cleans on completion.
_background_tasks: set[asyncio.Task] = set()

# Seconds of event silence before the heartbeat re-sends the current phase as
# a turn_status frame. Module constant so tests can shrink it.
_HEARTBEAT_S = 5.0

# Persisted thinking cap: keep the head (framing) and the tail (conclusion),
# mirroring DelegationTransport._SUMMARY_LIMIT's head+tail rationale.
_THINKING_MAX_CHARS = 20_000
_THINKING_HEAD = 12_000
_THINKING_TAIL = 8_000


def _cap_thinking(text: str) -> str | None:
    """Cap a turn's accumulated thinking before it hits the messages row."""
    if not text:
        return None
    if len(text) <= _THINKING_MAX_CHARS:
        return text
    return text[:_THINKING_HEAD] + "\n…\n" + text[-_THINKING_TAIL:]


def _spawn_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _log_unexpected(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            _log.error("Background task failed: %s", exc, exc_info=exc)

    task.add_done_callback(_log_unexpected)
    task.add_done_callback(_background_tasks.discard)
    return task


class Transport:
    """Minimal send contract for forwarding session events to a client.

    ``send`` must return True when the event was delivered, False when no
    live connection exists (or delivery failed) — the turn persists events to
    the DB either way.
    """

    async def send(self, conversation_id: str, data: dict) -> bool:
        raise NotImplementedError


# The ConnectionManager already satisfies the send contract; a small adapter
# keeps the turn code transport-agnostic without touching manager internals.
class _ManagerTransport(Transport):
    def __init__(self, ws: Any) -> None:
        self._ws = ws
        # Latched after the fallback socket itself times out: manager.send
        # returning False includes "just evicted as half-open" — retrying THAT
        # socket unbounded would re-create the stall this timeout exists to
        # prevent (one bounded probe per event for the rest of the turn).
        self._fallback_dead = False

    async def send(self, conversation_id: str, data: dict) -> bool:
        delivered = await manager.send(conversation_id, data)
        # manager.send multicasts to every live connection (delivered ==
        # at least one tab received it). Only when NO socket is connected
        # (the test path drives _handle_message with no socket) fall back to
        # the raw socket like the old _send_turn_error did so errors are not
        # silently lost on the last-resort path.
        if not delivered:
            if self._fallback_dead:
                return False
            # A socket that already completed its close handshake cannot be
            # written to — skip the doomed send entirely and latch the
            # fallback so the rest of the turn stops probing it.
            state = getattr(self._ws, "application_state", None)
            if getattr(state, "name", None) == "DISCONNECTED":
                self._fallback_dead = True
                return False
            try:
                # Task-own the coroutine from creation: a bare coroutine
                # handed to wait_for can be created and dropped un-awaited
                # when anything between creation and the await raises; a
                # Task is always driven or cancelled, never orphaned. The
                # timeout constant is read off the MODULE — it is not an
                # attribute of the manager instance (that lookup used to
                # raise AttributeError here, orphaning the coroutine above
                # and silently dropping every fallback event).
                send_task = asyncio.create_task(self._ws.send_json(data))
                try:
                    await asyncio.wait_for(
                        send_task, timeout=_manager_mod._SEND_TIMEOUT_S
                    )
                finally:
                    # An outer cancellation (turn teardown) does not cancel
                    # the inner task in the pre-first-suspend window — take
                    # it down so the frame isn't sent after the turn died.
                    if not send_task.done():
                        send_task.cancel()
                return True
            except asyncio.TimeoutError:
                self._fallback_dead = True
                _log.warning(
                    "Transport fallback send timed out for %s — disabling fallback",
                    conversation_id,
                )
                return False
            except Exception:
                return False
        return True


async def _send_turn_error(transport: Transport | None, conversation_id: str, data: dict) -> None:
    """Send a turn-level error to the CURRENT connection for this conversation.

    Early validation errors are emitted before the agent turn starts. If the
    user disconnected and reconnected meanwhile, the socket that received the
    message is dead and the error would be lost — the UI on the new connection
    would stay "processing" forever. The transport targets the live connection
    (or returns False when nobody is connected).

    ``terminal: True`` tells the client this error ENDED the turn (no
    stream_end follows — the claim was released without starting), so it may
    wind down streaming state. Handlers-side errors (stale prompt_id, no
    active session, access rechecks) leave the turn running and must NOT
    carry the flag, nor must mid-turn failures, which pair with a
    ``stream_message_id`` and their own stream_end.
    """
    if transport is None:
        return
    await transport.send(conversation_id, {**data, "terminal": True})


async def run_turn(
    conversation_id: str,
    ws: Any,
    msg: dict,
    user_id: str,
    *,
    transport: Transport | None = None,
    interactive: bool = True,
    actor_user_id: str | None = None,
    delegation: DelegationContext | None = None,
) -> None:
    """Run the agent for the incoming user message and stream events back."""
    from api.config import get_settings
    from api.database import AsyncSessionLocal
    from agent_core.agent import Agent, AgentConfig
    from agent_core.compressor import estimate_history_tokens
    from agent_core.knowledge.loader import load_project_context
    from agent_core.model_routing import cheapest_tier, resolve_tier_config
    from agent_core.session import ConversationSession
    from agent_core.skills.registry import SkillRegistry
    from agent_core.tools.base import ToolContext
    from sqlalchemy import select
    from api.models.conversation import Conversation, Message as DbMessage
    from api.models.project import Project

    # Plain WS path (no explicit transport): resolve the manager adapter now
    # so every downstream push is transport-agnostic. The adapter broadcasts
    # to the live socket and tolerates a dropped connection.
    if transport is None:
        transport = _ManagerTransport(ws)

    settings = get_settings()

    # The turn's owner: owns the conversation row and (on the SSO published
    # path) the session history. Defaults to the caller — the WS path.
    turn_user_id = actor_user_id or user_id

    # Uploads made before this moment are this turn's consumed attachments and
    # are released on exit; uploads arriving DURING the turn (user attaches a
    # file while the agent runs) must survive for the next send.
    turn_started = time.time()

    # False until manager.register_session runs — a failure before that point
    # leaves the claim-window buffer belonging to a dead turn (see finally).
    session_registered = False

    # True once this turn's user message row landed. The finally's
    # drop_uploads is gated on it: a turn that failed BEFORE consuming the
    # message's uploads ("No model configured", attachment validation error)
    # must leave those bytes for the composer's retry — the client keeps
    # failed-send attachments and re-sending found nothing ("Attachment
    # expired") once the teardown wiped them.
    _user_msg_persisted = False

    # Declared before the try so the finally safety net can read them on ANY
    # exit path, including early returns that never reached their assignments.
    # _terminal_status records the classification of a terminal stream_end as
    # soon as it is made — the safety net then retries THAT status instead of
    # mislabeling a completed/failed turn as interrupted.
    session: Any = None
    run_id: str = ""
    _terminal_status: str | None = None
    _terminal_error: str | None = None
    _terminal_tokens: int | None = None
    # Final assistant Message row persisted this turn (set by forward_events
    # at stream_end). The turn-end write parks this turn's token delta on that
    # row; None when nothing landed in history (the turn died before output).
    _final_msg_id: str | None = None

    # A nested turn is a delegated agent running INSIDE the top-level turn of
    # the same conversation. The conversation's turn claim, its registered
    # session, its task rows and its run record all belong to that top-level
    # turn, so every code path below that would touch them is guarded by this
    # flag (see the G-numbered comments).
    nested = delegation is not None

    req_token = request_id_var.set(str(_uuid_mod.uuid4())[:8])
    ctx_token = correlation_ctx_var.set({
        "conversation_id": conversation_id,
        "user_id": user_id,
    })

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Conversation, Project)
                .join(Project, Project.project_id == Conversation.project_id)
                .where(
                    Conversation.conversation_id == conversation_id,
                    Conversation.user_id == turn_user_id,
                    Conversation.status == "active",
                    Project.is_active == True,  # noqa: E712
                )
            )
            row = result.first()
            if not row:
                await _send_turn_error(transport, conversation_id, {"type": "error", "code": "CONVERSATION_NOT_FOUND", "message": "Conversation not found"})
                return
            conv, project = row
            # Snapshot the ledger the turn started from. mcp_sync may commit
            # or roll back this same session later, and a rollback expires
            # every ORM instance — reading conv.tokens_used at turn end would
            # then raise MissingGreenlet under the async driver.
            conv_tokens_at_start = conv.tokens_used
            # Snapshot too: later commits (mcp_sync, persists) expire the
            # instance; the channel-history injection below reads it far on.
            conv_source = conv.source

            # Headless callers (scheduled fires, the published SSE endpoint)
            # reach this kernel without the REST/WS authorization gate. A user
            # removed from a private project must not keep running turns with
            # its workspace and project secrets just because their old
            # conversation row still matches.
            from api.dependencies.auth import has_project_access
            if not await has_project_access(db, project, turn_user_id):
                await _send_turn_error(
                    transport,
                    conversation_id,
                    {"type": "error", "code": "PROJECT_PRIVATE", "message": "Project access denied"},
                )
                return

            project_id = str(conv.project_id)
            correlation_ctx_var.set({
                "conversation_id": conversation_id,
                "project_id": project_id,
                "user_id": user_id,
            })

            # The conversation's default agent (Conversation.agent_id -> slug).
            # An @-mention turn runs a different agent while the default stays
            # unchanged - the delta drives the history annotation and the
            # system note below.
            conv_default_agent_slug: str | None = None
            if conv.agent_id:
                from api.models.agent import Agent as AgentModel
                _da = await db.execute(
                    select(AgentModel.slug).where(AgentModel.agent_id == conv.agent_id)
                )
                conv_default_agent_slug = _da.scalar_one_or_none()

            _settings = get_settings()
            _ssl_verify = _settings.llm_ssl_verify

            # Load model configs for this user. Published runs pin the
            # publisher's config (fixed_config_id) — auto routing is disabled
            # for them.
            from api.services.model_credentials import load_model_credentials
            credentials, tier_models, tier_map, pinned_config = await load_model_credentials(
                db, user_id, fixed_config_id=msg.get("fixed_config_id"), ssl_verify=_ssl_verify
            )

            if not tier_models:
                await _send_turn_error(transport, conversation_id, {
                    "type": "error",
                    "code": "MODEL_NOT_CONFIGURED",
                    "message": "No model configured. Go to Settings → AI Models to add a provider and model.",
                })
                return

            # Defaults may fall back, but an explicit selection must never run
            # under a different model than the one shown in the UI.
            # Client-supplied config ids are dict keys below: a JSON object or
            # array would raise TypeError and kill the turn. Anything but a
            # string is treated as "no explicit selection".
            _raw_config_id = msg.get("config_id") or msg.get("provider")
            config_id_override = _raw_config_id if isinstance(_raw_config_id, str) else None
            is_auto = config_id_override == _AUTO_CONFIG_ID
            auto_classification: str | None = None
            target_config: str | None = None
            if pinned_config in ("MODEL_AZURE_BASE_URL_REQUIRED", "MODEL_CONFIG_UNAVAILABLE"):
                # A published run's pinned model config is unusable — fail
                # with the concrete reason instead of silently running a
                # different model than the publisher bound.
                await _send_turn_error(transport, conversation_id, {
                    "type": "error",
                    "code": pinned_config,
                    "message": (
                        "The selected Azure OpenAI model requires an endpoint. Configure its Base URL in Settings → AI Models."
                        if pinned_config == "MODEL_AZURE_BASE_URL_REQUIRED"
                        else "The selected model has no usable API key. Configure its API key in Settings → AI Models."
                    ),
                })
                return
            if pinned_config is not None:
                # Pin wins over any client hint: the published run always
                # executes under the publisher's bound model.
                target_config = pinned_config
            elif is_auto:
                # Pre-classify with the cheapest tiered model, then route to
                # the config serving that complexity. Any failure degrades to
                # the default selection — auto is never a hard error.
                if tier_map:
                    cheap_cfg = cheapest_tier(tier_map)
                    if cheap_cfg:
                        from api.services.complexity import classify_complexity
                        try:
                            auto_classification = await classify_complexity(
                                db, conversation_id, msg.get("content", ""),
                                credentials, tier_models, tier_map[cheap_cfg],
                            )
                        except Exception:
                            _log.warning(
                                "Complexity pre-classification failed for conversation=%s, falling back to default model",
                                conversation_id, exc_info=True,
                            )
                    if auto_classification:
                        target_config = resolve_tier_config(tier_map, auto_classification)
                if not target_config:
                    target_config = next((key for key in tier_models if key in credentials), None)
            elif config_id_override:
                if config_id_override in tier_models and config_id_override in credentials:
                    target_config = config_id_override
                else:
                    await _send_turn_error(transport, conversation_id, {
                        "type": "error",
                        "code": "MODEL_CONFIG_UNAVAILABLE",
                        "message": "The selected model has no usable API key. Configure its API key in Settings → AI Models.",
                    })
                    return
            else:
                target_config = next((key for key in tier_models if key in credentials), None)

            if not target_config:
                await _send_turn_error(transport, conversation_id, {
                    "type": "error",
                    "code": "MODEL_API_KEY_MISSING",
                    "message": "No API key configured. Go to Settings → AI Models and configure an API key first.",
                })
                return
            provider_override = target_config

            # Find project fs_path
            from api.paths import resolve_project_fs_path
            try:
                fs_path = await resolve_project_fs_path(project_id, db)
            except ValueError as e:
                await _send_turn_error(transport, conversation_id, {"type": "error", "code": "PROJECT_NOT_FOUND", "message": str(e)})
                return

            # Load agent config — project workspace shadows the global dir.
            from api.paths import AGENTS_DIR
            from api.services.agent_sync import resolve_agent_definition_path
            agent_id = msg.get("agent_id")
            agent_config_path = None
            if agent_id:
                try:
                    agent_config_path = resolve_agent_definition_path(agent_id, fs_path)
                except ValueError:
                    agent_config_path = None
                if not agent_config_path:
                    await _send_turn_error(transport, conversation_id, {
                        "type": "error",
                        "code": "AGENT_CONFIG_NOT_FOUND",
                        "message": "The selected agent configuration is not available.",
                    })
                    return
            else:
                # Only an omitted agent may use the default definition.
                available = sorted(AGENTS_DIR.glob("*.agent.md"))
                if available:
                    agent_config_path = str(available[0])

            if not agent_config_path:
                await _send_turn_error(transport, conversation_id, {
                    "type": "error",
                    "code": "AGENT_CONFIG_NOT_FOUND",
                    "message": "No agent configuration is available for the requested agent.",
                })
                return
            if not Path(agent_config_path).exists():
                await _send_turn_error(transport, conversation_id, {
                    "type": "error",
                    "code": "AGENT_CONFIG_NOT_FOUND",
                    "message": "Agent configuration file not found.",
                })
                return

            agent_config = AgentConfig.from_file(agent_config_path)

            # Skill registry: process-level global + project overlay so project
            # skills shadow global ones with the same slug.
            base_skill_registry: SkillRegistry = ws.app.state.skill_registry
            skill_registry = base_skill_registry.overlay()
            skill_registry.load_dir(Path(fs_path) / "skills")

            # Workflow registry: same project overlay semantics.
            base_workflow_registry = ws.app.state.workflow_registry
            workflow_registry = base_workflow_registry.overlay()
            workflow_registry.load_dir(Path(fs_path) / "workflows")

            # Use process-level knowledge cache
            knowledge_cache = ws.app.state.knowledge_cache

            # Build tool context
            from api.paths import PACKAGE_ROOT
            _s = get_settings()
            tool_context = ToolContext(
                project_id=project_id,
                project_fs_path=fs_path,
                conversation_id=conversation_id,
                user_id=user_id,
                db_session=None,
                knowledge_cache=knowledge_cache,
                framework_root=str(PACKAGE_ROOT),
                secret_key=_s.secret_key,
                app_base_url=_s.app_base_url,
                app_root_path=_s.app_root_path,
                app=getattr(ws, "app", None),
            )
            tool_context.interactive = interactive
            tool_context.ssl_verify = _ssl_verify
            tool_context.browser_ssl_verify = _settings.browser_ssl_verify
            # Per-agent api_request confirmation opt-out (frontmatter flag).
            tool_context.api_request_no_confirm = agent_config.api_request_no_confirm
            # User attachments live in the in-memory upload store (never on
            # disk) for the duration of this turn — expose it to filesystem
            # tools so read_file can serve full content when the inline
            # preview was truncated or omitted.
            from api.routers.media import get_upload, list_upload_names as _list_upload_names
            tool_context.upload_file_lookup = lambda fname: get_upload(conversation_id, fname)
            tool_context.upload_file_names = lambda: _list_upload_names(conversation_id)
            tool_context.integration_settings = {
                "ATLASSIAN_BASE_URL":   _s.atlassian_base_url,
                "ATLASSIAN_AUTH_TYPE":  _s.atlassian_auth_type,
                "JIRA_BASE_PATH":       _s.atlassian_jira_base_path,
                "CONFLUENCE_BASE_PATH": _s.atlassian_confluence_base_path,
                "GIT_BASE_URL":         _s.git_base_url,
                "GIT_API_BASE_PATH":    _s.git_api_base_path,
                "HTTPS_PROXY":          _s.https_proxy,
                "NO_PROXY":             ",".join(filter(None, [_s.no_proxy, _s.app_no_proxy])),
                "SANDBOX_NETWORK":      _s.sandbox_network,
            }

            # Override system integration settings with per-user base_urls
            # stored on user_tokens (Settings -> Integrations).
            from sqlalchemy import text as _sa_text
            _bu_result = await db.execute(
                _sa_text(
                    "SELECT service_key, base_url FROM user_tokens "
                    "WHERE user_id = :uid AND base_url IS NOT NULL"
                ),
                {"uid": user_id},
            )
            _service_to_setting = {
                "git":         "GIT_BASE_URL",
                "jira":        "ATLASSIAN_BASE_URL",
                "confluence":  "CONFLUENCE_BASE_URL",
            }
            for _row in _bu_result:
                _setting_key = _service_to_setting.get(_row[0])
                if _setting_key and _row[1]:
                    tool_context.integration_settings[_setting_key] = _row[1]

            # Derived keys (auth mode + sub-paths) were seeded from the
            # SYSTEM default — recompute them from the effective URLs after
            # the per-user overrides above, or the tools concatenate a
            # per-user base with the wrong shape (same two-sources rule the
            # REST clients follow; a no-op when nothing was overridden).
            from api.config import sync_derived_integration_settings
            sync_derived_integration_settings(tool_context.integration_settings)

            # Load project knowledge (after agent is known — agent frontmatter may filter)
            from api.paths import FRAMEWORK_KNOWLEDGE_DIR
            project_context = await load_project_context(
                project_id=project_id,
                db_session=db,
                cache=knowledge_cache,
                knowledge_filter=agent_config.knowledge or None,
                knowledge_dir=Path(fs_path) / "knowledge",
                framework_knowledge_dir=FRAMEWORK_KNOWLEDGE_DIR,
                # Rehydrate knowledge_rw loads from this conversation's events —
                # the context is rebuilt every user message, and without this
                # a load would silently expire at the next turn boundary.
                conversation_id=conversation_id,
            )

            # Load conversation history from DB (media_dir enables attachment rehydration).
            # turn_agent_slug lets _load_history mark replies produced by other
            # agents so the @-mentioned agent does not mistake them for its own.
            # Isolated delegated turns start with no history at all — the brief is
            # self-contained and the child can page history via load_conversation_history.
            if nested and settings.agent_delegation_isolated_context:
                history = []
            else:
                history = await _load_history(
                    db, conversation_id, Path(fs_path) / ".tmp" / "media" / conversation_id,
                    turn_agent_slug=agent_config.slug,
                )

            # Load personal memories for this user (scoped to current project)
            personal_memory_ctx = await _load_personal_memories(db, user_id, project_id)

            # Load active task plan for this conversation
            active_plan_ctx = await _load_active_task_plan(db, conversation_id)

            # Active /goal continuation (if any) — a nested turn must not see
            # it: the child could call mark_goal_complete against the parent's
            # goal, and its event would be dropped by the delegation filter
            # anyway (silently "completing" from the model's point of view).
            # Same gating for the self-paced loop block: a child must not
            # re-pace the parent's loop.
            active_goal_ctx = ""
            active_loop_ctx = ""
            if not nested:
                active_goal_ctx = await _load_active_goal(db, conversation_id)
                # The pacing block belongs to engine iterations only (the
                # engine tags its msg with _continuation) — a user's own
                # message between runs must not be told to re-pace the loop.
                if msg.get("_continuation"):
                    active_loop_ctx = await _load_active_loop(db, conversation_id)

            # Scan pending task temp files and append as context
            pending_files_content = await _scan_pending_task_files(
                db, conversation_id, project_id, fs_path
            )

            # Everything above is read-only; release the pool connection now.
            # The turn's next use of this session is the token ledger write at
            # the very end, and a nested turn never persists the user message
            # that would otherwise commit mid-setup — without this, one pool
            # connection stays checked out for the whole agent run. Commit (not
            # rollback): expire_on_commit=False keeps the loaded rows readable.
            await db.commit()

            # Emit context usage
            history_tokens = estimate_history_tokens(history)
            pending_tokens = int(len(pending_files_content.split()) * 1.3) if pending_files_content else 0
            # this used raw ws.send_json — if the client dropped
            # right here (disconnect/reconnect race), send_json raised
            # WebSocketDisconnect inside the turn handler, aborting the turn
            # AFTER the user message was persisted: agent never ran, message
            # lost. Route through the transport like every other push (tolerant
            # of dead connections).
            await _transport_send(transport, conversation_id, {
                "type": "context_usage",
                "static_files": len(project_context.loaded_content),
                "dynamic_files": len(project_context.dynamically_loaded),
                "deferred_files": len(project_context.deferred_entries),
                "overflow_files": len(project_context.overflow_slugs),
                "conversation_history_tokens": history_tokens,
                "pending_task_tokens": pending_tokens,
                "total_budget": agent_config.token_budget,
            })

            content = msg.get("content", "")
            attachments = msg.get("attachments") or []

            # Persist user message immediately so it survives agent crashes.
            # Validation + persistence share the helper used by in-flight
            # injections — same bounds, same row lock, same idempotency.
            if nested:
                # G16: the delegated brief is an instruction from another
                # agent, not something the user said. Persisting it would put
                # words in the user's mouth, let the auto-title pick the
                # conversation's name from it, and take a row lock this turn
                # has no use for. The brief reaches the child as its user
                # message only (llm_user_content below).
                attachment_records = []
            else:
                persist_result, persist_err = await _prepare_and_persist_user_message(
                    db, conversation_id, project_id, fs_path, content, attachments,
                    agent_slug=agent_config.slug,
                )
                if persist_err:
                    await _send_turn_error(
                        transport, conversation_id, {"type": "error", "code": "CONVERSATION_MESSAGE_INVALID", "message": persist_err}
                    )
                    return
                attachment_records = persist_result.attachment_records
                _user_msg_persisted = True

            # Durable run record for background-turn feedback (a reopened
            # session sees status + partial text). Best-effort: tracking must
            # never fail the turn.
            # G2: a nested turn writes no run record — the conversation's
            # latest run drives the reopened-session notice and the partial
            # snapshot, and a delegated child must not shadow the parent's.
            run_id = ""
            if not nested:
                try:
                    from api.services.conversation_runs import create_run
                    run_id = await create_run(conversation_id, str(persist_result.message_id))
                except Exception:
                    _log.warning("create_run failed for %s", conversation_id, exc_info=True)

            # Build session. A nested turn's session carries a prompt sink: it
            # is never registered with the manager, so a question asked by a
            # delegated agent has to register on the top-level session — the
            # only one the WS handler resolves answers through (G3).
            session = ConversationSession(
                conversation_id=conversation_id,
                project_id=project_id,
                user_id=user_id,
                token_budget=conv.token_budget,
                tokens_used=conv.tokens_used,
                prompt_sink=delegation.parent_session if nested else None,
                # Headless runs still get a session (events, injections), but
                # prompt gates must fail fast instead of waiting for an answer
                # no client will ever send.
                interactive=interactive,
            )

            # Register session so conversation_ws can route user_selection_response messages
            # G4: never in nested mode — this would replace the parent's
            # registration (its answers and mid-run messages would be lost).
            if not nested:
                manager.register_session(conversation_id, session)
                session_registered = True
                # Drain messages buffered during the claim window (session not yet
                # registered) into the injection queue — the agent consumes them
                # at its first step boundary.
                for pending in manager.drain_pending_injections(conversation_id):
                    await _enqueue_injected_message(conversation_id, session, pending)
            # Inject session into tool context so tools can call request_user_selection
            tool_context.session = session
            # G1: the context a delegate_agent call reads. The root turn seeds
            # the chain with itself so depth/cycle checks have a starting point
            # and reports/prompts flow through its own session.
            from api.services.delegation import DelegationContext
            from agent_core.delegation import read_delegation_policy
            tool_context.delegation = (
                delegation
                if nested
                else DelegationContext(
                    chain=(agent_config.slug,),
                    parent_session=session,
                    actor_user_id=turn_user_id,
                    policy=read_delegation_policy(agent_config_path),
                )
            )

            agent = Agent(
                config=agent_config,
                credentials=credentials,
                tier_models=tier_models,
                skill_registry=skill_registry,
                tool_context=tool_context,
                project_context=project_context,
                db_session=db,
                pending_task_context=pending_files_content,
                personal_memory_context=personal_memory_ctx,
                active_plan_context=active_plan_ctx,
                active_goal_context=active_goal_ctx,
                active_loop_context=active_loop_ctx,
                workflow_registry=workflow_registry,
                # Plan subtasks route by their estimated_complexity only in
                # auto mode; explicit selections keep the session provider.
                # A pinned published config disables auto routing entirely.
                tier_map=tier_map if (is_auto and pinned_config is None) else None,
            )

            # Tools run concurrently with event persistence, so they need their
            # own SQLAlchemy session rather than sharing the handler session.
            tool_db = AsyncSessionLocal()
            tool_context.db_session = tool_db
            # Parallel plan tasks each get their own session via copy_for_task
            # (shared async sessions corrupt under interleaved executes).
            tool_context.db_session_factory = AsyncSessionLocal
            agent._db = tool_db

            # Lazily sync the project's MCP catalog file into mcp_servers so
            # the integration expert's file writes take effect without a
            # restart; attach then reads the table only.  Sync failures must
            # not block the turn — attach degrades to a warning.
            if any(t == "mcp" or t.startswith("mcp:") for t in agent_config.tools):
                try:
                    from api.services.mcp_sync import sync_mcp_servers_from_file
                    await sync_mcp_servers_from_file(
                        db,
                        project_id,
                        Path(fs_path) / "knowledge" / "integrations" / "mcp-servers.md",
                    )
                except Exception as exc:
                    _log.warning("MCP catalog sync failed: %s", exc, exc_info=True)

            # Attach MCP tools if the agent declares mcp / mcp:<slug> markers.
            if any(t == "mcp" or t.startswith("mcp:") for t in agent_config.tools):
                try:
                    from agent_core.tools.mcp_client import attach_mcp_tools
                    mcp_tools = await attach_mcp_tools(tool_context, agent_config.tools)
                    if mcp_tools:
                        agent.add_tools(mcp_tools)
                        _log.info("Attached %d MCP tools for conversation %s", len(mcp_tools), conversation_id)
                except Exception as exc:
                    _log.warning("MCP tool attachment failed: %s", exc, exc_info=True)
                    await session.emit("warning", message=f"MCP servers unavailable: {exc}")

            # Agents that can clone git repos also get the repo_graph tool —
            # the knowledge graph answers structural questions about clones
            # (auto-built on clone/checkout/pull) far cheaper than reading
            # files. Agents declaring repo_graph explicitly keep their own.
            if "git_repo" in agent_config.tools and "repo_graph" not in agent_config.tools:
                try:
                    from agent_core.tools.repo_graph import RepoGraphTool
                    agent.add_tools({"repo_graph": RepoGraphTool()})
                except Exception as exc:
                    _log.warning("repo_graph tool injection failed: %s", exc)

            # Isolated delegated turns get a bounded way to page conversation
            # history (they are started with none preloaded). Channel group
            # turns get it too: the transcript is the group's history and can
            # outgrow the 200-message preload, so the 群助手 must be able to
            # page older rows. Root turns of ordinary conversations never see
            # it, and it is not declarable in agent frontmatter.
            if (nested and settings.agent_delegation_isolated_context) or (
                conv_source == "channel"
            ):
                try:
                    from agent_core.tools.conversation_history import LoadConversationHistoryTool
                    agent.add_tools({"load_conversation_history": LoadConversationHistoryTool()})
                except Exception as exc:
                    _log.warning("load_conversation_history tool injection failed: %s", exc)

            # An @-mention turn hands this message to a different agent than
            # the conversation default. Say so in the LLM-facing message only -
            # the persisted row keeps the text exactly as the user typed it.
            llm_user_content = content
            if nested:
                # G8: must come BEFORE the @-mention branch below. Every
                # delegated agent differs from the conversation's default
                # agent, so that branch would tell it "the user mentioned you"
                # — inviting it to answer the user directly instead of
                # reporting back to the agent that asked.
                parent_slug = delegation.chain[-2] if len(delegation.chain) > 1 else None
                if settings.agent_delegation_isolated_context:
                    llm_user_content = (
                        f"{content}\n\n"
                        f"[System note: you are running as a delegated sub-task for "
                        f"@{parent_slug or 'another agent'}, not answering the user directly. "
                        f"The instruction above was written by that agent, not by the user. "
                        f"You start WITHOUT the conversation history; call load_conversation_history "
                        f"if you need prior context. "
                        f"Report back to it: what you did, what you found, and anything it has "
                        f"to decide. If you need an answer only the user can give, ask for it — "
                        f"the question is routed to the user from here.]"
                    )
                else:
                    llm_user_content = (
                        f"{content}\n\n"
                        f"[System note: you are running as a delegated sub-task for "
                        f"@{parent_slug or 'another agent'}, not answering the user directly. "
                        f"The instruction above was written by that agent, not by the user. "
                        f"Report back to it: what you did, what you found, and anything it has "
                        f"to decide. If you need an answer only the user can give, ask for it — "
                        f"the question is routed to the user from here. Assistant replies in the "
                        f"history prefixed with [name] were produced by other agents, not by you.]"
                    )
            elif (
                conv_default_agent_slug
                and agent_config.slug != conv_default_agent_slug
                and content.strip()
            ):
                llm_user_content = (
                    f"{content}\n\n"
                    f"[System note: the user mentioned you (@{agent_config.slug}) to handle "
                    f"this message. This conversation is primarily handled by a different "
                    f"agent ({conv_default_agent_slug}); assistant replies in the history "
                    f"prefixed with [name] were produced by other agents, not by you.]"
                )

            async def run_agent():
                try:
                    await agent.run(
                        user_message=llm_user_content,
                        history=history,
                        session=session,
                        provider_override=provider_override,
                        attachments=attachment_records,
                        auto_tier=auto_classification,
                    )
                finally:
                    await session.close()

            event_db = AsyncSessionLocal()
            # Set by the stream_end persist below; the handler tail waits on it
            # after a drain timeout so event_db isn't closed under the persist.
            _persist_guard: asyncio.Task | None = None
            # Set by the user_message_injected persist below — same detached-
            # task hazard: it must finish (or be cancelled) before the drain
            # loop runs on the same event_db session.
            _inj_guard: asyncio.Task | None = None
            # task_ids that received a terminal event (completed/failed/skipped)
            # this turn — the stale-task reconcile must never flip those rows.
            _terminal_task_ids: set[str] = set()
            # task_ids deferred by an in-flight injection (task mode) — the
            # reconcile must leave them pending for the agent's continuation.
            _deferred_task_ids: set[str] = set()
            # Shared with the heartbeat task (created alongside forward_task):
            # timestamp of the last forwarded event, so silence is measurable
            # from outside forward_events' local scope.
            _status_holder = {"last_event_ts": time.monotonic()}

            async def forward_events():
                nonlocal _persist_guard, _inj_guard, _terminal_task_ids, _deferred_task_ids
                nonlocal _terminal_status, _terminal_error, _terminal_tokens, _final_msg_id
                _text_buf: str = ""
                _thinking_buf: str = ""
                _last_snap_ts = time.monotonic()
                # Model that actually executed this turn (model_selected event
                # carries the resolved model for auto routing, the chosen
                # config's model otherwise). Stored on the assistant row at
                # stream_end so reloads keep the attribution.
                _model_name: str | None = None
                _tool_calls_buf: list[dict] = []
                _images_buf: list[dict] = []
                _files_buf: list[dict] = []
                # Turn-level LLM failure (provider exception / request over
                # limit). Persisted on the run row at stream_end — the live
                # error bubble is client-only and would vanish on reload.
                _turn_error: str | None = None

                async for event in session.events():
                    # Heartbeat bookkeeping: any event resets the silence
                    # window; phase-adjacent events update the mirror the
                    # heartbeat and reconnect sync read. turn_status is the
                    # authoritative phase source; the delta/tool mappings are
                    # belt-and-braces for streams that predate it.
                    _status_holder["last_event_ts"] = time.monotonic()
                    if event.type == "turn_status" and event.data.get("phase"):
                        session.current_turn_phase = str(event.data["phase"])
                    elif event.type in ("tool_call_start", "tool_call_preparing"):
                        session.current_turn_phase = "running_tool"
                    elif event.type == "stream_delta" and event.data.get("delta"):
                        session.current_turn_phase = "responding"
                    # A task-scoped frame describes one plan subtask's own
                    # bubble; its thinking belongs to that task, not to the
                    # main turn's persisted message.
                    if (
                        event.type == "thinking_delta"
                        and not event.data.get("task_id")
                    ):
                        _thinking_buf += event.data.get("delta", "")
                        session.current_streaming_thinking = _thinking_buf

                    # Forward to the client via the transport.  If no WS is
                    # connected (user switched away), the event is silently
                    # dropped - but DB persistence below still runs.
                    await _transport_send(
                        transport,
                        conversation_id,
                        {"type": event.type, **event.data},
                    )

                    # Persist events to DB alongside forwarding
                    try:
                        # Task-scoped stream frames (plan subtasks run
                        # concurrently, so their deltas interleave) belong to
                        # the per-task panels the client routes them to.
                        # Mixing subtask text into the main-turn buffers
                        # duplicated output across assistant rows, and
                        # treating a subtask's stream_end as terminal settled
                        # the run while the plan was still executing. Tool-call
                        # frames stay buffered: they carry task_id, and the UI
                        # renders them under their task after a history reload.
                        if event.data.get("task_id") and event.type in (
                            "stream_delta",
                            "stream_end",
                            "thinking_delta",
                            "thinking_end",
                        ):
                            continue
                        if event.type == "model_selected":
                            _model_name = event.data.get("model") or None
                        elif event.type == "stream_delta":
                            _text_buf += event.data.get("delta", "")
                            session.current_streaming_text = _text_buf
                            # Throttled snapshot for interruption recovery
                            # (the Message row stays authoritative for the
                            # final text of completed turns).
                            if run_id and time.monotonic() - _last_snap_ts >= 5.0:
                                _last_snap_ts = time.monotonic()
                                try:
                                    from api.services.conversation_runs import update_run_snapshot
                                    await update_run_snapshot(run_id, _text_buf)
                                except Exception:
                                    _log.debug("update_run_snapshot failed for %s", conversation_id, exc_info=True)
                        elif event.type == "tool_call_start":
                            _tool_calls_buf.append({
                                "call_id": event.data.get("call_id"),
                                "tool": event.data.get("tool"),
                                "input": event.data.get("input", {}),
                                "status": "running",
                                "task_id": event.data.get("task_id"),
                                "current_step": event.data.get("current_step"),
                                "next_step": event.data.get("next_step"),
                            })
                            session.current_tool_calls = list(_tool_calls_buf)
                        elif event.type == "tool_call_end":
                            call_id = event.data.get("call_id")
                            output = event.data.get("output", {})
                            # Truthy check on the error value, matching the
                            # frontend (output.error): an output with a null/
                            # empty error key is not a failure.
                            tc_status = event.data.get("status") or ("error" if isinstance(output, dict) and output.get("error") else "done")
                            matched = False
                            for tc in _tool_calls_buf:
                                if tc["call_id"] == call_id:
                                    tc["output"] = output
                                    tc["status"] = tc_status
                                    matched = True
                            if not matched:
                                _log.warning(
                                    "Received tool_call_end without matching start: conversation=%s call_id=%s tool=%s buffered_calls=%d",
                                    conversation_id,
                                    call_id,
                                    event.data.get("tool"),
                                    len(_tool_calls_buf),
                                )
                            session.current_tool_calls = list(_tool_calls_buf)
                        elif event.type == "image_output":
                            _images_buf.extend(event.data.get("images", []))
                        elif event.type == "file_output":
                            # A turn often delivers the same deliverable
                            # several times (generate -> verify -> fix all
                            # rewrite the same OUTPUT_DIR file, and every
                            # write auto-delivers). Same name = same
                            # deliverable: replace in place so the chat
                            # shows one download link per file.
                            _upsert_file_records(_files_buf, event.data.get("files", []))
                        elif event.type == "error":
                            err_msg = event.data.get("message", "error")
                            _turn_error = err_msg
                            for tc in _tool_calls_buf:
                                if tc["status"] == "running":
                                    tc["output"] = {"error": err_msg}
                                    tc["status"] = "error"
                        elif event.type == "stream_end":
                            msg_id = event.data.get("message_id")
                            # Run-state transition — terminal for every event
                            # except an injection step boundary (see below).
                            # The snapshot is kept for interrupted runs
                            # (recovery); completed runs leave the Message row
                            # authoritative. Turns that ended in a failure
                            # (provider exception, refusal, empty output) must
                            # NOT be marked "completed" — the frontend's
                            # RunNotice + rerun affordance only fires on
                            # failed/interrupted, and a completed run with no
                            # message row looks like a silently vanished turn
                            # after reload.
                            _stop_reason = event.data.get("stop_reason")
                            _has_content = bool(_text_buf or _tool_calls_buf or _images_buf or _files_buf)
                            # A mid-turn injection freezes the current partial
                            # output as an "interrupted" message, but the turn
                            # itself keeps running. Settling the run here would
                            # lock it to "interrupted" forever: the real
                            # terminal stream_end later loses to finish_run's
                            # running-only guard, and the conversation shows
                            # "last run was interrupted" for good.
                            _is_step_boundary = bool(event.data.get("injection"))
                            if _is_step_boundary:
                                _run_status = None
                            elif _stop_reason in ("aborted", "interrupted"):
                                _run_status = "interrupted"
                            elif _stop_reason == "api_error" or _turn_error:
                                _run_status = "failed"
                            elif _stop_reason == "refusal":
                                _run_status = "failed"
                                _turn_error = _turn_error or "Model refused to respond"
                            elif _stop_reason == "context_exceeded":
                                _run_status = "failed"
                                _turn_error = _turn_error or "Conversation exceeds the model's context window"
                            elif _stop_reason == "content_filter":
                                _run_status = "failed"
                                _turn_error = _turn_error or "Response blocked by the content filter"
                            elif _stop_reason in ("max_tokens", "pause_turn_exhausted") and not _has_content:
                                # Truncated before any text arrived — nothing
                                # to persist, but "no output" would mislead.
                                _run_status = "failed"
                                _turn_error = _turn_error or "Response truncated before any output"
                            elif not _has_content:
                                # Nothing to persist and no error: an empty
                                # model response. Mark it failed so the reopen
                                # shows a notice + rerun instead of a question
                                # that silently went unanswered.
                                _run_status = "failed"
                                _turn_error = _turn_error or "Model returned no output"
                            else:
                                _run_status = "completed"
                            # Record the terminal classification BEFORE the
                            # shielded persist below: if teardown cancels the
                            # drain mid-persist, the finally safety net must
                            # know the intended terminal status (retry the
                            # same one) instead of guessing "interrupted".
                            if run_id and _run_status:
                                _terminal_status = _run_status
                                _terminal_error = (
                                    (session.abort_reason or "aborted")
                                    if _run_status == "interrupted"
                                    else _turn_error
                                )
                                _terminal_tokens = int(event.data.get("total_tokens") or 0)
                            # Whether this event's partial output lands in a
                            # Message row below (drives the snapshot decision at
                            # finish_run: a persisted partial needs no recovery
                            # snapshot - see materialize_interrupted_snapshots).
                            # Keyed off the event, not the run: the injection
                            # boundary has no run status but does persist a
                            # frozen partial, and the event is the only thing
                            # that knows whether there is anything to persist.
                            _partial_persisted = bool(
                                msg_id and (_has_content or _turn_error)
                            )
                            if _partial_persisted:
                                # Last write wins: an injection-boundary frozen
                                # partial is set first and the turn's final
                                # stream_end overwrites it, so only the last
                                # message of the turn carries the token delta.
                                _final_msg_id = msg_id
                                _log.info(
                                    "Persisting assistant stream: conversation=%s message_id=%s text_chars=%d tool_calls=%d plan_task_calls=%d images=%d files=%d error=%s",
                                    conversation_id,
                                    msg_id,
                                    len(_text_buf),
                                    len(_tool_calls_buf),
                                    sum(tc.get("tool") == "plan_task" for tc in _tool_calls_buf),
                                    len(_images_buf),
                                    len(_files_buf),
                                    bool(_turn_error),
                                )
                                # Shield the persist: a teardown cancel (drain
                                # timeout, handler cancellation) landing mid-commit
                                # would silently roll back the whole assistant
                                # message. The shielded task runs to completion.
                                _persist_guard = asyncio.create_task(
                                    _persist_assistant_message(
                                        event_db, conversation_id,
                                        _text_buf if _has_content else (_turn_error or ""),
                                        _tool_calls_buf, msg_id,
                                        images=_images_buf if _images_buf else None,
                                        files=_files_buf if _files_buf else None,
                                        # Both aliases freeze the partial: a
                                        # user Stop reports "aborted", an
                                        # injection boundary "interrupted".
                                        interrupted=_stop_reason in ("aborted", "interrupted"),
                                        error=_run_status == "failed",
                                        agent_slug=agent_config.slug,
                                        model_name=_model_name,
                                        thinking=_cap_thinking(_thinking_buf),
                                    )
                                )
                                try:
                                    await asyncio.shield(_persist_guard)
                                except asyncio.CancelledError:
                                    # forward_task is being torn down; let the
                                    # persist finish before unwinding.
                                    await _persist_guard
                                    raise
                            # _run_status is None at an injection step boundary:
                            # the turn is still running, so the run row stays
                            # "running" and a later stream_end settles it.
                            if run_id and _run_status:
                                if _run_status == "interrupted":
                                    _log.warning(
                                        "Run interrupted: conversation=%s run_id=%s reason=%s",
                                        conversation_id, run_id, _terminal_error,
                                    )
                                try:
                                    from api.services.conversation_runs import finish_run
                                    await finish_run(
                                        run_id, _run_status,
                                        error_message=(
                                            _terminal_error
                                            if _run_status in ("failed", "interrupted")
                                            else None
                                        ),
                                        tokens_used=int(event.data.get("total_tokens") or 0),
                                        # Keep the snapshot ONLY when the partial
                                        # output never made it into a Message row:
                                        # the startup sweep materializes it later.
                                        # A persisted turn already carries its
                                        # partial in history - a kept snapshot
                                        # would duplicate it on recovery.
                                        snapshot=(
                                            _text_buf
                                            if _run_status == "interrupted"
                                            and not _partial_persisted
                                            else None
                                        ),
                                        # This path knows whether the partial
                                        # landed in a Message row, so its answer
                                        # is final: a None here clears whatever
                                        # the throttled snapshot left behind
                                        # instead of leaving recovery to
                                        # re-materialize it. Safety-net callers
                                        # pass no snapshot and keep it.
                                        replace_snapshot=True,
                                    )
                                except Exception:
                                    _log.warning("finish_run(stream_end) failed for %s", conversation_id, exc_info=True)
                            _turn_error = None
                            _text_buf = ""
                            _thinking_buf = ""
                            _tool_calls_buf = []
                            _images_buf = []
                            _files_buf = []
                            session.current_streaming_text = ""
                            session.current_streaming_thinking = ""
                            session.current_tool_calls = []
                        elif event.type == "user_message_injected":
                            # Persist the injected message BEFORE resolving the
                            # ack — the agent only continues once the message is
                            # durably stored. Shielded so a teardown cancel
                            # cannot skip the persist (the message is already
                            # part of the LLM history at that point).
                            _inj_mid = event.data.get("message_id")
                            _inj_content = event.data.get("content", "")
                            # Named task (like _persist_guard): a teardown
                            # cancel detaches the shield's inner task, which
                            # must be tracked so the tail can wait on it
                            # before draining on the same event_db session.
                            _inj_guard = asyncio.create_task(
                                _prepare_and_persist_user_message(
                                    event_db, conversation_id, project_id, fs_path,
                                    _inj_content, event.data.get("attachments") or [],
                                    set_title=False, message_id=_inj_mid,
                                    agent_slug=agent_config.slug,
                                )
                            )
                            _inj_result, _inj_err = await asyncio.shield(_inj_guard)
                            if _inj_err is not None:
                                session.resolve_input_persisted(_inj_mid, False)
                                await _transport_send(transport, conversation_id, {
                                    "type": "input_rejected",
                                    "message_id": _inj_mid,
                                    "content": _inj_content,
                                    "message": _inj_err,
                                })
                            else:
                                session.resolve_input_persisted(
                                    _inj_mid, True, _inj_result.attachment_records
                                )
                                await _transport_send(transport, conversation_id, {
                                    "type": "user_message_injected",
                                    "message_id": _inj_mid,
                                    "content": _inj_content,
                                    "sequence_num": _inj_result.sequence_num,
                                })
                        elif event.type == "agentic_loop_completed":
                            # Normalize like the persist path: rows store
                            # _norm_task_id (capped to 36 chars), so an
                            # uncapped raw id here would fail the sweep's
                            # notin_ match and get the deferred task swept
                            # to failed while the agent still works on it.
                            _deferred_task_ids.update(
                                _norm_task_id(t) for t in (event.data.get("deferred_task_ids") or [])
                            )
                        # G9: a delegated child's task plan is its own working
                        # state. Persisting it would replace the parent's plan
                        # in the UI (the frame carries the whole list) and let
                        # its task_started/progress/completed frames rewrite the
                        # parent's rows by id. The whole task family is skipped
                        # for nested turns — the child's plan is not this
                        # conversation's plan.
                        elif event.type == "task_plan_created" and not nested:
                            await _persist_tasks(
                                event_db, conversation_id, event.data.get("tasks", [])
                            )
                            await _persist_task_event(
                                event_db, conversation_id, event.type, None, event.data
                            )
                        elif event.type == "task_started" and not nested:
                            await _update_task_status(
                                event_db, conversation_id, event.data.get("task_id", ""), "running",
                                current_step=event.data.get("current_step"),
                                next_step=event.data.get("next_step"),
                                progress_completed=event.data.get("progress_completed"),
                                progress_total=event.data.get("progress_total"),
                                actual_model=event.data.get("actual_model"),
                            )
                            await _persist_task_event(
                                event_db, conversation_id, event.type,
                                event.data.get("task_id"), event.data,
                            )
                        elif event.type == "task_progress" and not nested:
                            await _update_task_progress(
                                event_db, conversation_id, event.data.get("task_id", ""), event.data
                            )
                            await _persist_task_event(
                                event_db, conversation_id, event.type,
                                event.data.get("task_id"), event.data,
                            )
                        elif (
                            event.type in ("task_completed", "task_failed", "task_skipped")
                            and not nested
                        ):
                            await _persist_terminal_task_event(event_db, conversation_id, event)
                            if event.data.get("task_id"):
                                # _norm_task_id keeps this set in sync with the
                                # capped ids persisted in agent_tasks, or the
                                # stale-task sweep would flip the completed
                                # row to failed (notin_ mismatch).
                                _terminal_task_ids.add(_norm_task_id(event.data.get("task_id")))
                        elif event.type == "goal_status" and not nested:
                            # mark_goal_complete (agent-core tools/goal.py)
                            # flipped the goal — stop the continuation engine's
                            # next checkpoint from re-firing. The frame itself
                            # already went out via the generic forward above.
                            if event.data.get("status") == "completed":
                                from api.services.continuation import complete_goal
                                await complete_goal(conversation_id)
                        elif event.type == "loop_pace" and not nested:
                            # schedule_loop_next picked the next iteration's
                            # delay — stamp next_run_at so the engine sleeps
                            # until then instead of the auto-mode fallback.
                            from api.services.continuation import pace
                            await pace(
                                conversation_id,
                                int(event.data.get("delay_seconds") or 0),
                            )
                    except asyncio.CancelledError:
                        # CancelledError is a BaseException — it must be surfaced
                        # (the previous silent catchless unwind dropped the
                        # assistant message with no log at all).
                        logging.getLogger("agents_universe.ws").warning(
                            "Persist of event %s cancelled for conversation=%s — DB task status may be stale",
                            event.type, conversation_id,
                        )
                        raise
                    except Exception:
                        await event_db.rollback()
                        logging.getLogger("agents_universe.ws").warning(
                            "Failed to persist event %s to DB: conversation=%s message_id=%s call_id=%s tool=%s buffered_calls=%d",
                            event.type,
                            conversation_id,
                            event.data.get("message_id"),
                            event.data.get("call_id"),
                            event.data.get("tool"),
                            len(_tool_calls_buf),
                            exc_info=True,
                        )

                # The queue is drained (session closed): deliverables that landed
                # AFTER the last stream_end — task-run output racing the main
                # snapshot — are still buffered with no persist trigger left, the
                # task-scoped stream_end that follows is skipped by the task_id
                # guard above. Fold them into the turn's final row (or open one)
                # so the download chips survive history reloads instead of living
                # only in the client's residual bubble.
                if _files_buf or _images_buf:
                    try:
                        from sqlalchemy import select as _sa_select
                        from api.json_utils import dumps as _json_dumps
                        from api.models.conversation import Message as _DbMessage

                        _row = None
                        if _final_msg_id:
                            _row = (
                                await event_db.execute(
                                    _sa_select(_DbMessage).where(
                                        _DbMessage.message_id == _final_msg_id
                                    )
                                )
                            ).scalar_one_or_none()
                        if _row is not None:
                            try:
                                _refs = json.loads(_row.knowledge_refs) if _row.knowledge_refs else {}
                                if not isinstance(_refs, dict):
                                    _refs = {}
                            except (ValueError, TypeError):
                                _refs = {}
                            if _files_buf:
                                _existing = _refs.get("attachments") or []
                                _upsert_file_records(_existing, _files_buf)
                                _refs["attachments"] = _existing
                            if _images_buf:
                                _existing_imgs = [
                                    img for img in (_refs.get("images") or [])
                                    if isinstance(img, dict)
                                ]
                                for _img in _images_buf:
                                    if not isinstance(_img, dict):
                                        continue
                                    _key = _img.get("id") or _img.get("url")
                                    for _i, _old in enumerate(_existing_imgs):
                                        if _key and (_old.get("id") or _old.get("url")) == _key:
                                            _existing_imgs[_i] = _img
                                            break
                                    else:
                                        _existing_imgs.append(_img)
                                _refs["images"] = _existing_imgs
                            _row.knowledge_refs = _json_dumps(_refs)
                            await event_db.commit()
                        else:
                            # No row survived (the turn died before its first
                            # stream_end) — open one so the buffered output is
                            # not lost with the buffers.
                            await _persist_assistant_message(
                                event_db, conversation_id,
                                _text_buf, _tool_calls_buf, None,
                                images=_images_buf if _images_buf else None,
                                files=_files_buf if _files_buf else None,
                                agent_slug=agent_config.slug,
                                model_name=_model_name,
                                thinking=_cap_thinking(_thinking_buf),
                            )
                        _log.info(
                            "Flushed residual media after stream end: conversation=%s message_id=%s files=%d images=%d",
                            conversation_id, _final_msg_id, len(_files_buf), len(_images_buf),
                        )
                        _files_buf = []
                        _images_buf = []
                    except Exception:
                        await event_db.rollback()
                        _log.warning(
                            "Residual media flush failed: conversation=%s files=%d images=%d",
                            conversation_id, len(_files_buf), len(_images_buf),
                            exc_info=True,
                        )

            agent_task = asyncio.create_task(run_agent())
            forward_task = asyncio.create_task(forward_events())

            # Heartbeat: when the event queue goes silent (long TTFT, a
            # minutes-long tool, compression), re-send the current phase so
            # the status line stays alive instead of looking like a dead
            # socket. Reads the mirrors forward_events maintains — no
            # interference with the session queue itself.
            async def _turn_heartbeat() -> None:
                while True:
                    await asyncio.sleep(_HEARTBEAT_S)
                    if time.monotonic() - _status_holder["last_event_ts"] < _HEARTBEAT_S:
                        continue
                    await _transport_send(
                        transport,
                        conversation_id,
                        {
                            "type": "turn_status",
                            "phase": session.current_turn_phase,
                            "heartbeat": True,
                        },
                    )

            heartbeat_task = asyncio.create_task(_turn_heartbeat())

            # Wire abort: set flag AND cancel agent_task so the current await
            # (LLM stream or tool HTTP call) is interrupted immediately.
            # Must be created after agent_task so the closure captures it.
            abort_task: asyncio.Task | None = None
            # ensure_ (not get_): if the WS dropped between claim_turn and
            # register_session, the event was cleaned up and a Stop would
            # silently do nothing. Every running turn must own a watcher.
            abort_event = manager.ensure_abort_event(conversation_id)
            # A nested turn shares the conversation's abort event (one Stop
            # stops parent and children alike), plus a private one: the
            # delegator sets it to stop a child that blew its timeout. Nothing
            # else holds a handle on this turn's agent_task, so cancelling from
            # outside would leave the agent running (awaiting a task does not
            # propagate cancellation into it) and the turn would then block in
            # the forward-drain below until the agent eventually finished.
            _stop_events = [abort_event]
            if nested and delegation.cancel_event is not None:
                _stop_events.append(delegation.cancel_event)
            async def _watch_abort(_at: asyncio.Task = agent_task) -> None:
                try:
                    if len(_stop_events) == 1:
                        await abort_event.wait()
                    else:
                        _waiters = [asyncio.ensure_future(_ev.wait()) for _ev in _stop_events]
                        try:
                            await asyncio.wait(_waiters, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            for _w in _waiters:
                                _w.cancel()
                    # Attribute the abort before propagating it into the
                    # session — the settlement paths record this token as the
                    # run's interruption reason.
                    if abort_event.is_set():
                        session.abort(manager.get_abort_reason(conversation_id) or "abort_signal")
                    elif nested and delegation.cancel_event is not None and delegation.cancel_event.is_set():
                        session.abort("delegation_cancel")
                    else:
                        session.abort("abort_signal")
                    _at.cancel()
                except Exception:
                    _log.debug("Abort watcher exception for %s", conversation_id, exc_info=True)
            abort_task = asyncio.create_task(_watch_abort())

            # Wait for agent to finish. A CancelledError is a genuine abort
            # only when OUR watcher caused it (it aborts the session before
            # cancelling the agent) — any other cancellation is external.
            _aborted = False
            try:
                await agent_task
            except asyncio.CancelledError:
                if nested and not session.is_aborted():
                    # A delegated turn is awaited inline inside its parent's
                    # task, so a cancellation that did not come from our own
                    # abort watcher (which aborts the session BEFORE cancelling
                    # the agent) means the PARENT is being torn down. Swallowing
                    # it here would let the parent resume a subtree that has
                    # already unwound — and would swallow a user's Stop.
                    agent_task.cancel()
                    raise
                if agent_task.cancelled() and session.is_aborted():
                    _aborted = True
                else:
                    # External cancellation: run_turn torn down (process
                    # shutdown) or the agent died without an abort. Not a user
                    # Stop — record the cause so the run is attributable.
                    _log.warning(
                        "Run cancelled externally: conversation=%s run_id=%s agent_cancelled=%s abort_reason=%s",
                        conversation_id, run_id, agent_task.cancelled(), session.abort_reason,
                    )
                    if run_id:
                        try:
                            from api.services.conversation_runs import finish_run
                            await finish_run(
                                run_id, "interrupted",
                                error_message=session.abort_reason or "external_cancellation",
                                tokens_used=session.tokens_used,
                            )
                        except Exception:
                            _log.warning("finish_run(external cancel) failed for %s", conversation_id, exc_info=True)
                    if not agent_task.cancelled():
                        # run_turn itself is being cancelled while the agent
                        # is still running — propagate; the agent belongs to
                        # the dying turn, take it down with us.
                        agent_task.cancel()
                        raise
                    # The agent was cancelled without an abort recorded —
                    # it is done; fall through to drain its events.
            except Exception as agent_exc:
                _log.error(
                    "Agent task failed: conversation=%s correlation_id=%s error_type=%s error=%s",
                    conversation_id,
                    correlation_ctx_var.get(),
                    type(agent_exc).__name__,
                    agent_exc,
                    exc_info=True,
                )
                error_message = "Agent execution failed. Check server logs for details."
                err_msg_id = str(_uuid_mod.uuid4())
                await _transport_send(transport, conversation_id, {"type": "error", "code": "AGENT_RUN_FAILED", "message": error_message, "stream_message_id": err_msg_id})
                await _transport_send(transport, conversation_id, {"type": "stream_end", "message_id": err_msg_id, "total_tokens": 0})
                if run_id:
                    try:
                        from api.services.conversation_runs import finish_run
                        await finish_run(run_id, "failed", error_message=error_message, tokens_used=0)
                    except Exception:
                        _log.warning("finish_run(agent error) failed for %s", conversation_id, exc_info=True)

            # Agent is done and session.close() was called — forward_task will
            # see the None sentinel and exit naturally. Give it a short timeout.
            try:
                await asyncio.wait_for(forward_task, timeout=30.0)
            except asyncio.TimeoutError:
                forward_task.cancel()
                # Let the cancelled task unwind completely — its except/finally
                # (rollback/close on event_db) must finish BEFORE the drain
                # loop below touches the same AsyncSession; two coroutines
                # sharing one session interleave commits and rollbacks on the
                # same greenlet. Short timeout so a stuck finally can't hang
                # the cleanup forever.
                try:
                    await asyncio.wait_for(forward_task, timeout=5.0)
                except (asyncio.CancelledError, Exception):
                    pass
                if _persist_guard is None:
                    # forward_task was cancelled before it consumed stream_end
                    # (or the stream carried no persistable content). If the
                    # turn had streamed text, the assistant message is lost
                    # from history — surface it loudly instead of silently.
                    _log.error(
                        "forward_task timed out before stream_end persist started for %s — assistant message may be lost",
                        conversation_id,
                    )
                # The stream_end persist is shielded, so cancelling forward_task
                # can't roll it back — but wait for it before closing event_db.
                elif not _persist_guard.done():
                    try:
                        await asyncio.wait_for(_persist_guard, timeout=60.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        _persist_guard.cancel()
                        _log.error(
                            "Assistant message persist did not complete for %s — message may be lost",
                            conversation_id,
                        )
                # The injection persist is shielded inside forward_events — it
                # survives the task's cancellation as a detached task still
                # owning event_db. Wait it out before the drain loop touches
                # the same session (interleaved commits/rollbacks would
                # corrupt both).
                if _inj_guard is not None and not _inj_guard.done():
                    try:
                        await asyncio.wait_for(_inj_guard, timeout=60.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        _inj_guard.cancel()
                        _log.warning(
                            "Injected message persist did not complete for %s — message may be lost",
                            conversation_id,
                        )
                # The drain timed out: terminal task events still sitting in the
                # queue would be swept to failed below — drain and persist them
                # directly (bounded: queue ≤ maxsize, agent already finished).
                # G9: same nested guard as forward_events' persistence and the
                # sweep below — a delegated child's events belong to ITS turn,
                # never to the parent conversation's task tables.
                while True:
                    try:
                        _ev = session._event_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if _ev is None:
                        break
                    if _ev.type in ("task_completed", "task_failed", "task_skipped") and not nested:
                        try:
                            await _persist_terminal_task_event(event_db, conversation_id, _ev)
                        except Exception:
                            _log.warning(
                                "Failed to persist drained terminal event %s for %s",
                                _ev.type, conversation_id, exc_info=True,
                            )
            except Exception:
                _log.debug("forward_task cleanup exception for %s", conversation_id, exc_info=True)
            finally:
                # The turn's event stream is over — stop the heartbeat before
                # the sweep/abort_ack tail below (idempotent; the outer
                # finally backstops the error path).
                heartbeat_task.cancel()

            # Abort or crash leaves task_plan rows stuck at pending/running:
            # agent-core's abort paths never emit a terminal event for the
            # remaining tasks, and CancelledError often bypasses them entirely
            # — those rows would block project deletion forever
            # (PROJECT_HAS_RUNNING_WORK). The turn has truly ended here and
            # forward_events has drained every event, so reconcile any rows
            # that STILL have no terminal status. Idempotent: terminal rows and
            # the next turn's fresh rows are never touched. Aborted turns
            # become skipped (the work never ran — grey, not red); only
            # genuinely failed turns mark leftovers failed.
            # G10: never in nested mode. The sweep is keyed by conversation,
            # and `_terminal_task_ids` only knows the tasks THIS turn finished,
            # so a delegated child would flip the parent's still-running rows to
            # failed. The top-level turn sweeps on its own exit.
            if not nested:
                try:
                    from sqlalchemy import update as _sa_update
                    from api.models.conversation import AgentTask as _AgentTaskM

                    _sweep = _sa_update(_AgentTaskM).where(
                        _AgentTaskM.conversation_id == conversation_id,
                        _AgentTaskM.status.in_(("pending", "running")),
                    )
                    if _terminal_task_ids:
                        _sweep = _sweep.where(_AgentTaskM.task_id.notin_(_terminal_task_ids))
                    if _deferred_task_ids:
                        # Deferred by an in-flight injection — kept pending for the
                        # agent's continuation instead of being swept to failed.
                        _sweep = _sweep.where(_AgentTaskM.task_id.notin_(_deferred_task_ids))
                    _abort = session.is_aborted()
                    _stale = await event_db.execute(
                        _sweep.values(
                            status=("skipped" if _abort else "failed"),
                            error_message=("Turn aborted" if _abort else "Agent execution ended without task completion"),
                            completed_at=datetime.now(timezone.utc),
                        )
                    )
                    if _stale.rowcount:
                        await event_db.commit()
                except Exception:
                    _log.debug("Finalize stale tasks failed for %s", conversation_id, exc_info=True)

            await event_db.close()
            await tool_db.close()

            # After forward drains, tell the client the abort completed.
            if _aborted:
                if run_id:
                    _reason = session.abort_reason or "abort_signal"
                    try:
                        from api.services.conversation_runs import finish_run
                        _landed = await finish_run(
                            run_id, "interrupted",
                            error_message=_reason,
                            tokens_used=session.tokens_used,
                        )
                        if _landed:
                            # stream_end already settled the run during the
                            # drain (same reason) — only log OUR write.
                            _log.warning(
                                "Run interrupted: conversation=%s run_id=%s reason=%s",
                                conversation_id, run_id, _reason,
                            )
                    except Exception:
                        _log.warning("finish_run(abort) failed for %s", conversation_id, exc_info=True)
                await _transport_send(transport, conversation_id, {"type": "abort_ack"})
                await _transport_send(transport, conversation_id, {"type": "stream_end", "message_id": None, "total_tokens": session.tokens_used})

            # G11: the registered session belongs to the top-level turn — a
            # nested turn deregistering it would break abort, the prompt reply
            # route, and is_session_active() for the remainder of the parent.
            if not nested:
                manager.deregister_session(conversation_id)

            from sqlalchemy import update
            tokens_delta = session.tokens_used - conv_tokens_at_start
            values: dict = {"tokens_used": Conversation.tokens_used + tokens_delta}
            # Only write occupancy when a provider actually reported usage —
            # a turn that died before any LLM call must not zero the values
            # the frontend restored for the meter.
            if session.context_window is not None:
                values["context_tokens"] = session.context_tokens
                values["context_window"] = session.context_window
            await db.execute(
                update(Conversation)
                .where(Conversation.conversation_id == conversation_id)
                .values(**values)
            )
            # Per-turn attribution: park this turn's OWN usage (this session's
            # ledger minus the conversation snapshot the turn started from) on
            # the turn's final assistant message. A delegated child turn runs
            # the same block for its own message, so the per-message counts
            # still sum to the conversation ledger. Legacy rows stay NULL and
            # the UI hides them — one extra row UPDATE per turn, committed
            # atomically with the ledger write above.
            if _final_msg_id and tokens_delta > 0:
                await db.execute(
                    update(DbMessage)
                    .where(DbMessage.message_id == _final_msg_id)
                    .values(token_count=tokens_delta)
                )
            await db.commit()
            # stream_end was forwarded to the client before this write existed,
            # so push the turn's cost after commit — the live bubble shows its
            # badge without a history reload. A nested turn's copy is captured
            # by DelegationTransport and dropped (not in its forward list).
            # Zero-consumption turns stay silent: no badge, no frame.
            if tokens_delta > 0:
                await _transport_send(transport, conversation_id, {
                    "type": "turn_token_usage",
                    "message_id": _final_msg_id,
                    "token_count": tokens_delta,
                })

    except BaseException as e:
        # An exception — cancellation included — can land while agent_task is
        # still unwinding, forward_task is still persisting queued events on
        # event_db, or a shielded persist is mid-commit on it. Closing those
        # sessions under a live writer interleaves commits/rollbacks on the
        # same greenlet and silently drops the in-flight write (the hazard the
        # forward-drain above documents; only its timeout path ran it). Drain
        # first — best-effort and bounded: a re-cancellation of this task just
        # shortens the waits, the closes below still run.
        _drain_agent = locals().get("agent_task")
        if _drain_agent is not None and not _drain_agent.done():
            _drain_agent.cancel()
            try:
                await asyncio.wait_for(_drain_agent, timeout=5.0)
            except (asyncio.CancelledError, Exception):
                pass
        _drain_forward = locals().get("forward_task")
        if _drain_forward is not None and not _drain_forward.done():
            # The agent's finally closes the session, which queues the None
            # sentinel that ends forward_events naturally; only force it when
            # that did not happen in time.
            try:
                await asyncio.wait_for(_drain_forward, timeout=5.0)
            except asyncio.TimeoutError:
                _drain_forward.cancel()
                try:
                    await asyncio.wait_for(_drain_forward, timeout=5.0)
                except (asyncio.CancelledError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        for _guard_name in ("_persist_guard", "_inj_guard"):
            _drain_guard = locals().get(_guard_name)
            if _drain_guard is not None and not _drain_guard.done():
                try:
                    await asyncio.wait_for(_drain_guard, timeout=60.0)
                except asyncio.TimeoutError:
                    _drain_guard.cancel()
                    _log.warning(
                        "%s did not complete during teardown for %s — message may be lost",
                        _guard_name, conversation_id,
                    )
                except (asyncio.CancelledError, Exception):
                    pass
        # Error path: DB sessions opened mid-turn (tool_db / event_db) were not
        # closed by the normal drain path — close them here to avoid leaking
        # connection pool slots. close() is idempotent, so double-close is safe.
        # BaseException (incl. CancelledError) is caught so a cancelled turn
        # still releases its sessions instead of leaking pool slots.
        for _sess_name in ("event_db", "tool_db"):
            _sess = locals().get(_sess_name)
            if _sess is not None:
                try:
                    await _sess.close()
                except Exception:
                    _log.debug("Failed to close %s for %s", _sess_name, conversation_id, exc_info=True)
        if isinstance(e, asyncio.CancelledError):
            # Teardown cancellation (process shutdown, an enclosing task
            # cancelled) — not an execution failure. Record it as interrupted
            # with an honest cause instead of the alarming generic message;
            # the startup sweep backstops any row this write misses.
            _log.warning(
                "Turn cancelled during teardown: conversation=%s run_id=%s",
                conversation_id, run_id or None,
            )
            if run_id:
                try:
                    from api.services.conversation_runs import finish_run
                    await finish_run(
                        run_id, "interrupted",
                        error_message=(session.abort_reason if session is not None else None)
                        or "external_cancellation",
                    )
                except Exception:
                    _log.debug("finish_run(cancelled teardown) failed for %s", conversation_id, exc_info=True)
            raise
        _log.error("agent turn outer exception for %s (%s)", conversation_id, type(e).__name__, exc_info=True)
        error_message = "Agent execution failed. Check server logs for details."
        err_msg_id = str(_uuid_mod.uuid4())
        try:
            await _transport_send(transport, conversation_id, {"type": "error", "code": "AGENT_RUN_FAILED", "message": error_message, "stream_message_id": err_msg_id})
            await _transport_send(transport, conversation_id, {"type": "stream_end", "message_id": err_msg_id, "total_tokens": 0})
        except Exception:
            _log.debug("Failed to send outer error to client for %s", conversation_id)
        # Mark the run failed before re-raising — the finally-tail safety
        # net would otherwise flip it to interrupted, losing the attribution.
        if run_id:
            try:
                from api.services.conversation_runs import finish_run
                await finish_run(run_id, "failed", error_message="Agent execution failed. Check server logs for details.")
            except Exception:
                _log.debug("finish_run(outer error) failed for %s", conversation_id, exc_info=True)
        # Re-raise so task cancellation stays visible (the task wrapper logs
        # non-cancellation exceptions) — the finally block below still runs.
        raise
    finally:
        # Safety net: a turn that exited without a terminal write leaves the
        # run row 'running'. Retry the KNOWN terminal status when one was
        # classified (finish_run's running-guard no-ops if the original write
        # landed), fall back to the recorded abort reason, and only label an
        # unexplained teardown "failed" — "interrupted" must mean we know why.
        if run_id:
            _net_status = _terminal_status
            _net_error = _terminal_error
            if _net_status is None:
                if session is not None and session.is_aborted():
                    _net_status = "interrupted"
                    _net_error = session.abort_reason or "abort_signal"
                    _net_branch = "abort"
                else:
                    _net_status = "failed"
                    _net_error = "Run ended without a terminal event (see server logs)"
                    _net_branch = "unknown"
            else:
                _net_branch = "terminal"
            try:
                from api.services.conversation_runs import finish_run
                _landed = await finish_run(
                    run_id, _net_status,
                    error_message=_net_error if _net_status != "completed" else None,
                    tokens_used=_terminal_tokens,
                )
                # Log only when this call performed the transition — a no-op
                # means the normal terminal write already landed.
                if _landed and _net_branch == "terminal":
                    _log.warning(
                        "Retrying terminal run write: conversation=%s run_id=%s status=%s reason=%s",
                        conversation_id, run_id, _net_status, _net_error,
                    )
                elif _landed and _net_branch == "abort":
                    _log.warning(
                        "Run interrupted: conversation=%s run_id=%s reason=%s",
                        conversation_id, run_id, _net_error,
                    )
                elif _landed and _net_branch == "unknown":
                    _log.warning(
                        "Run settled without a terminal event: conversation=%s run_id=%s",
                        conversation_id, run_id,
                    )
            except Exception:
                _log.debug("finish_run(finally) failed for %s", conversation_id, exc_info=True)
        # Release per-turn resources even on error paths: provider HTTP
        # clients, in-memory uploads, and correlation context.
        # Deregister the session on every exit path (normal end already
        # deregistered; without this, an exception mid-turn leaves the
        # session registered forever and is_session_active() blocks every
        # future message on the conversation). G12: never from a nested turn —
        # that would deregister the parent's session on the way out.
        if not nested:
            manager.deregister_session(conversation_id)
        # Clean up the abort watcher on EVERY exit path (normal, error,
        # cancellation) — otherwise each failed/cancelled turn leaks a
        # watcher holding the closed session, the finished agent_task and
        # the abort event until the next Stop on the same conversation.
        _abort_watcher = locals().get("abort_task")
        if _abort_watcher is not None and not _abort_watcher.done():
            try:
                _abort_watcher.cancel()
            except Exception:
                _log.debug("Failed to cancel abort_task for %s", conversation_id)
        # Same every-exit-path rule for the heartbeat (usually already
        # cancelled after the forward drain; cancel is idempotent).
        _hb_task = locals().get("heartbeat_task")
        if _hb_task is not None and not _hb_task.done():
            _hb_task.cancel()
        # Buffered injections must NOT be discarded here: a message sent in
        # the window after deregister_session (tokens update, commit,
        # agent.close) was buffered with an input_queued ack and no watchdog
        # — dropping it would lose the user's message for good. The next
        # turn's drain (after register_session) consumes whatever is buffered.
        # EXCEPTION: a turn that died BEFORE register_session (conversation
        # lookup, provider config, or any early exception) never drained
        # anything — its buffer belongs to a dead turn, and the next turn's
        # drain would inject stale messages into an unrelated turn. Discard
        # them — and notify, because the claim-window input_queued (acked
        # with message_id null) leaves the client's optimistic message
        # pending forever when the turn died without a terminal error
        # (teardown cancellation emits none). A terminal error that already
        # ran rejectAllPendingInjected makes each notify a no-op.
        # G13: a nested turn never registered, so `session_registered` is False
        # for it by construction — without the `not nested` guard it would
        # unconditionally drop the parent turn's buffered injections.
        if not nested and not session_registered:
            for _dropped in manager.discard_pending_injections(conversation_id):
                await _transport_send(transport, conversation_id, {
                    "type": "input_not_processed",
                    "message_id": None,
                    "content": _dropped.get("content", ""),
                    "message": "Agent failed before the message was processed.",
                })
        # G14: `turn_started` is the CHILD's start, so its cutoff would delete
        # files the user attached while the parent was already running — the
        # very race the comment below warns about, widened to the parent turn.
        if not nested and _user_msg_persisted:
            # In-memory uploads and correlation context first: a reconnecting
            # client can grab the turn claim the moment release_turn() runs, and
            # drop_uploads() would then wipe the uploads the new turn is
            # validating mid-flight ("Attachment expired"). Drop only uploads from
            # BEFORE this turn — a file attached while the agent was running
            # belongs to the user's next send, not to this turn's cleanup.
            # Gated on the message having persisted: a turn that died before
            # consuming its attachments leaves them for the composer's retry
            # (the client re-sends the same uploads on failure).
            from api.routers.media import drop_uploads
            drop_uploads(conversation_id, older_than=turn_started)
        request_id_var.reset(req_token)
        correlation_ctx_var.reset(ctx_token)
        # G15: the turn claim (and, via release_turn, the delegation gate)
        # belongs to the top-level turn. A nested turn releasing it would let a
        # second WebSocket frame start a concurrent turn on this conversation
        # while the parent is still mid-flight.
        if not nested:
            manager.release_turn(conversation_id)
            # Wake a continuation engine parked on this conversation's idle
            # wait — the claim it was waiting out is gone. Best-effort: a
            # failure here must not affect turn teardown.
            try:
                from api.services.continuation import notify_turn_end
                notify_turn_end(conversation_id)
            except Exception:
                _log.debug("notify_turn_end failed for %s", conversation_id, exc_info=True)
        # provider.close() is the only remaining await: keep it last so a
        # cancellation landing here cannot skip the cleanup above.
        _agent = locals().get("agent")
        if _agent is not None:
            try:
                await _agent.close()
            except Exception:
                _log.debug("Failed to close agent for %s", conversation_id, exc_info=True)


async def _transport_send(transport: Transport | None, conversation_id: str, data: dict) -> bool:
    """Forward an event to the transport (WS manager / SSE stream).

    None transport = pure WS path, resolved to the manager adapter at the
    top of run_turn. Kept as a function so nested closures reference it by
    name without rebinding.
    """
    if transport is None:
        return False
    try:
        return await transport.send(conversation_id, data)
    except Exception:
        _log.debug("transport.send failed for %s", conversation_id, exc_info=True)
        return False


# ── History loading ──────────────────────────────────────────────────────


async def _load_history(
    db, conversation_id: str, media_dir: Path, max_messages: int = 200,
    turn_agent_slug: str | None = None,
) -> list:
    """Load conversation messages from DB as provider Message objects.

    Loads the most recent max_messages to avoid unbounded memory usage on
    long conversations. The agent's history compressor handles summarization.
    Reconstructs tool_calls and tool_call_id for correct LLM round-trips.
    Rehydrates user attachment references into multimodal content parts.

    When *turn_agent_slug* is set, assistant messages produced by a different
    agent (@-mention turns) are prefixed "[display_name]:" so the current
    agent can tell its own replies from other agents'.
    """
    import json as _json
    from pathlib import Path
    from sqlalchemy import select
    from agent_core.providers.base import Message
    from api.models.conversation import Message as DbMessage

    # Slug -> display_name for the annotation prefix (agents table is small;
    # a full scan beats a per-message subquery on a 200-message history).
    agent_display_names: dict[str, str] = {}
    if turn_agent_slug:
        from api.models.agent import Agent as AgentModel
        _names = await db.execute(select(AgentModel.slug, AgentModel.display_name))
        agent_display_names = {slug: name for slug, name in _names.all()}

    # Single query: fetch last N messages ordered descending, then reverse
    query = (
        select(DbMessage)
        .where(DbMessage.conversation_id == conversation_id)
        .order_by(DbMessage.sequence_num.desc())
        .limit(max_messages)
    )
    result = await db.execute(query)
    raw_messages = list(reversed(result.scalars().all()))

    # Drop oldest messages if cumulative content exceeds 50 MB to prevent OOM.
    # accumulation ran oldest→newest and broke on the first message
    # over budget — keeping the OLDEST messages and silently discarding the
    # most recent ones (the semantic core of the conversation). Accumulate
    # newest-first and keep the latest contiguous segment instead.
    MAX_HISTORY_BYTES = 50 * 1024 * 1024
    total_bytes = 0
    db_messages = []
    for m in reversed(raw_messages):  # newest → oldest
        msg_bytes = len((m.content or "").encode("utf-8")) + len(
            (m.thinking or "").encode("utf-8")
        )
        if total_bytes + msg_bytes > MAX_HISTORY_BYTES:
            break
        total_bytes += msg_bytes
        db_messages.append(m)
    db_messages.reverse()  # restore chronological order for history building

    dropped_count = len(raw_messages) - len(db_messages)

    history = []
    if dropped_count > 0:
        # Inject a synthetic exchange so the agent knows context was trimmed
        history.append(Message(
            role="user",
            content=f"[{dropped_count} earlier messages were removed from context due to size limits. The conversation below is a partial history.]",
        ))
        history.append(Message(role="assistant", content="Understood, I'll continue from the available context."))
    # Count attachment turns up front so the vision budget below lands on the
    # NEWEST _REHYDRATE_IMAGE_TURNS turns. Counting inside the loop would
    # hydrate the OLDEST ones instead — the current task's screenshots (the
    # most relevant) are the ones that need vision.
    total_image_turns = 0
    for m in db_messages:
        if m.role != "user" or not m.knowledge_refs:
            continue
        try:
            refs = _json.loads(m.knowledge_refs)
        except (ValueError, TypeError):
            continue
        # A non-dict payload (list/scalar) is as malformed as invalid JSON —
        # skip it instead of raising AttributeError out of the whole turn.
        if not isinstance(refs, dict):
            continue
        if refs.get("images"):
            total_image_turns += 1
    rehydrated_image_turns = 0
    for m in db_messages:
        tool_calls = None
        tool_outputs: list[tuple[str, str, str]] = []  # (call_id, tool_name, output_json)
        if m.tool_calls:
            try:
                raw_tcs = _json.loads(m.tool_calls)
                # A dict/str payload iterates into keys/characters, and a
                # string item has no .get — an AttributeError would escape the
                # (ValueError, TypeError) catch and kill the whole turn.
                if not isinstance(raw_tcs, list):
                    raw_tcs = []
                tool_calls = []
                for tc in raw_tcs:
                    if not isinstance(tc, dict):
                        continue
                    if "type" in tc and "function" in tc:
                        call_id = tc.get("id", "")
                        tool_calls.append(tc)
                        tool_outputs.append((call_id, tc["function"].get("name", ""), "{}"))
                    else:
                        call_id = tc.get("call_id") or tc.get("id") or ""
                        tool_name = tc.get("tool") or tc.get("name") or ""
                        output = tc.get("output", {})
                        tool_calls.append({
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": tool_name,
                                "arguments": _json.dumps(tc.get("input", {})) if isinstance(tc.get("input"), dict) else (tc.get("arguments") or "{}"),
                            },
                        })
                        tool_outputs.append((call_id, tool_name, _json.dumps(output) if isinstance(output, dict) else str(output or "{}")))
                tool_calls = tool_calls or None
            except (ValueError, TypeError):
                pass

        # Tool result messages need tool_call_id and name
        tool_call_id = None
        name = None
        if m.role == "tool" and m.knowledge_refs:
            try:
                refs = _json.loads(m.knowledge_refs)
                if isinstance(refs, dict):
                    tool_call_id = refs.get("tool_call_id")
                    name = refs.get("tool_name")
            except (ValueError, TypeError):
                pass

        # Rehydrate user attachment references into multimodal content parts.
        # Images become vision blocks only for the most recent
        # _REHYDRATE_IMAGE_TURNS attachment turns (protects the context
        # budget); older attachments and missing files degrade to text refs.
        content: str | list = m.content or ""
        refs = None
        if m.knowledge_refs:
            try:
                refs = _json.loads(m.knowledge_refs)
            except (ValueError, TypeError):
                refs = None
        if m.role == "user" and isinstance(refs, dict) and (refs.get("attachments") or refs.get("images")):
            atts = refs.get("attachments") or []
            imgs = refs.get("images") or []
            parts: list[dict] = []
            if m.content:
                parts.append({"type": "text", "text": m.content})
            for a in atts:
                if not isinstance(a, dict) or not a.get("url"):
                    continue
                fp = media_dir / Path(str(a["url"])).name
                if fp.is_file():
                    prepared = await _prepare_attachment(a, fp, conversation_id)
                    if prepared.get("inline_text"):
                        # Old rows may lack a name key — fall back to the URL
                        # so a missing field can't crash the whole turn.
                        parts.append({"type": "text", "text": f"### Attachment: {prepared.get('name', '') or a.get('name', '')}\n{prepared['inline_text']}"})
                        continue
                parts.append({"type": "text", "text": _attachment_ref_text(a, conversation_id)})
            # total <= _REHYDRATE_IMAGE_TURNS: every turn hydrates (0 >= 0).
            # total > limit: only the newest limit turns get vision.
            hydrate_imgs = rehydrated_image_turns >= max(0, total_image_turns - _REHYDRATE_IMAGE_TURNS)
            for img in imgs:
                if not isinstance(img, dict) or not img.get("url"):
                    continue
                fp = media_dir / Path(str(img["url"])).name
                if hydrate_imgs and fp.is_file():
                    prepared = await _prepare_attachment(img, fp, conversation_id)
                    if prepared.get("image_data"):
                        parts.append({"type": "image", "media_type": prepared["image_media_type"], "data": prepared["image_data"]})
                        continue
                parts.append({"type": "text", "text": f"Attachment image: {img.get('alt', img.get('url', ''))} — file path: .tmp/media/{conversation_id}/{fp.name}"})
            if imgs:
                rehydrated_image_turns += 1
            content = parts

        # Attribute another agent's reply so the current agent does not read
        # it as its own prior output. Text-bearing turns only - an empty
        # tool-only turn has nothing to attribute.
        if (
            turn_agent_slug
            and m.role == "assistant"
            and m.agent_slug
            and m.agent_slug != turn_agent_slug
            and isinstance(content, str)
            and content.strip()
        ):
            display = agent_display_names.get(m.agent_slug, m.agent_slug)
            content = f"[{display}]:\n{content}"

        history.append(Message(
            role=m.role,
            content=content,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            name=name,
        ))

        # Synthesize tool response messages for each tool_call.
        # OpenAI requires a tool message for every tool_call_id in an assistant message.
        # Tool results are stored inline in the assistant's tool_calls JSON, not as separate DB rows.
        if tool_calls and m.role == "assistant":
            for tc_id, tc_name, tc_output in tool_outputs:
                if not tc_id:
                    continue
                history.append(Message(
                    role="tool",
                    content=tc_output,
                    tool_call_id=tc_id,
                    name=tc_name,
                ))

    return history


async def load_history_page(
    db,
    conversation_id: str,
    *,
    viewer_agent_slug: str | None = None,
    limit: int = 20,
    before: int | None = None,
    agent: str | None = None,
    max_chars_per_message: int = 2000,
    max_total_chars: int = 48_000,
) -> dict:
    """One bounded page of a conversation's text history for the
    load_conversation_history tool (isolated delegated turns).

    Scoped like _load_history's attribution: assistant replies produced by an
    agent other than *viewer_agent_slug* are prefixed "[display_name]:" so the
    reader can tell its own output from other agents'. Only user/assistant
    text rows are returned — tool calls and thinking stay out (they live inside
    the assistant row's JSON, which a delegated reader has no use for), and the
    delegated brief never appears because it is not persisted (G16).
    """
    from sqlalchemy import select
    from api.models.conversation import Message as DbMessage

    limit = max(1, min(int(limit), 50))

    query = (
        select(DbMessage)
        .where(
            DbMessage.conversation_id == conversation_id,
            DbMessage.role.in_(("user", "assistant")),
            DbMessage.content.isnot(None),
            DbMessage.content != "",
        )
        .order_by(DbMessage.sequence_num.desc())
        .limit(limit + 1)  # one extra row detects whether older messages exist
    )
    if agent:
        query = query.where(DbMessage.agent_slug == agent)
    if before is not None:
        query = query.where(DbMessage.sequence_num < int(before))

    result = await db.execute(query)
    rows = list(reversed(result.scalars().all()))  # oldest-first for the reader
    has_more = len(rows) > limit
    if has_more:
        rows = rows[-limit:]  # drop the oldest extras — page walks backwards

    # Slug -> display_name, same full-scan approach as _load_history (the
    # agents table is small; a subquery per message would cost more).
    agent_display_names: dict[str, str] = {}
    if viewer_agent_slug:
        from api.models.agent import Agent as AgentModel
        _names = await db.execute(select(AgentModel.slug, AgentModel.display_name))
        agent_display_names = {slug: name for slug, name in _names.all()}

    def _truncate(text: str) -> str:
        if len(text) <= max_chars_per_message:
            return text
        half = max_chars_per_message // 2
        return f"{text[:half]}\n…\n{text[-half:]}"

    messages: list[dict] = []
    total_chars = 0
    for m in reversed(rows):  # newest-first — the cap keeps the newest segment
        text = (m.content or "").strip()
        if not text:
            continue
        if (
            viewer_agent_slug
            and m.role == "assistant"
            and m.agent_slug
            and m.agent_slug != viewer_agent_slug
        ):
            display = agent_display_names.get(m.agent_slug, m.agent_slug)
            text = f"[{display}]:\n{text}"
        text = _truncate(text)
        if messages and total_chars + len(text) > max_total_chars:
            # Keep the newest contiguous segment; the dropped older messages
            # remain pageable via before=next_before (same philosophy as
            # _load_history's byte cap).
            has_more = True
            break
        messages.append({
            "sequence": m.sequence_num,
            "role": m.role,
            "agent": m.agent_slug,
            "text": text,
        })
        total_chars += len(text)
    messages.reverse()  # oldest-first reading order

    return {
        "messages": messages,
        "count": len(messages),
        "has_more": has_more,
        "next_before": messages[0]["sequence"] if messages else None,
    }


async def _load_personal_memories(db, user_id: str, project_id: str | None = None) -> str:
    """Load personal memories for this user (scoped by project) and return as context text."""
    try:
        import json as _json
        from sqlalchemy import select
        from api.models.memory import PersonalMemory
        query = select(PersonalMemory).where(
            PersonalMemory.user_id == user_id,
            PersonalMemory.is_archived == False,  # noqa: E712
        )
        if project_id:
            query = query.where(
                (PersonalMemory.project_id == project_id) | (PersonalMemory.project_id == None)  # noqa: E711
            )
        query = query.order_by(PersonalMemory.created_at.desc()).limit(50)
        result = await db.execute(query)
        memories = result.scalars().all()
        if not memories:
            return ""
        lines = []
        for m in memories:
            if not m.content:
                continue
            scope_label = "project" if m.project_id else "global"
            tag_list: list[str] = []
            try:
                tag_list = _json.loads(m.tags) if m.tags else []
            except (ValueError, TypeError):
                pass
            tag_str = "][".join(tag_list[:3]) if tag_list else ""
            prefix = f"[{scope_label}]"
            if tag_str:
                prefix += f"[{tag_str}]"
            lines.append(f"- {prefix} {m.content}")
        return "## Personal Preferences\n\n" + "\n".join(lines) if lines else ""
    except Exception:
        _log.warning("Failed to load personal memories for user %s", user_id, exc_info=True)
        return ""


async def _load_active_task_plan(db, conversation_id: str) -> str:
    """Return a formatted task plan if there are any tasks for this conversation."""
    from sqlalchemy import select
    from api.models.conversation import AgentTask
    from api.services.task_plan import latest_plan_task_ids

    query = select(AgentTask).where(AgentTask.conversation_id == conversation_id)
    # Only the newest plan's rows: sequence_num restarts per plan and old rows
    # accumulate, so loading everything interleaves plans with duplicate
    # numbering (the user's task panel shows only the newest plan).
    # None = no usable plan event → legacy fallback to all rows.
    plan_ids = await latest_plan_task_ids(db, conversation_id)
    if plan_ids is not None:
        query = query.where(AgentTask.task_id.in_(plan_ids))
    result = await db.execute(query.order_by(AgentTask.sequence_num))
    tasks = result.scalars().all()
    if not tasks:
        return ""

    STATUS_ICON = {
        "completed": "✓",
        "running": "→",
        "failed": "✗",
        "skipped": "-",
    }
    lines = ["## Current Task Plan"]
    for task in tasks:
        icon = STATUS_ICON.get(task.status, " ")
        suffix = f" ({task.status})" if task.status not in ("pending", "completed") else ""
        # Outcome detail per task: a resumed conversation (previous run
        # interrupted) must let the agent tell finished work from work to
        # redo without re-reading the whole history. Truncated - the summary
        # is a pointer, not a transcript.
        detail = ""
        if task.status == "completed" and task.result_summary:
            detail = f" - {task.result_summary[:200]}"
        elif task.status == "failed" and task.error_message:
            detail = f" - {task.error_message[:200]}"
        lines.append(f"[{icon}] {task.sequence_num}. {task.title}{suffix}{detail}")
    return "\n".join(lines)


async def _load_active_goal(db, conversation_id: str) -> str:
    """Format the conversation's active /goal as a system-prompt block.

    Empty string when no goal runs — the block also tells the model the
    ``mark_goal_complete`` tool exists only while a goal is active (the tool
    itself is injected by Agent for the same condition).
    """
    from sqlalchemy import select
    from api.models.conversation import ConversationContinuation

    result = await db.execute(
        select(ConversationContinuation).where(
            ConversationContinuation.conversation_id == conversation_id,
            ConversationContinuation.kind == "goal",
            ConversationContinuation.status == "active",
        )
    )
    row = result.scalars().first()
    if row is None:
        return ""
    return (
        "## Active Goal\n"
        f"{row.prompt}\n\n"
        "You are autonomously advancing toward this goal across turns. Each "
        "follow-up turn asks you to check progress and take the next concrete "
        "step — do so without waiting for further instruction. When the goal "
        "is fully achieved, call the `mark_goal_complete` tool (do not just "
        "say it is done). If blocked, state the blocker and keep pushing or "
        "adjust the approach."
    )


async def _load_active_loop(db, conversation_id: str) -> str:
    """Self-paced loop block for auto-mode iterations (interval IS NULL).

    Fixed-interval loops return "" — the user already chose the cadence and
    ``schedule_loop_next`` is not injected for them.
    """
    from sqlalchemy import select
    from api.models.conversation import ConversationContinuation

    result = await db.execute(
        select(ConversationContinuation).where(
            ConversationContinuation.conversation_id == conversation_id,
            ConversationContinuation.kind == "loop",
            ConversationContinuation.status == "active",
            ConversationContinuation.interval_seconds.is_(None),
        )
    )
    row = result.scalars().first()
    if row is None:
        return ""
    return (
        "## Active Loop (self-paced)\n"
        "This turn is one iteration of a user-defined loop with NO fixed "
        "interval — you decide when the next one runs. Before ending the "
        "turn, call `schedule_loop_next` with `delay_seconds` (seconds from "
        "now, e.g. 60 when blocked or actively changing, 900 when nothing "
        "will change soon) and a one-line `reason`. If you never call it, "
        "the loop falls back to a fixed 60-second wait. The loop ends at its "
        "max iterations or when the user runs /loop stop."
    )


def _read_task_files_sync(conv_media_path: str) -> list[str]:
    """Read non-image task output files from media directory. Runs in a thread."""
    from pathlib import Path
    conv_media = Path(conv_media_path)
    if not conv_media.exists():
        return []
    image_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
    parts = []
    for f in sorted(conv_media.iterdir()):
        if f.is_file() and f.suffix.lower() not in image_exts:
            try:
                content = f.read_text(encoding="utf-8")
                if len(content) < 5000:
                    parts.append(f"### {f.name}\n{content}")
            except (UnicodeDecodeError, OSError):
                pass
    return parts


@dataclass
class _PersistUserMessageResult:
    """Outcome of persisting a user message: the DB sequence number plus the
    prepared attachment records the agent needs to build LLM user content."""

    sequence_num: int
    message_id: str
    image_records: list[dict]
    user_attachments: list[dict]
    attachment_records: list[dict]


async def _prepare_and_persist_user_message(
    db,
    conversation_id: str,
    project_id: str,
    fs_path: str,
    content: str,
    attachments: list,
    *,
    set_title: bool = True,
    message_id: str | None = None,
    agent_slug: str | None = None,
    skip_expired_attachments: bool = False,
) -> tuple[_PersistUserMessageResult | None, str | None]:
    """Validate + persist a user message, returning (result, None) on success
    or (None, error_message) on validation failure.

    Shared by the normal turn path, the in-flight injection path and the
    watchdog fallback, so every path enforces the same bounds. The caller owns
    the DB session (must be writable); the conversation row is locked to
    serialize sequence number assignment.

    *message_id* is the caller-pre-generated primary key for the row. On
    insert conflicts (watchdog racing forward_events on the same injection)
    the existing row is treated as success — idempotent by construction.

    *skip_expired_attachments*: the orphan-injection watchdog's own
    pre-filter is not atomic with the re-validation below (its awaits
    interleave with the turn's teardown drop_uploads) — one attachment
    vanishing in that window must not fail the whole persist and take the
    user's words with it; that caller drops the dead attachment instead.
    """
    # Split type/length: a non-string would otherwise be reported as
    # "exceeds the 200,000 character limit", blaming size for a type error.
    if not isinstance(content, str):
        return None, "Message content must be text"
    if len(content) > 200_000:
        return None, "Message content exceeds the 200,000 character limit"
    # attachments must be a list — a str/dict slides past len() and then
    # _validate_attachment_url's att.get("url") AttributeErrors, taking the
    # whole message down with it (injection path: consumed but never
    # persisted, silently lost).
    if not isinstance(attachments, list):
        return None, "Message carries invalid attachments"
    if len(attachments) > 10:
        return None, "Message carries more than 10 attachments"
    if not content.strip() and not attachments:
        # Empty message: no content and no attachments — a blank user row
        # plus a full agent turn on nothing. Pure-attachment messages stay
        # legal.
        return None, "Message is empty"

    # Validate + prepare user attachments (uploaded earlier via POST
    # /api/media into the in-memory store). image_records /
    # user_attachments are clean records persisted with the message;
    # attachment_records carry derived content (inline_text /
    # image_data / rel_path) for agent.run. Store entries stay alive
    # for the duration of the turn so tools can re-read the bytes,
    # and are dropped when the turn ends — nothing is written to disk.
    from api.routers.media import get_upload
    from api.models.conversation import Conversation, Message as DbMessage
    from sqlalchemy import func, or_ as _or, select, update as _update
    from sqlalchemy.exc import IntegrityError
    import re as _re

    media_dir = Path(fs_path) / ".tmp" / "media" / conversation_id
    attachment_records: list[dict] = []
    user_attachments: list[dict] = []
    image_records: list[dict] = []
    for att in attachments:
        # Element-level type check: the loop below calls att.get() on the
        # invalid-attachment error path too — a non-dict element would
        # AttributeError there and silently drop the whole user message.
        if not isinstance(att, dict):
            return None, "Invalid attachment"
        path = _validate_attachment_url(att, project_id, conversation_id, media_dir)
        if path is None:
            return None, f"Invalid attachment: {att.get('url', '')}"
        data = get_upload(conversation_id, path.name)
        if data is None and not path.is_file():
            if skip_expired_attachments:
                continue
            return None, f"Attachment expired: {att.get('name', '')}"
        prepared = await _prepare_attachment(att, path, conversation_id, data=data)
        # .get() — attachment fields are client-supplied; a missing key
        # must not KeyError the whole turn (user message would be lost
        # before it is persisted).
        record = {k: prepared.get(k, "") for k in ("id", "url", "name", "media_type", "size")}
        if prepared.get("image_data"):
            attachment_records.append(prepared)
            image_records.append({**record, "alt": record["name"]})
        else:
            attachment_records.append(prepared)
            if str(record["media_type"]).startswith("image/"):
                # Image file but too large for vision context — still shown in UI
                image_records.append({**record, "alt": record["name"]})
            else:
                user_attachments.append(record)

    # Lock conversation row to serialize concurrent sequence number assignment
    conv_result = await db.execute(
        select(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .with_for_update()
    )
    conv = conv_result.scalar_one_or_none()
    if conv is None or conv.status != "active":
        # Soft-deleted row still exists — a delete raced this persist (the
        # delete guard passed before the row lock). Writing the message into
        # an invisible, unrecoverable conversation would lose it silently.
        await db.rollback()
        return None, "Conversation not found"
    max_seq_result = await db.execute(
        select(func.coalesce(func.max(DbMessage.sequence_num), 0))
        .where(DbMessage.conversation_id == conversation_id)
    )
    next_seq = max_seq_result.scalar() + 1
    if message_id is None:
        message_id = str(_uuid_mod.uuid4())
    user_msg_record = DbMessage(
        message_id=message_id,
        conversation_id=conversation_id,
        role="user",
        content=content,
        agent_slug=agent_slug,
        knowledge_refs=(
            json.dumps({"images": image_records, "attachments": user_attachments})
            if image_records or user_attachments else None
        ),
        sequence_num=next_seq,
    )
    db.add(user_msg_record)
    # Last-activity timestamp: the conversation list and /latest order by
    # COALESCE(updated_at, created_at) - a new user message is what moves an
    # old conversation back to the top of the sidebar. Bumped on the same
    # locked row/commit as the message itself.
    conv.updated_at = datetime.now(timezone.utc)
    # Auto-set conversation title from the first sentence of the first user message
    if set_title and not conv.title and content:
        first_line = content.split('\n', 1)[0].strip()
        sentence_match = _re.split(r'[。.!！?？\n]', first_line, maxsplit=1)
        title_text = (sentence_match[0].strip() if sentence_match else first_line)[:60] or content[:60]
        # Guarded update: the in-memory `not conv.title` check above cannot
        # see a rename that committed after this turn read the row (the
        # rename path takes no row lock), and on SQLite FOR UPDATE is a no-op.
        # Only an untitled row may be auto-titled; "" counts as untitled
        # because ConversationCreate accepts an empty title.
        await db.execute(
            _update(Conversation)
            .where(
                Conversation.conversation_id == conversation_id,
                _or(Conversation.title.is_(None), Conversation.title == ""),
            )
            .values(title=title_text)
        )
    try:
        await db.commit()
    except IntegrityError:
        # Same message_id persisted by a racing path (watchdog vs
        # forward_events) — the row already exists, treat as success.
        await db.rollback()
        existing = await db.execute(
            select(DbMessage.sequence_num)
            .where(DbMessage.message_id == message_id)
        )
        seq = existing.scalar_one_or_none()
        if seq is None:
            await db.rollback()
            return None, "Message could not be persisted"
        next_seq = seq
    return _PersistUserMessageResult(
        sequence_num=next_seq,
        message_id=message_id,
        image_records=image_records,
        user_attachments=user_attachments,
        attachment_records=attachment_records,
    ), None


async def _persist_assistant_message(
    db, conversation_id: str, content: str, tool_calls: list[dict],
    message_id: str | None = None, images: list[dict] | None = None,
    files: list[dict] | None = None, *, interrupted: bool = False,
    error: bool = False,
    agent_slug: str | None = None, model_name: str | None = None,
    thinking: str | None = None,
) -> None:
    """Save an assistant message to DB after stream_end."""
    import uuid as _uuid
    from sqlalchemy import func, select, update
    from api.json_utils import dumps as _json_dumps
    from api.models.conversation import Conversation, Message as DbMessage
    from agent_core.tools._media import normalize_media_urls

    await db.execute(
        select(Conversation.conversation_id)
        .where(Conversation.conversation_id == conversation_id)
        .with_for_update()
    )
    max_seq_result = await db.execute(
        select(func.coalesce(func.max(DbMessage.sequence_num), 0))
        .where(DbMessage.conversation_id == conversation_id)
    )
    next_seq = max_seq_result.scalar() + 1
    tool_calls_json = _json_dumps(tool_calls) if tool_calls else None
    refs = {}
    if images:
        refs["images"] = images
    if files:
        refs["attachments"] = files
    if interrupted:
        # Partial output cut short by an in-flight user injection — the
        # frontend renders this as a distinct "interrupted" message.
        refs["interrupted"] = True
    if error:
        # Turn-level LLM failure persisted as an assistant row (content is
        # the error text when the turn produced nothing else) so the failure
        # survives reloads — the live error bubble is client-only.
        refs["error"] = True
    knowledge_refs_json = _json_dumps(refs) if refs else None
    # Collapse any duplicated base URL the LLM may have prepended to a media
    # link (tool URLs are already absolute). Keeps conversation history clean
    # so later turns never see the corrupted form.
    content = normalize_media_urls(content or "")

    msg = DbMessage(
        message_id=message_id or str(_uuid.uuid4()),
        conversation_id=conversation_id,
        role="assistant",
        content=content,
        agent_slug=agent_slug,
        # model_name is a String(100) column — cap like agent_tasks
        # actual_model so an overlong model id cannot DataError the persist.
        model_name=(model_name or "")[:100] or None,
        tool_calls=tool_calls_json,
        thinking=thinking or None,
        knowledge_refs=knowledge_refs_json,
        sequence_num=next_seq,
    )
    db.add(msg)
    # Last-activity timestamp (same contract as the user-message persist):
    # the reply landing in history is also "the conversation was just used".
    await db.execute(
        update(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .values(updated_at=datetime.now(timezone.utc))
    )
    await db.commit()


def _upsert_file_records(buf: list[dict], files: list[dict]) -> None:
    """Merge file records into the turn buffer, keyed by name.

    Re-delivering an already-delivered file (a regeneration overwriting
    web-slides.html, a re-export of report.csv) must update the existing
    link, not append a second one - otherwise one deliverable shows up as
    one download link per rewrite.
    """
    for f in files:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        for i, existing in enumerate(buf):
            if existing.get("name") == f["name"]:
                buf[i] = f
                break
        else:
            buf.append(f)


def _norm_task_id(task_id: str | None) -> str | None:
    """Cap LLM-generated task IDs to the 36-char column width.

    agent_tasks.task_id and task_events.task_id are String(36). Planner ids
    are usually "task-1"-style, but the LLM can emit arbitrarily long ids —
    on MSSQL an overlong id truncate-crashes the persist batch (DataError)
    and drops the whole task plan. Capping keeps events and rows in sync
    (both sides apply the same rule).
    """
    if not task_id:
        return task_id
    return str(task_id)[:36]


def _bounded_json(payload: dict, limit: int = 8000) -> str:
    """Serialize *payload* into VALID JSON that fits the DB column.

    Byte-slicing the serialized output would cut mid-string and persist
    corrupt JSON — every later reader does json.loads, and one bad row 500s
    the whole task-events timeline. So the source is trimmed instead: a cut
    string VALUE is still valid JSON.
    """
    from api.json_utils import dumps as _json_dumps
    encoded = _json_dumps(payload, ensure_ascii=False)
    if len(encoded) <= limit:
        return encoded

    def _trim(value, budget: int):
        if isinstance(value, str):
            return value[:budget] if len(value) > budget else value
        if isinstance(value, list):
            return [_trim(x, max(budget // 2, 32)) for x in value[:40]]
        if isinstance(value, dict):
            return {k: _trim(v, max(budget // 2, 32)) for k, v in value.items()}
        return value

    trimmed = _json_dumps(_trim(payload, limit // 8), ensure_ascii=False)
    if len(trimmed) <= limit:
        return trimmed
    # Last resort: minimal valid envelope — the event still shows in the
    # timeline; the oversized data is dropped rather than persisted corrupt.
    return _json_dumps(
        {k: payload[k] for k in ("task_id", "status", "summary", "error") if k in payload},
        ensure_ascii=False,
    )


async def _persist_task_event(db, conversation_id: str, event_type: str, task_id: str | None, payload: dict) -> tuple[str, int]:
    """Append a durable TaskEvent and return (event_id, sequence)."""
    import uuid as _uuid
    from sqlalchemy import func, select
    from api.models.task_event import TaskEvent

    max_seq = await db.execute(
        select(func.coalesce(func.max(TaskEvent.sequence), 0))
        .where(TaskEvent.conversation_id == conversation_id)
    )
    next_seq = max_seq.scalar() + 1
    eid = str(_uuid.uuid4())
    bounded_payload = _bounded_json(payload)
    evt = TaskEvent(
        event_id=eid,
        conversation_id=conversation_id,
        sequence=next_seq,
        event_type=event_type,
        task_id=_norm_task_id(task_id),
        payload=bounded_payload,
    )
    db.add(evt)
    await db.commit()
    return eid, next_seq


async def _persist_terminal_task_event(db, conversation_id: str, event) -> None:
    """Persist a terminal task event (task_completed/task_failed/task_skipped)
    to the AgentTask row + TaskEvent log.

    Shared by forward_events and the post-drain-timeout drain so a task's
    final status is written exactly once, whichever path wins.
    """
    task_id = event.data.get("task_id", "")
    if event.type == "task_completed":
        await _update_task_status(
            db, conversation_id, task_id, "completed",
            result_summary=event.data.get("summary", ""),
        )
    elif event.type == "task_failed":
        await _update_task_status(
            db, conversation_id, task_id, "failed",
            error_message=event.data.get("error", ""),
        )
    elif event.type == "task_skipped":
        await _update_task_status(
            db, conversation_id, task_id, "skipped",
            error_message=event.data.get("error", ""),
        )
    await _persist_task_event(db, conversation_id, event.type, task_id, event.data)


async def _persist_tasks(db, conversation_id: str, tasks: list[dict]) -> None:
    """Bulk insert AgentTask rows on task_plan_created."""
    import json as _json
    import uuid
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from api.models.conversation import AgentTask

    for idx, task in enumerate(tasks):
        # Events use the planner's task ID, so persist that same ID. Appending
        # a suffix breaks real-time task updates after history is reloaded.
        planner_id = str(_norm_task_id(task.get("id") or uuid.uuid4()))
        # task_id is a GLOBAL primary key (not per-conversation). Planner ids
        # are deterministic ("task-1" style), so two conversations planning
        # tasks collide and the second INSERT fails the whole batch — the
        # plan AND its task_plan_created event are silently lost. Reuse the
        # planner id only when it is free GLOBALLY (the dedup check
        # was scoped to this conversation, so a row owned by another
        # conversation was invisible and the collision still killed the
        # batch); otherwise fall back to a fresh UUID so the plan survives.
        # (Real-time updates for that one fallback task miss the DB row until
        # reload — a narrow trade-off vs. dropping the entire plan.)
        existing = (await db.execute(
            select(AgentTask.task_id).where(
                AgentTask.task_id == planner_id,
            ).limit(1)
        )).first()
        task_id = planner_id if existing is None else str(uuid.uuid4())
        # Length guards: title is Unicode(500), tools_needed/depends_on are
        # String(500), estimated_complexity String(20) — LLM-generated values
        # over the column limit raise a DataError on SQL Server.
        tools = task.get("tools_needed")
        depends = task.get("depends_on")
        tools_str = _json.dumps(tools, ensure_ascii=False) if isinstance(tools, (list, dict)) else (str(tools) if tools is not None else None)
        depends_str = _json.dumps(depends, ensure_ascii=False) if isinstance(depends, (list, dict)) else (str(depends) if depends is not None else None)
        complexity = task.get("estimated_complexity")
        record = AgentTask(
            task_id=task_id,
            conversation_id=conversation_id,
            sequence_num=idx,
            title=(task.get("title") or "")[:500],
            status="pending",
            estimated_complexity=(str(complexity)[:20] if complexity else None),
            tools_needed=(tools_str[:500] if tools_str else None),
            depends_on=(depends_str[:500] if depends_str else None),
        )
        try:
            async with db.begin_nested():
                db.add(record)
                await db.flush()
        except IntegrityError:
            # Race between the global dedup check above and this flush (two
            # conversations planning "task-1" simultaneously): re-key with a
            # UUID and retry inside a fresh savepoint.
            task_id = str(uuid.uuid4())
            record.task_id = task_id
            async with db.begin_nested():
                db.add(record)
                await db.flush()
    await db.commit()


async def _update_task_status(
    db,
    conversation_id: str,
    task_id: str,
    status: str,
    result_summary: str | None = None,
    error_message: str | None = None,
    current_step: str | None = None,
    next_step: str | None = None,
    progress_completed: int | None = None,
    progress_total: int | None = None,
    actual_model: str | None = None,
) -> None:
    """Update status (and optional summary/error/progress) for a single AgentTask.

    Filtered by conversation_id: task_ids are LLM-generated and routinely
    collide across conversations ("task-1"), and the task_id PK is not
    globally unique — without the filter, one conversation's events would
    rewrite another conversation's task rows.
    """
    import datetime
    from sqlalchemy import update
    from api.models.conversation import AgentTask

    values: dict = {"status": status}
    if status == "running":
        values["started_at"] = datetime.datetime.now(datetime.timezone.utc)
    elif status in ("completed", "failed", "skipped"):
        values["completed_at"] = datetime.datetime.now(datetime.timezone.utc)
    if result_summary is not None:
        values["result_summary"] = result_summary[:2000]
    if error_message is not None:
        values["error_message"] = error_message[:2000]
    if current_step is not None:
        values["current_step"] = current_step[:500]
    if next_step is not None:
        values["next_step"] = next_step[:500]
    if progress_completed is not None:
        values["progress_completed"] = progress_completed
    if progress_total is not None:
        values["progress_total"] = progress_total
    if actual_model is not None:
        values["actual_model"] = actual_model[:100]

    await db.execute(
        update(AgentTask)
        .where(
            AgentTask.conversation_id == conversation_id,
            AgentTask.task_id == _norm_task_id(task_id),
        )
        .values(**values)
    )
    await db.commit()


async def _update_task_progress(db, conversation_id: str, task_id: str, data: dict) -> None:
    """Persist task_progress event fields to the AgentTask row."""
    from sqlalchemy import update
    from api.models.conversation import AgentTask

    if not task_id:
        return
    values: dict = {}
    if data.get("current_step") is not None:
        values["current_step"] = str(data["current_step"])[:500]
    if data.get("next_step") is not None:
        values["next_step"] = str(data["next_step"])[:500]
    if data.get("progress_completed") is not None:
        values["progress_completed"] = int(data["progress_completed"])
    if data.get("progress_total") is not None:
        values["progress_total"] = int(data["progress_total"])
    if not values:
        return
    await db.execute(
        update(AgentTask)
        .where(
            AgentTask.conversation_id == conversation_id,
            AgentTask.task_id == _norm_task_id(task_id),
        )
        .values(**values)
    )
    await db.commit()


async def _scan_pending_task_files(
    db, conversation_id: str, project_id: str, project_fs_path: str
) -> str:
    """Scan for temp files from pending/running tasks and return their content."""
    from pathlib import Path
    from sqlalchemy import select
    from api.models.conversation import AgentTask

    result = await db.execute(
        select(AgentTask).where(
            AgentTask.conversation_id == conversation_id,
            AgentTask.status.in_(["running", "pending"]),
        )
    )
    pending_tasks = result.scalars().all()
    if not pending_tasks:
        return ""

    conv_media = Path(project_fs_path) / ".tmp" / "media" / conversation_id
    parts = await asyncio.to_thread(_read_task_files_sync, str(conv_media))
    if not parts:
        return ""
    return "## Pending Task Files\n\n" + "\n\n".join(parts)


# ── Attachment handling ─────────────────────────────────────────────────
#
# User attachments are uploaded via POST /api/media (stored in the
# conversation's .tmp/media dir), then referenced from the WS message frame.
# The helpers below validate client-supplied refs and re-derive file content
# (inline text / image base64) from disk — content is never persisted in the
# message row, only references.

_MEDIA_URL_MARKER = "/api/media/"
_MAX_INLINE_TEXT_CHARS = 20_000       # inline text cap per attachment
_MAX_VISION_IMAGE_BYTES = 3 * 1024 * 1024   # larger images stay out of context
_REHYDRATE_IMAGE_TURNS = 4            # only the last N attachment turns get vision
_TEXTISH_SUFFIXES = {
    ".txt", ".md", ".csv", ".json", ".log", ".py", ".js", ".ts", ".tsx",
    ".vue", ".html", ".css", ".yaml", ".yml", ".toml", ".xml", ".sh",
    ".sql", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".ini", ".cfg",
}


def _validate_attachment_url(att: dict, project_id: str, conversation_id: str, media_dir: Path) -> Path | None:
    """Return the resolved attachment path, or None.

    Security gate for client-supplied refs: the media URL's project and
    conversation must match the current conversation, and the filename must
    resolve inside the conversation's media dir. The file itself may live in
    the in-memory upload store (user uploads are never written to disk).
    """
    # attachments is checked as a list by callers, but its ELEMENTS are
    # client-supplied too — a non-dict element (str/int/None) would
    # AttributeError on att.get below and take the whole turn down
    # (message consumed but never persisted).
    if not isinstance(att, dict):
        return None
    from api.routers.media import _FILENAME_RE, get_upload
    url = str(att.get("url") or "")
    marker = url.find(_MEDIA_URL_MARKER)
    if marker < 0:
        return None
    segs = url[marker + len(_MEDIA_URL_MARKER):].split("/")
    if len(segs) != 3:
        return None
    pid, cid, fname = segs
    if pid != project_id or cid != conversation_id:
        return None
    if ".." in fname or not _FILENAME_RE.match(fname):
        return None
    base = media_dir.resolve()
    path = (base / fname).resolve()
    if not path.is_relative_to(base):
        return None
    if path.is_file() or get_upload(conversation_id, fname) is not None:
        return path
    return None


def _attachment_ref_text(att: dict, conversation_id: str) -> str:
    """Text representation of an attachment (name + relative path) for the LLM."""
    name = att.get("name", "unknown")
    media_type = att.get("media_type", "")
    size = att.get("size", 0)
    fname = Path(str(att.get("url", ""))).name or name
    return f"Attachment: {name} ({media_type}, {size} bytes) — file path: .tmp/media/{conversation_id}/{fname}"


async def _prepare_attachment(att: dict, media_path: Path, conversation_id: str, data: bytes | None = None) -> dict:
    """Read inline text / image base64 for an attachment.

    Content is re-derived per turn — nothing here is persisted. When the
    attachment is a user upload, `data` carries the in-memory bytes: any
    UTF-8-decodable file (whatever the suffix — .ps1, .bat, ...) gets up to
    _MAX_INLINE_TEXT_CHARS chars inline, images up to _MAX_VISION_IMAGE_BYTES
    get base64 data, binary files degrade to a path reference. Disk files
    (data is None) keep the old behavior: only known text-ish / image
    suffixes are read.
    """
    from api.routers.media import _IMAGE_SUFFIXES, _MIME_BY_SUFFIX
    prepared = {**att, "rel_path": f".tmp/media/{conversation_id}/{media_path.name}"}
    suffix = media_path.suffix.lower()
    if data is None:
        if not media_path.is_file():
            return prepared  # degraded to a path reference
        if suffix in _TEXTISH_SUFFIXES:
            try:
                data = await asyncio.to_thread(media_path.read_bytes)
            except OSError:
                data = None
        elif suffix in _IMAGE_SUFFIXES:
            try:
                data = await asyncio.to_thread(media_path.read_bytes)
            except OSError:
                data = None
    if data is not None:
        if suffix not in _IMAGE_SUFFIXES:
            # Uploads arrive with bytes in hand — inline any UTF-8 file so
            # the agent gets the content without a tool read.
            try:
                text = data.decode("utf-8")
                if len(text) > _MAX_INLINE_TEXT_CHARS:
                    text = text[:_MAX_INLINE_TEXT_CHARS] + "\n[... truncated ...]"
                prepared["inline_text"] = text
            except UnicodeDecodeError:
                pass  # binary (xlsx, zip, ...) — falls back to a path reference
        elif len(data) <= _MAX_VISION_IMAGE_BYTES:
            prepared["image_data"] = base64.b64encode(data).decode("ascii")
            prepared["image_media_type"] = _MIME_BY_SUFFIX.get(suffix, "image/png")
    return prepared


# --- In-flight message injection -------------------------------------------
#
# A user message arriving mid-turn (session already registered) is enqueued as
# an injection the agent consumes at its next step boundary. Shared by the WS
# receive loop and the run_turn claim-window drain, so these live in the turn
# kernel rather than the WS shell.


# messages.agent_slug is String(100); the orphan-persist path writes the raw
# injection agent_id there without resolving it against the agent table.
_AGENT_SLUG_MAX = 100


def _sanitize_agent_slug(value) -> str | None:
    """Clamp a client-supplied agent slug for messages.agent_slug.

    Non-strings become None (no attribution beats wrong attribution); strings
    are truncated to the column width so a hostile/buggy client cannot overflow
    the column and kill the persist with a DataError.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    return value[:_AGENT_SLUG_MAX]


async def _enqueue_injected_message(
    conversation_id: str, session, msg: dict
) -> None:
    """Enqueue a user message as an injection on the running session.

    Replies to the current WS with input_queued (or an error when the
    message fails validation or the queue is full). The agent consumes the
    entry at its next step boundary; the watchdog persists it if the turn
    ends first.
    """
    from agent_core.session import UserInputEntry

    content = msg.get("content", "")
    attachments = msg.get("attachments") or []
    # Split type/length: a non-string must not be reported as an oversize
    # rejection — the two failures have different fixes for the user.
    if not isinstance(content, str):
        await manager.send(conversation_id, {
            "type": "input_rejected", "message_id": None, "content": content,
            "message": "Message content must be text",
        })
        return
    if len(content) > 200_000:
        await manager.send(conversation_id, {
            "type": "input_rejected", "message_id": None, "content": content,
            "message": "Message content exceeds the 200,000 character limit",
        })
        return
    # attachments must be a list — a str/dict slides past len() and then
    # _validate_attachment_url's att.get("url") AttributeErrors, taking the
    # whole message down with it (injection path: consumed but never
    # persisted, silently lost).
    if not isinstance(attachments, list):
        await manager.send(conversation_id, {
            "type": "input_rejected", "message_id": None, "content": content,
            "message": "Message carries invalid attachments",
        })
        return
    if len(attachments) > 10:
        await manager.send(conversation_id, {
            "type": "input_rejected", "message_id": None, "content": content,
            "message": "Message carries more than 10 attachments",
        })
        return
    entry = UserInputEntry(
        message_id=str(_uuid_mod.uuid4()),
        content=content,
        attachments=attachments,
        # Sanitize at the boundary: the orphan-persist watchdog writes this
        # value straight into messages.agent_slug (String(100)) — a raw
        # client value could overflow the column (DataError on strict
        # dialects silently lost the acked message) or spoof attribution.
        agent_id=_sanitize_agent_slug(msg.get("agent_id")),
        config_id=msg.get("config_id"),
    )
    entry.persisted = asyncio.get_running_loop().create_future()
    if not session.enqueue_user_input(entry):
        await manager.send(conversation_id, {
            "type": "input_rejected", "message_id": None, "content": content,
            "message": "Input queue is full. Wait for the agent to finish.",
        })
        return
    # Watchdog: if the turn ends before the agent consumes this entry, it is
    # persisted as an ordinary user message so the user's words are never
    # lost. Watches THIS session — a new turn's session gets its own input
    # queue and could never consume this entry.
    _spawn_background(_guard_injected_message(conversation_id, entry, session))
    await manager.send(conversation_id, {
        "type": "input_queued",
        "message_id": entry.message_id,
        "content": content,
    })


def _injection_settled(entry) -> bool:
    """True when the turn's forward handler already settled this injection's
    persist Future (resolve_input_persisted) — the client received either
    user_message_injected (ok) or input_rejected (failed).

    consumed only flips for ACCEPTED entries, so a rejected one would
    otherwise fall through to the orphan path: a second notification after
    input_rejected, and a row the client was told was rejected.
    """
    return entry.persisted is not None and entry.persisted.done()


async def _guard_injected_message(
    conversation_id: str, entry, session
) -> None:
    """Persist an injected message as an ordinary user message when the turn
    ends before the agent consumed it.

    The agent consumes queued input only at step boundaries; a message sent
    just as the turn is finishing stays queued. This watchdog waits for the
    owning session to be deregistered (the turn ended), and if the entry was
    never consumed, falls back to normal persistence and tells the client
    with input_not_processed. Idempotency comes from the pre-generated
    message_id PK — racing the forward_events persist of the same message is
    safe either way.
    """
    try:
        # The session is deregistered when _handle_message unwinds. Waiting
        # for ANY session would wait on the next turn's session too — it has
        # its own input queue and can never consume this entry, so the
        # orphan would sit until the conversation went fully idle.
        while True:
            if entry.consumed or _injection_settled(entry):
                return
            sess = manager.get_session(conversation_id)
            if sess is None or sess is not session:
                break
            await asyncio.sleep(0.2)
        if entry.consumed or _injection_settled(entry):
            return
        await _persist_orphan_injection(conversation_id, entry)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "Injection watchdog failed for %s message_id=%s",
            conversation_id, entry.message_id, exc_info=True,
        )


async def _persist_orphan_injection(conversation_id: str, entry) -> None:
    """Best-effort persistence of an unconsumed injection, then notify the
    client with input_not_processed."""
    from api.database import AsyncSessionLocal
    from api.models.conversation import Conversation
    from api.paths import resolve_project_fs_path
    from sqlalchemy import select

    async with AsyncSessionLocal() as gdb:
        result = await gdb.execute(
            select(Conversation.project_id)
            .where(Conversation.conversation_id == conversation_id)
        )
        project_id = result.scalar_one_or_none()
        if project_id is None:
            return
        fs_path = await resolve_project_fs_path(str(project_id), gdb)
        if not fs_path:
            return
        # Attachments expire with the turn: this watchdog's persist races the
        # turn's finally drop_uploads, and a lost upload would otherwise fail
        # the whole persist ("Attachment expired") — taking the message text
        # down with it. Filter out unresolvable attachments so the user's
        # words are still persisted; the remaining ones stay attached.
        from api.routers.media import get_upload
        from pathlib import Path as _Path
        media_dir = _Path(fs_path) / ".tmp" / "media" / conversation_id
        survivors = []
        for att in entry.attachments or []:
            path = _validate_attachment_url(att, str(project_id), conversation_id, media_dir)
            if path is None:
                continue
            if get_upload(conversation_id, path.name) is not None or path.is_file():
                survivors.append(att)
        _, persist_err = await _prepare_and_persist_user_message(
            gdb, conversation_id, str(project_id), str(fs_path),
            entry.content, survivors,
            set_title=False, message_id=entry.message_id,
            agent_slug=entry.agent_id,
            # The filter above races the turn's teardown drop_uploads (this
            # persist awaits between the two) — an upload vanishing in that
            # window must not fail the persist and drop the user's words.
            skip_expired_attachments=True,
        )
    await manager.send(conversation_id, {
        "type": "input_not_processed",
        "message_id": entry.message_id,
        "content": entry.content,
        "message": "Agent finished before the message was processed." if persist_err is None else persist_err,
    })


# The dialog's question is quoted verbatim into the recorded row — a
# pathological prompt must not bloat messages (well under the 200k guard).
_SELECTION_QUESTION_MAX = 300


async def _persist_selection_answer(
    conversation_id: str,
    prompt_id: str,
    *,
    question: str | None,
    answer_text: str,
    fallback_note: str | None = None,
) -> str | None:
    """Best-effort persistence of a confirmation-dialog answer as a
    role="user" message row, then broadcast it for live UI display.

    Never raises: a failed write must not block the caller from resolving
    the prompt — the user's answer is already given. The message_id is a
    uuid5 of (conversation_id, prompt_id), so a duplicate response frame
    hits _prepare_and_persist_user_message's IntegrityError-as-success
    branch instead of inserting a second row.
    """
    from api.database import AsyncSessionLocal
    from api.models.conversation import Conversation
    from api.paths import resolve_project_fs_path
    from sqlalchemy import select

    if question:
        q = str(question)
        if len(q) > _SELECTION_QUESTION_MAX:
            q = q[:_SELECTION_QUESTION_MAX] + "…"
        content = f"【确认】{q}：{answer_text}"
    else:
        content = fallback_note or f"【确认】{answer_text}"
    message_id = str(
        _uuid_mod.uuid5(
            _uuid_mod.NAMESPACE_URL,
            f"user_selection:{conversation_id}:{prompt_id}",
        )
    )

    try:
        async with AsyncSessionLocal() as gdb:
            result = await gdb.execute(
                select(Conversation.project_id)
                .where(Conversation.conversation_id == conversation_id)
            )
            project_id = result.scalar_one_or_none()
            if project_id is None:
                return None
            fs_path = await resolve_project_fs_path(str(project_id), gdb)
            if not fs_path:
                return None
            persist_result, persist_err = await _prepare_and_persist_user_message(
                gdb, conversation_id, str(project_id), str(fs_path),
                content, [],
                set_title=False, message_id=message_id,
            )
            if persist_result is None:
                _log.warning(
                    "persist_selection_answer: persist failed conversation=%s prompt_id=%s err=%s",
                    conversation_id, prompt_id, persist_err,
                )
                return None
            sequence_num = persist_result.sequence_num
    except Exception:
        _log.warning(
            "persist_selection_answer: unexpected error conversation=%s prompt_id=%s",
            conversation_id, prompt_id, exc_info=True,
        )
        return None

    try:
        await manager.send(conversation_id, {
            "type": "user_selection_recorded",
            "message_id": message_id,
            "prompt_id": prompt_id,
            "content": content,
            "sequence_num": sequence_num,
        })
    except Exception:
        # The row is durable; the client picks it up on the next history load.
        _log.warning(
            "persist_selection_answer: broadcast failed conversation=%s prompt_id=%s",
            conversation_id, prompt_id, exc_info=True,
        )
    return message_id


async def _save_secret_from_response(
    conversation_id: str, user_id: str, msg: dict
) -> bool:
    """Save a secret value from user_selection_response to project_secrets.

    Returns True on success, False on failure.
    The plaintext is never forwarded to the agent session.
    """
    from api.database import AsyncSessionLocal
    from api.models.conversation import Conversation
    from api.models.project_secret import ProjectSecret
    from api.services.token_vault import encrypt_project_secret, key_hint
    from sqlalchemy import or_, select

    service_key = msg.get("service_key", "")
    # Normalize a missing environment to "" so the unique constraint can
    # enforce uniqueness (SQL Server unique indexes treat NULL as distinct).
    environment = msg.get("environment") or ""
    value = msg.get("value", "")
    if not service_key or not value:
        return False

    try:
        async with AsyncSessionLocal() as db:
            # Look up project_id from the conversation
            result = await db.execute(
                select(Conversation.project_id).where(
                    Conversation.conversation_id == conversation_id
                )
            )
            row = result.first()
            if not row:
                return False
            project_id = str(row[0])

            # Upsert by unique key — must check ALL rows (not just is_active=True)
            # so that a previously soft-deleted row doesn't block the INSERT.
            from datetime import datetime, timezone
            # Match legacy NULL rows too — they predate the "" normalization;
            # SQL Server unique indexes treat NULL as distinct, so both can
            # exist for the same key. Prefer the "" row and collapse stale
            # NULL duplicates onto it.
            if environment:
                env_clause = ProjectSecret.environment == environment
            else:
                env_clause = or_(
                    ProjectSecret.environment.is_(None),
                    ProjectSecret.environment == "",
                )
            existing = await db.execute(
                select(ProjectSecret).where(
                    ProjectSecret.project_id == project_id,
                    ProjectSecret.service_key == service_key,
                    env_clause,
                    ProjectSecret.secret_name == "default",
                ).with_for_update()
            )
            secrets = existing.scalars().all()
            secret = None
            if secrets:
                secret = next(
                    (s for s in secrets if s.environment == environment),
                    secrets[0],
                )
                for stale in secrets:
                    if stale is not secret:
                        await db.delete(stale)
            encrypted = encrypt_project_secret(value, project_id)
            hint = key_hint(value)

            if secret:
                secret.environment = environment  # migrate a lone legacy NULL row to ""
                secret.encrypted_value = encrypted
                secret.key_hint = hint
                secret.updated_by = user_id
                secret.updated_at = datetime.now(timezone.utc)
                secret.is_active = True
            else:
                secret = ProjectSecret(
                    project_id=project_id,
                    service_key=service_key,
                    environment=environment,
                    secret_name="default",
                    encrypted_value=encrypted,
                    key_hint=hint,
                    created_by=user_id,
                )
                db.add(secret)
            await db.commit()
            return True
    except Exception:
        _log.warning("Failed to save secret from user response", exc_info=True)
        return False


async def _save_user_token_from_response(
    user_id: str, msg: dict
) -> bool:
    """Save a secret value from user_selection_response to user_tokens.

    Returns True on success, False on failure.
    The plaintext is never forwarded to the agent session.
    """
    from api.database import AsyncSessionLocal
    from api.models.user import UserToken
    from api.services.token_vault import encrypt, key_hint
    from sqlalchemy import select

    service_key = msg.get("service_key", "")
    value = msg.get("value", "")
    if not service_key or not value:
        return False

    try:
        async with AsyncSessionLocal() as db:
            from datetime import datetime, timezone

            existing = await db.execute(
                select(UserToken).where(
                    UserToken.user_id == user_id,
                    UserToken.service_key == service_key,
                ).with_for_update()
            )
            token = existing.scalar_one_or_none()
            encrypted = encrypt(value, user_id)
            hint = key_hint(value)

            if token:
                token.encrypted_value = encrypted
                token.key_hint = hint
                token.updated_at = datetime.now(timezone.utc)
            else:
                token = UserToken(
                    user_id=user_id,
                    service_key=service_key,
                    encrypted_value=encrypted,
                    key_hint=hint,
                )
                db.add(token)
            await db.commit()
            return True
    except Exception:
        _log.warning("Failed to save user token from user response", exc_info=True)
        return False
