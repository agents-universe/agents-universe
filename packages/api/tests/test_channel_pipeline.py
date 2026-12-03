"""Channel inbound pipeline: sticky conversation, persist-vs-trigger, busy skip.

The platform send and the LLM kernel are stubbed — these tests own the
decision logic in ``services/channel_pipeline.py``.
"""
from __future__ import annotations

import base64
import os
import uuid

from sqlalchemy import select

from api.database import AsyncSessionLocal
from api.models.channel_binding import ChannelBinding
from api.models.conversation import Conversation, Message
from api.services.channel_pipeline import (
    InboundEvent,
    handle_inbound_event,
    strip_leading_mention,
)


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _setup(client, make_project):
    """Create app + binding; returns (app_row_json, binding_json, project)."""
    resp = await client.post(
        "/api/channel/apps",
        json={
            "platform": "qq",
            "slug": _unique("app"),
            "app_id": "102000000",
            "secret": "s3cret-value",
            "token": "tok-value",
            "public_key": base64.b64encode(os.urandom(32)).decode().rstrip("="),
        },
    )
    assert resp.status_code == 200, resp.text
    app = resp.json()
    project = await make_project()
    resp = await client.post(
        "/api/channel/bindings",
        json={
            "channel_app_id": app["channel_app_id"],
            "project_id": str(project.project_id),
            "external_group_id": _unique("group"),
            "display_name": "测试群",
            "agent_slug": None,
            "inbound_enabled": True,
            "trigger_on_mention": True,
            "enabled": True,
        },
    )
    assert resp.status_code == 200, resp.text
    return app, resp.json(), project


def _event(app: dict, binding: dict, *, content: str, mention: bool,
           sender: str = "张三") -> InboundEvent:
    return InboundEvent(
        platform="qq",
        channel_app_id=app["channel_app_id"],
        external_group_id=binding["external_group_id"],
        sender_name=sender,
        content=content,
        is_mention=mention,
        platform_msg_id="msg-123",
        group_display_name="测试群",
    )


async def _messages(conversation_id: str) -> list[Message]:
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.sequence_num)
            )
        ).scalars().all()
        return list(rows)


async def _binding_row(binding_id: str) -> ChannelBinding:
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(ChannelBinding).where(
                    ChannelBinding.channel_binding_id == binding_id
                )
            )
        ).scalar_one()
        await db.refresh(row)
        return row


def test_strip_leading_mention():
    assert strip_leading_mention("@机器人 你好") == ("你好", True)
    assert strip_leading_mention("＠bot: 问题") == ("问题", True)
    assert strip_leading_mention("@a @b 双提及") == ("双提及", True)
    assert strip_leading_mention("普通消息") == ("普通消息", False)
    assert strip_leading_mention("@bot") == ("", True)


async def test_non_mention_persists_without_llm(client, make_project, monkeypatch):
    app, binding, _project = await _setup(client, make_project)

    ran = []
    monkeypatch.setattr(
        "api.services.agent_turn.run_turn",
        lambda *a, **k: ran.append((a, k)),
    )
    outcome, task = await handle_inbound_event(
        None, _event(app, binding, content="大家好", mention=False),
        spawn_turn=False,
    )
    assert outcome == "persisted"
    assert task is None
    assert ran == []

    row = await _binding_row(binding["channel_binding_id"])
    assert row.conversation_id is not None
    msgs = await _messages(row.conversation_id)
    assert len(msgs) == 1
    assert msgs[0].role == "user"
    assert msgs[0].content == "[张三] 大家好"


async def test_mention_runs_turn_and_sends_reply(client, make_project, monkeypatch):
    app, binding, _project = await _setup(client, make_project)

    captured = {}

    async def fake_run_turn(conversation_id, ws, msg, user_id, **kwargs):
        captured["conversation_id"] = conversation_id
        captured["msg"] = msg
        captured["user_id"] = user_id
        captured["interactive"] = kwargs.get("interactive")
        captured["actor"] = kwargs.get("actor_user_id")
        captured["transport"] = kwargs.get("transport")

    async def fake_last_reply(db, transport):
        return "这是群助手的回复", None

    sent = {}

    async def fake_send_reply(**kwargs):
        sent.update(kwargs)

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr("api.services.channel_pipeline._last_reply", fake_last_reply)
    monkeypatch.setattr("api.services.channel_pipeline._send_reply", fake_send_reply)

    outcome, _ = await handle_inbound_event(
        None, _event(app, binding, content="@机器人 部署流程是什么？", mention=True),
        spawn_turn=False,
    )
    assert outcome == "replied"
    # Mention stripped; sender prefix kept.
    assert captured["msg"]["content"] == "[张三] 部署流程是什么？"
    assert captured["interactive"] is False
    assert captured["user_id"] == "test-user"  # auth-bypass owner
    assert captured["transport"].stream_end is None  # fake never streamed
    # Reply routed back to the platform group.
    assert sent["group_id"] == binding["external_group_id"]
    assert sent["content"] == "这是群助手的回复"
    assert sent["msg_id"] == "msg-123"
    assert sent["platform"] == "qq"


async def test_busy_claim_skips_but_persists(client, make_project, monkeypatch):
    app, binding, _project = await _setup(client, make_project)

    ran = []
    monkeypatch.setattr(
        "api.services.agent_turn.run_turn",
        lambda *a, **k: ran.append(1),
    )
    from api.websocket.manager import manager

    async def _busy(conversation_id):
        return False

    monkeypatch.setattr(manager, "claim_turn", _busy)

    outcome, _ = await handle_inbound_event(
        None, _event(app, binding, content="@机器人 有人在吗", mention=True),
        spawn_turn=False,
    )
    assert outcome == "skipped"
    assert ran == []
    # The trigger message still lands in the transcript.
    row = await _binding_row(binding["channel_binding_id"])
    msgs = await _messages(row.conversation_id)
    assert any(m.content == "[张三] 有人在吗" for m in msgs)


async def test_unbound_group_is_ignored(client, make_project, monkeypatch):
    app, binding, _project = await _setup(client, make_project)
    ran = []
    monkeypatch.setattr(
        "api.services.agent_turn.run_turn", lambda *a, **k: ran.append(1)
    )
    event = _event(app, binding, content="hi", mention=False)
    event = InboundEvent(
        platform=event.platform,
        channel_app_id=event.channel_app_id,
        external_group_id="some-other-group",
        sender_name=event.sender_name,
        content=event.content,
        is_mention=event.is_mention,
    )
    outcome, _ = await handle_inbound_event(None, event, spawn_turn=False)
    assert outcome == "ignored"
    assert ran == []


async def test_sticky_conversation_reused_and_source_channel(
    client, make_project, monkeypatch
):
    app, binding, _project = await _setup(client, make_project)
    monkeypatch.setattr(
        "api.services.agent_turn.run_turn", lambda *a, **k: None
    )

    await handle_inbound_event(
        None, _event(app, binding, content="第一条", mention=False),
        spawn_turn=False,
    )
    first = (await _binding_row(binding["channel_binding_id"])).conversation_id
    assert first is not None

    await handle_inbound_event(
        None, _event(app, binding, content="第二条", mention=False),
        spawn_turn=False,
    )
    second = (await _binding_row(binding["channel_binding_id"])).conversation_id
    assert second == first

    async with AsyncSessionLocal() as db:
        conv = (
            await db.execute(
                select(Conversation).where(Conversation.conversation_id == first)
            )
        ).scalar_one()
        assert conv.source == "channel"
        assert conv.status == "active"
        # Owner is the app owner so run_turn's ownership checks pass.
        assert conv.user_id == "test-user"
        assert conv.title.startswith("QQ群 ·")

    msgs = await _messages(first)
    assert [m.content for m in msgs] == ["[张三] 第一条", "[张三] 第二条"]


async def test_spawn_turn_returns_task(client, make_project, monkeypatch):
    """spawn_turn=True hands back a background task (webhook fast-path)."""
    app, binding, _project = await _setup(client, make_project)

    async def fake_run_turn(*a, **k):
        return None

    async def fake_last_reply(db, transport):
        return "ok", None

    async def fake_send_reply(**kwargs):
        return None

    monkeypatch.setattr("api.services.agent_turn.run_turn", fake_run_turn)
    monkeypatch.setattr("api.services.channel_pipeline._last_reply", fake_last_reply)
    monkeypatch.setattr("api.services.channel_pipeline._send_reply", fake_send_reply)

    outcome, task = await handle_inbound_event(
        None, _event(app, binding, content="@bot 你好", mention=True),
        spawn_turn=True,
    )
    assert outcome == "scheduled"
    assert task is not None

    await task
    assert task.done() and task.exception() is None
