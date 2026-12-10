"""External group → conversation bindings for channel apps."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, String, Unicode, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from ._compat import UTCDateTime, new_uuid as _new_uuid, now_utc as _now_utc


class ChannelBinding(Base):
    """One external group bound to a project conversation.

    ``conversation_id`` is a sticky auto-created binding written back after
    the first inbound message — deliberately has NO foreign key (same
    rationale as conversations.publish_id: hard-deleting a conversation
    must not orphan-fail the binding row; the next message re-binds).
    """
    __tablename__ = "channel_bindings"
    __table_args__ = (
        UniqueConstraint("channel_app_id", "external_group_id", name="uq_channel_binding_group"),
    )

    channel_binding_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    channel_app_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channel_apps.channel_app_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # Denormalized owner (= channel_apps.user_id) so headless turns can
    # resolve credentials/identity without joining the app row.
    user_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # Platform group id: QQ group_openid | WeCom chatid.
    external_group_id: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str | None] = mapped_column(Unicode(255))
    # NULL → the bound conversation's default agent.
    agent_slug: Mapped[str | None] = mapped_column(String(100))
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True)
    inbound_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    trigger_on_mention: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now_utc)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
