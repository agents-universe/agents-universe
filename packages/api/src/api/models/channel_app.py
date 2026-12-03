"""Platform application registrations for QQ / WeCom group channels."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, String, Unicode, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from ._compat import UTCDateTime, new_uuid as _new_uuid, now_utc as _now_utc


class ChannelApp(Base):
    """One QQ or WeCom application (Settings → 外部集成 → 渠道应用).

    User-scoped, one row per (user_id, slug). Multi-field platform secrets
    (QQ: app secret / token / Ed25519 keys; WeCom: corpsecret / receive
    token / encoding_aes_key) live in one AES-256-GCM JSON blob the same
    way email_servers stores its password — only key_hint is ever returned
    by APIs. ``path_secret`` is the unguessable capability segment of the
    public webhook URL (platforms cannot send session cookies).
    """
    __tablename__ = "channel_apps"
    __table_args__ = (
        UniqueConstraint("user_id", "slug", name="uq_channel_apps_user_slug"),
    )

    channel_app_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    # 'qq' | 'wecom'
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str | None] = mapped_column(Unicode(255))
    # Non-secret identifiers, safe to list: QQ AppID / WeCom corpid.
    app_id: Mapped[str | None] = mapped_column(String(100))
    # WeCom self-built app agent id.
    external_agent_id: Mapped[str | None] = mapped_column(String(100))
    path_secret: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    encrypted_credentials: Mapped[str] = mapped_column(String(4000), nullable=False)
    key_hint: Mapped[str | None] = mapped_column(String(10))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_now_utc)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
