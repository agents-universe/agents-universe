"""Conversation, message, and agent task models."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, Integer, String, Text, Unicode, UnicodeText
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import Base
from ._compat import UTCDateTime, new_uuid as _new_uuid, now_utc as _now_utc

if TYPE_CHECKING:
    from .conversation_run import ConversationRun
    from .task_event import TaskEvent


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        # Publish lookups always predicate publish_id first (then one of
        # viewer_id / thread_id) — see services/publish.py.
        Index("ix_conversations_publish_id", "publish_id"),
        # The web UI polls the conversation list every 5s and every
        # project-scoped page lists WHERE project_id=? AND user_id=? AND
        # status='active' — without this those are full table scans (SQL
        # Server does not index FKs automatically, same rationale as
        # ix_messages_conversation_sequence).
        Index("ix_conversations_project_user", "project_id", "user_id"),
    )

    conversation_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.project_id"), nullable=False)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.agent_id"))
    user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    # Origin of the conversation: NULL/"" = ordinary sidebar conversation;
    # "publish" = public-initiated (embedded page or external API), filtered
    # from the user's sidebar.
    source: Mapped[str | None] = mapped_column(String(20))
    # Isolation scoping for source='publish' rows: which publish owns the
    # conversation and which viewer (embedded page) or client thread (API
    # stream) it belongs to. NULL = legacy shared rows, unreachable by the
    # publish lookups. No FK: delete_publish hard-deletes the publish row
    # and its conversations must survive (same rationale as
    # AgentPublish.model_config_id).
    publish_id: Mapped[str | None] = mapped_column(String(36))
    viewer_id: Mapped[str | None] = mapped_column(String(100))
    thread_id: Mapped[str | None] = mapped_column(String(100))
    title: Mapped[str | None] = mapped_column(Unicode(255))
    status: Mapped[str] = mapped_column(String(50), default="active")
    token_budget: Mapped[int] = mapped_column(Integer, default=128000)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    # Last turn's context occupancy and the model window that reported it —
    # what the frontend context meter restores after a reload. Nullable: NULL
    # until the conversation's first completed LLM call.
    context_tokens: Mapped[int | None] = mapped_column(Integer)
    context_window: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now_utc)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    messages: Mapped[list["Message"]] = relationship(back_populates="conversation", order_by="Message.sequence_num", cascade="all, delete-orphan")
    tasks: Mapped[list["AgentTask"]] = relationship(back_populates="conversation", cascade="all, delete-orphan")
    task_events: Mapped[list["TaskEvent"]] = relationship(back_populates="conversation", cascade="all, delete-orphan")
    runs: Mapped[list["ConversationRun"]] = relationship(back_populates="conversation", cascade="all, delete-orphan")


class Message(Base):
    __tablename__ = "messages"

    # every turn queries history/Max(sequence_num) scoped to one
    # conversation — without this index those are full table scans on the
    # largest table in the DB (SQL Server doesn't index FKs automatically).
    __table_args__ = (
        Index("ix_messages_conversation_sequence", "conversation_id", "sequence_num"),
    )

    message_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(UnicodeText, nullable=False)
    # Agent that produced (assistant) or was addressed by (user) this
    # message. @-mention turns run a different agent than the conversation
    # default - without per-message attribution the UI cannot tell who said
    # what after a reload. Slug, not agents.agent_id FK: the turn resolves
    # agents by slug from definition files, and project-scoped agents shadow
    # global ones by slug (no cross-dialect FK needed).
    agent_slug: Mapped[str | None] = mapped_column(String(100))
    # Model that actually produced this reply (auto routing resolves a model
    # per turn; explicit selection stores the chosen model_id). NULL for
    # legacy rows written before this column existed.
    model_name: Mapped[str | None] = mapped_column(String(100))
    tool_calls: Mapped[str | None] = mapped_column(UnicodeText)      # JSON
    # Extended-thinking / reasoning text streamed before this reply (capped
    # head+tail by the persist path). Plain text, not JSON; NULL for
    # non-thinking replies and rows written before this column existed.
    thinking: Mapped[str | None] = mapped_column(UnicodeText)
    knowledge_refs: Mapped[str | None] = mapped_column(UnicodeText)  # JSON
    token_count: Mapped[int | None] = mapped_column(Integer)
    sequence_num: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now_utc)

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class AgentTask(Base):
    __tablename__ = "agent_tasks"

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.conversation_id"), nullable=False)
    parent_task_id: Mapped[str | None] = mapped_column(ForeignKey("agent_tasks.task_id"))
    sequence_num: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    title: Mapped[str] = mapped_column(Unicode(500), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending")
    tools_needed: Mapped[str | None] = mapped_column(String(500))   # JSON array
    depends_on: Mapped[str | None] = mapped_column(String(500))     # JSON array
    estimated_complexity: Mapped[str | None] = mapped_column(String(20))
    actual_model: Mapped[str | None] = mapped_column(String(100))
    result_summary: Mapped[str | None] = mapped_column(Unicode(2000))
    error_message: Mapped[str | None] = mapped_column(Unicode(2000))
    current_step: Mapped[str | None] = mapped_column(Unicode(500))
    next_step: Mapped[str | None] = mapped_column(Unicode(500))
    progress_completed: Mapped[int | None] = mapped_column(Integer)
    progress_total: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now_utc)

    conversation: Mapped["Conversation"] = relationship(back_populates="tasks")
    subtasks: Mapped[list["AgentTask"]] = relationship(
        back_populates="parent",
        cascade="all, delete-orphan",
        foreign_keys="[AgentTask.parent_task_id]",
    )
    parent: Mapped["AgentTask | None"] = relationship(
        back_populates="subtasks",
        remote_side=[task_id],
    )


class ConversationContinuation(Base):
    """In-conversation auto-continuation driven by /loop or /goal.

    One row per conversation is ever active (starting one kind stops the
    other) — the in-process engine (services/continuation.py) keys its
    asyncio task off conversation_id and treats any non-'active' status as
    its stop signal. Like the cron scheduler this assumes a single replica.
    """

    __tablename__ = "conversation_continuations"
    __table_args__ = (
        # The engine's per-conversation row lookup (active row or the
        # status query behind GET /conversations/{id}/continuation).
        Index("ix_conversation_continuations_conv_status", "conversation_id", "status"),
    )

    continuation_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=_new_uuid
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.conversation_id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # loop|goal
    # Loop: the prompt re-fed each iteration. Goal: the goal text itself.
    prompt: Mapped[str] = mapped_column(UnicodeText, nullable=False)
    # None = auto pacing (re-fire as soon as the previous turn finishes).
    interval_seconds: Mapped[int | None] = mapped_column(Integer)
    max_iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    iterations_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # active|stopped|completed|failed — anything but 'active' stops the engine.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    last_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    next_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_by: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now_utc)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
