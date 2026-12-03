"""Inbound group-message pipeline for QQ / WeCom channel webhooks.

After ``routers/channel_webhooks.py`` verifies the platform signature and
parses the event, everything else lives here: resolve the sticky
channel-bound conversation, persist the sender-prefixed message, and —
when the bot was @-mentioned — run one headless ``run_turn`` and push the
reply back to the platform.

Design mirrors ``scheduled_runs._run_agent_target``: ``claim_turn`` for
per-conversation serialization (busy → skip, never queue), the shared
``agent_turn_slot_guard`` LLM slot cap, a DB-only transport that captures
``stream_end.message_id``, and a ``conversation_updated`` nudge so an open
UI reloads the transcript. The webhook returns 200 before the LLM runs
(platforms retry slow callbacks); the turn is spawned as a background task.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.database import AsyncSessionLocal
from api.models.channel_app import ChannelApp
from api.models.channel_binding import ChannelBinding
from api.services.agent_turn import Transport
from api.services.channel_clients import (
    QQClient,
    WeComClient,
    ChannelSendError,
)
from api.services.scheduled_runs import (
    _last_reply,
    agent_turn_slot_guard,
)
from api.services.token_vault import decrypt_or_none

_log = logging.getLogger("agents_universe.channels")

# Bounds inbound webhook handling (the LLM side is capped separately by
# agent_turn_slot_guard). Lazy: an asyncio primitive binds to its loop.
_inbound_semaphore: asyncio.Semaphore | None = None
_INBOUND_LIMIT = 4

# Strong refs for spawned turn tasks (asyncio does not keep them alive).
_background_tasks: set[asyncio.Task] = set()

# Leading @-mention tokens (half-width and full-width @), e.g. "@机器人 ".
_MENTION_RE = re.compile(r"^[＠@][^\s＠@]{1,64}[\s:：]*")


def inbound_semaphore() -> asyncio.Semaphore:
    global _inbound_semaphore
    if _inbound_semaphore is None:
        _inbound_semaphore = asyncio.Semaphore(_INBOUND_LIMIT)
    return _inbound_semaphore


def strip_leading_mention(content: str) -> tuple[str, bool]:
    """Remove leading ``@name`` tokens; returns (text, had_mention)."""
    had = False
    text = content or ""
    while True:
        match = _MENTION_RE.match(text)
        if not match:
            break
        text = text[match.end():]
        had = True
    return text.lstrip(), had


@dataclass(frozen=True)
class InboundEvent:
    """One parsed platform callback, already signature-verified."""

    platform: str                    # 'qq' | 'wecom'
    channel_app_id: str
    external_group_id: str
    sender_name: str
    content: str                     # raw text from the platform
    is_mention: bool
    platform_msg_id: str | None = None
    group_display_name: str | None = None


class ChannelTransport(Transport):
    """DB-only transport: records the terminal frames, no client attached.

    stream_end selection mirrors ``scheduled_runs._NullTransport`` — a real
    id-bearing frame wins and is never overwritten by later synthetic ones.
    """

    def __init__(self) -> None:
        self.stream_end: dict | None = None
        self.error: str | None = None

    async def send(self, conversation_id: str, data: dict) -> bool:
        if data.get("type") == "stream_end":
            recorded = self.stream_end or {}
            recorded_real = bool(recorded.get("message_id")) and not recorded.get("injection")
            frame_real = bool(data.get("message_id")) and not data.get("injection")
            if frame_real and not recorded_real:
                self.stream_end = data
            elif self.stream_end is None:
                self.stream_end = data
        elif data.get("type") == "error":
            self.error = data.get("message")
        return False


def _platform_label(platform: str) -> str:
    return "QQ群" if platform == "qq" else "企微群"


async def resolve_or_create_conversation(
    db: AsyncSession, app_row: ChannelApp, binding: ChannelBinding, title: str
) -> str | None:
    """Sticky conversation for this binding; auto-created on first message.

    Same find-then-insert convergence as ``get_or_create_publish_conversation``
    (no unique constraint; later calls prefer the row the binding points at).
    """
    from api.models.agent import Agent
    from api.models.conversation import Conversation

    if binding.conversation_id:
        conv = (
            await db.execute(
                select(Conversation).where(
                    Conversation.conversation_id == binding.conversation_id,
                    Conversation.status == "active",
                )
            )
        ).scalar_one_or_none()
        if conv is not None:
            return str(conv.conversation_id)

    agent_id = None
    if binding.agent_slug:
        agent = (
            await db.execute(select(Agent).where(Agent.slug == binding.agent_slug))
        ).scalars().first()
        # A project-scoped agent row is valid only within its own project
        # (mirror scheduled_runs._resolve_conversation): leave unbound
        # rather than drag a foreign project's FK into this conversation.
        if agent is not None and (
            agent.project_id is None or agent.project_id == binding.project_id
        ):
            agent_id = str(agent.agent_id)

    conv = Conversation(
        project_id=binding.project_id,
        user_id=app_row.user_id,
        agent_id=agent_id,
        source="channel",
        title=title,
    )
    db.add(conv)
    await db.commit()
    conversation_id = str(conv.conversation_id)
    binding.conversation_id = conversation_id
    await db.commit()
    return conversation_id


async def handle_inbound_event(
    app, event: InboundEvent, *, spawn_turn: bool = True
) -> tuple[str, asyncio.Task | None]:
    """Process one verified inbound event.

    Returns ``(outcome, task)`` where outcome is one of:

    * ``"ignored"``    — no enabled binding (never persisted)
    * ``"persisted"``  — message stored, no LLM turn
    * ``"scheduled"``  — mention spawned as a background turn (spawn_turn=True)
    * ``"replied"``    — mention turn ran inline (spawn_turn=False; tests)
    * ``"skipped"``    — mention turn found the conversation busy
    * ``"failed"``     — mention turn errored before a reply was sent

    ``inbound_enabled`` gates persist-only traffic; ``trigger_on_mention``
    gates the LLM. The mention path always persists its trigger message —
    ``run_turn`` writes it as the turn's user row.
    """
    async with AsyncSessionLocal() as db:
        app_row = (
            await db.execute(
                select(ChannelApp).where(
                    ChannelApp.channel_app_id == event.channel_app_id,
                    ChannelApp.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
        if app_row is None:
            return "ignored", None

        binding = (
            await db.execute(
                select(ChannelBinding).where(
                    ChannelBinding.channel_app_id == event.channel_app_id,
                    ChannelBinding.external_group_id == event.external_group_id,
                    ChannelBinding.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
        if binding is None:
            return "ignored", None

        title = (
            f"{_platform_label(event.platform)} · "
            f"{event.group_display_name or event.external_group_id}"
        )
        conversation_id = await resolve_or_create_conversation(
            db, app_row, binding, title
        )
        if conversation_id is None:
            return "ignored", None

        want_turn = bool(event.is_mention and binding.trigger_on_mention)
        want_persist = bool(binding.inbound_enabled)
        if not want_turn and not want_persist:
            return "ignored", None

        # Snapshot what the background turn needs — the session closes below.
        snapshot = (
            app_row.user_id,
            binding.project_id,
            binding.agent_slug,
            conversation_id,
            app_row.platform,
            app_row.channel_app_id,
        )

        if not want_turn:
            outcome = await _persist_inbound(
                db, event, conversation_id=conversation_id,
                project_id=binding.project_id,
            )
            return outcome, None

        if not spawn_turn:
            outcome = await _run_mention_turn(app, event, snapshot)
            return outcome, None

        task = asyncio.create_task(
            _run_mention_turn(app, event, snapshot), name=f"channel-turn-{conversation_id}"
        )
        _background_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            _background_tasks.discard(t)
            log_background_failure(t)

        task.add_done_callback(_done)
        return "scheduled", task


async def _persist_inbound(
    db: AsyncSession, event: InboundEvent, *, conversation_id: str, project_id: str
) -> str:
    """Store a non-mention group message with the ``[sender]`` prefix."""
    from api.paths import resolve_project_fs_path
    from api.services.agent_turn import _prepare_and_persist_user_message

    text = (event.content or "").strip()
    if not text:
        return "ignored"
    fs_path = await resolve_project_fs_path(project_id, db)
    content = f"[{event.sender_name}] {text}"
    _, err = await _prepare_and_persist_user_message(
        db,
        conversation_id,
        project_id,
        fs_path,
        content,
        [],
        set_title=False,
    )
    if err:
        _log.warning(
            "channel inbound persist failed for %s: %s", conversation_id, err
        )
        return "failed"
    await _nudge_ui(conversation_id)
    return "persisted"


async def _run_mention_turn(
    app, event: InboundEvent, snapshot: tuple
) -> str:
    """Headless ``run_turn`` for one @-mention, then reply to the platform.

    ``snapshot`` = (owner_id, project_id, agent_slug, conversation_id,
    platform, channel_app_id) taken while the pipeline session was open.
    """
    from api.services.agent_turn import run_turn
    from api.websocket.manager import manager

    (
        owner_id, project_id, agent_slug, conversation_id,
        platform, channel_app_id,
    ) = snapshot

    stripped, _had = strip_leading_mention(event.content)
    # "@bot" with no body still deserves a turn — fall back to the raw text.
    trigger_text = stripped or (event.content or "").strip() or "(无内容)"
    trigger_content = f"[{event.sender_name}] {trigger_text}"

    sem = agent_turn_slot_guard()
    await sem.acquire()
    try:
        if not await manager.claim_turn(conversation_id):
            # Busy (human mid-turn or another group message) — do not
            # interleave; a re-@ retries naturally. Persist so the
            # trigger message is not lost from the transcript.
            async with AsyncSessionLocal() as db:
                from api.paths import resolve_project_fs_path
                from api.services.agent_turn import (
                    _prepare_and_persist_user_message,
                )

                fs_path = await resolve_project_fs_path(project_id, db)
                _, err = await _prepare_and_persist_user_message(
                    db, conversation_id, project_id, fs_path,
                    trigger_content, [], set_title=False,
                )
                if err:
                    _log.warning(
                        "channel busy-skip persist failed: %s", err
                    )
            _log.info(
                "channel turn skipped (busy): conv=%s group=%s",
                conversation_id, event.external_group_id,
            )
            return "skipped"

        manager.ensure_abort_event(conversation_id)
        manager.reset_abort(conversation_id)
        transport = ChannelTransport()
        await run_turn(
            conversation_id,
            ws=SimpleNamespace(app=app),
            msg={"content": trigger_content, "agent_id": agent_slug},
            user_id=owner_id,
            transport=transport,
            interactive=False,
            actor_user_id=owner_id,
        )

        async with AsyncSessionLocal() as db:
            text, failure = await _last_reply(db, transport)  # type: ignore[arg-type]
        if transport.error or failure or not text:
            _log.warning(
                "channel turn produced no sendable reply (err=%s failure=%s)",
                transport.error, failure,
            )
            await _nudge_ui(conversation_id)
            return "failed"

        try:
            await _send_reply(
                channel_app_id=channel_app_id,
                owner_id=owner_id,
                platform=platform,
                group_id=event.external_group_id,
                content=text,
                msg_id=event.platform_msg_id,
            )
        except ChannelSendError as exc:
            # Reply is persisted in the conversation regardless — the group
            # just does not see it; log scrubbed, never raise into the task.
            _log.warning("channel reply send failed: %s", exc)
            await _nudge_ui(conversation_id)
            return "failed"

        await _nudge_ui(conversation_id)
        return "replied"
    finally:
        sem.release()


async def _send_reply(
    *, channel_app_id: str, owner_id: str, platform: str, group_id: str,
    content: str, msg_id: str | None,
) -> None:
    """Decrypt app credentials and push the reply to the platform."""
    async with AsyncSessionLocal() as db:
        app_row = (
            await db.execute(
                select(ChannelApp).where(ChannelApp.channel_app_id == channel_app_id)
            )
        ).scalar_one_or_none()
        if app_row is None:
            raise ChannelSendError("channel app disappeared")
        raw = decrypt_or_none(app_row.encrypted_credentials, owner_id)
        if not raw:
            raise ChannelSendError("channel credentials are corrupted")
        try:
            creds = json.loads(raw)
        except ValueError:
            raise ChannelSendError("channel credentials are corrupted") from None

        if platform == "qq":
            client = QQClient(
                app_row.app_id or "",
                creds.get("secret", ""),
                creds.get("token", ""),
            )
            await client.send_group_message(group_id, content, msg_id=msg_id)
        else:
            client = WeComClient(
                app_row.app_id or "",
                creds.get("corpsecret", ""),
                app_row.external_agent_id or "",
            )
            await client.appchat_send(group_id, content)


async def _nudge_ui(conversation_id: str) -> None:
    """Tell any open tab to reload the transcript (scheduled_runs pattern)."""
    from api.websocket.manager import manager

    try:
        await manager.send(conversation_id, {"type": "conversation_updated"})
    except Exception:
        _log.warning(
            "conversation_updated nudge failed for %s",
            conversation_id, exc_info=True,
        )


def log_background_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        _log.error("Channel turn task failed: %s", exc, exc_info=exc)
