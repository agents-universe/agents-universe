"""Channel application CRUD + connection test (Settings → 外部集成).

User-scoped rows in ``channel_apps`` (one QQ / WeCom application each).
Multi-field platform secrets are stored as one AES-256-GCM JSON blob
(token_vault, user_id-derived key) and never leave the server: list
responses carry only key_hint, test errors are scrubbed of every secret,
and the webhook URL is the only place ``path_secret`` is echoed (it is
the owner's capability URL to paste into the platform console).
"""
from __future__ import annotations

import json
import logging
import re
import secrets as py_secrets

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import get_settings
from api.database import get_db
from api.dependencies.auth import UserInfo, get_current_user
from api.errors import api_error
from api.models.channel_app import ChannelApp
from api.services.token_vault import decrypt_or_none, encrypt, key_hint

router = APIRouter(prefix="/api/channel/apps", tags=["channel-apps"])

_log = logging.getLogger("agents_universe.channel_apps")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PLATFORMS = ("qq", "wecom")


def _redact(text: str, *secrets_: str) -> str:
    for secret in secrets_:
        if not secret:
            continue
        text = text.replace(secret, "[REDACTED]")
    return text


class ChannelAppBody(BaseModel):
    platform: str
    slug: str = Field(max_length=100)
    display_name: str | None = Field(None, max_length=255)
    # Non-secret identifiers: QQ AppID / WeCom corpid.
    app_id: str | None = Field(None, max_length=100)
    # WeCom self-built app agent id.
    external_agent_id: str | None = Field(None, max_length=100)
    # Platform secrets. None on PUT => keep the stored value; required on POST.
    secret: str | None = Field(None, max_length=2800)            # QQ app secret
    token: str | None = Field(None, max_length=2800)             # QQ bot token
    public_key: str | None = Field(None, max_length=500)         # QQ Ed25519 pubkey (b64)
    corpsecret: str | None = Field(None, max_length=2800)        # WeCom corpsecret
    receive_token: str | None = Field(None, max_length=500)      # WeCom callback token
    encoding_aes_key: str | None = Field(None, max_length=500)   # WeCom AES key
    enabled: bool = True

    @field_validator("slug")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError("slug must match ^[a-z0-9][a-z0-9-]*$")
        return value

    @field_validator("platform")
    @classmethod
    def _check_platform(cls, value: str) -> str:
        if value not in _PLATFORMS:
            raise ValueError(f"platform must be one of {', '.join(_PLATFORMS)}")
        return value


def _creds_dict(body: ChannelAppBody) -> dict:
    """The secret fields this platform needs (all required on create)."""
    if body.platform == "qq":
        return {
            "secret": body.secret or "",
            "token": body.token or "",
            "public_key": body.public_key or "",
        }
    return {
        "corpsecret": body.corpsecret or "",
        "receive_token": body.receive_token or "",
        "encoding_aes_key": body.encoding_aes_key or "",
    }


def _primary_secret(body: ChannelAppBody) -> str:
    if body.platform == "qq":
        return body.secret or ""
    return body.corpsecret or ""


def _to_public(row: ChannelApp, hook_url: str | None = None) -> dict:
    """Serialize a row for API responses — never includes credentials."""
    payload = {
        "channel_app_id": row.channel_app_id,
        "platform": row.platform,
        "slug": row.slug,
        "display_name": row.display_name,
        "app_id": row.app_id,
        "external_agent_id": row.external_agent_id,
        "key_hint": row.key_hint,
        "enabled": row.enabled,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if hook_url is not None:
        payload["hook_url"] = hook_url
    return payload


def _hook_url_for(row: ChannelApp) -> str:
    base = get_settings().app_base_url.rstrip("/")
    return f"{base}/api/channels/hooks/{row.platform}/{row.path_secret}"


async def _get_owned(db: AsyncSession, user_id: str, app_id: str) -> ChannelApp:
    result = await db.execute(
        select(ChannelApp).where(
            ChannelApp.channel_app_id == app_id,
            ChannelApp.user_id == user_id,
        )
    )
    row = result.scalar_one_or_none()
    if not row:
        raise api_error(404, "CHANNEL_APP_NOT_FOUND", "Channel app not found")
    return row


def _require_create_secrets(body: ChannelAppBody) -> None:
    if body.platform == "qq":
        missing = [
            name for name, value in (
                ("app_id", body.app_id),
                ("secret", body.secret),
                ("public_key", body.public_key),
            ) if not value
        ]
    else:
        missing = [
            name for name, value in (
                ("app_id (corpid)", body.app_id),
                ("external_agent_id", body.external_agent_id),
                ("corpsecret", body.corpsecret),
                ("receive_token", body.receive_token),
                ("encoding_aes_key", body.encoding_aes_key),
            ) if not value
        ]
    if missing:
        raise api_error(
            400, "CHANNEL_APP_SECRETS_REQUIRED",
            f"Missing required fields: {', '.join(missing)}",
        )


@router.get("")
async def list_channel_apps(
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    result = await db.execute(
        select(ChannelApp)
        .where(ChannelApp.user_id == current_user.user_id)
        .order_by(ChannelApp.slug)
    )
    return [
        _to_public(row, hook_url=_hook_url_for(row))
        for row in result.scalars().all()
    ]


@router.post("")
async def create_channel_app(
    body: ChannelAppBody = ...,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    _require_create_secrets(body)
    user_id = current_user.user_id
    creds = _creds_dict(body)
    row = ChannelApp(
        user_id=user_id,
        platform=body.platform,
        slug=body.slug,
        display_name=body.display_name or body.slug,
        app_id=body.app_id,
        external_agent_id=body.external_agent_id,
        path_secret=py_secrets.token_urlsafe(24),
        encrypted_credentials=encrypt(json.dumps(creds), user_id),
        key_hint=key_hint(_primary_secret(body)),
        enabled=body.enabled,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise api_error(
            409, "CHANNEL_APP_EXISTS",
            f"Channel app slug already exists: {body.slug}",
        )
    await db.refresh(row)
    # The hook URL (with path_secret) is returned exactly once here so the
    # owner can paste it into the platform console; list responses carry it
    # too because it is the owner's own capability URL, never a credential.
    return _to_public(row, hook_url=_hook_url_for(row))


@router.put("/{channel_app_id}")
async def update_channel_app(
    body: ChannelAppBody = ...,
    channel_app_id: str = Path(max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    row = await _get_owned(db, current_user.user_id, channel_app_id)
    user_id = current_user.user_id

    if body.slug != row.slug or body.platform != row.platform:
        dup = await db.execute(
            select(ChannelApp).where(
                ChannelApp.user_id == user_id,
                ChannelApp.slug == body.slug,
            )
        )
        if dup.scalar_one_or_none() is not None:
            raise api_error(
                409, "CHANNEL_APP_EXISTS",
                f"Channel app slug already exists: {body.slug}",
            )

    # Merge secrets: None => keep the stored value (UI sends fields empty).
    existing_raw = decrypt_or_none(row.encrypted_credentials, user_id)
    if existing_raw is None:
        raise api_error(
            400, "CHANNEL_APP_CREDS_CORRUPTED",
            "Stored credentials are corrupted — delete and re-save the app",
        )
    try:
        existing_creds = json.loads(existing_raw)
    except ValueError:
        raise api_error(
            400, "CHANNEL_APP_CREDS_CORRUPTED",
            "Stored credentials are corrupted — delete and re-save the app",
        ) from None

    incoming = _creds_dict(body)
    # A partial PUT (platform kept) only overrides the fields it sent.
    merged = dict(existing_creds)
    for key, value in incoming.items():
        if value:
            merged[key] = value
    # Platform switch (rare): the new platform's fields must all be present.
    if body.platform != row.platform:
        missing = [k for k, v in incoming.items() if not v]
        if missing:
            raise api_error(
                400, "CHANNEL_APP_SECRETS_REQUIRED",
                f"Switching platform requires: {', '.join(missing)}",
            )
        merged = incoming

    primary = merged.get("secret") or merged.get("corpsecret") or ""
    row.platform = body.platform
    row.slug = body.slug
    row.display_name = body.display_name or body.slug
    row.app_id = body.app_id
    row.external_agent_id = body.external_agent_id
    row.encrypted_credentials = encrypt(json.dumps(merged), user_id)
    row.key_hint = key_hint(primary) if primary else row.key_hint
    row.enabled = body.enabled

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise api_error(
            409, "CHANNEL_APP_EXISTS",
            f"Channel app slug already exists: {body.slug}",
        )
    await db.refresh(row)
    return _to_public(row, hook_url=_hook_url_for(row))


@router.delete("/{channel_app_id}")
async def delete_channel_app(
    channel_app_id: str = Path(max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    row = await _get_owned(db, current_user.user_id, channel_app_id)
    from api.models.channel_binding import ChannelBinding

    bindings = (
        await db.execute(
            select(ChannelBinding).where(
                ChannelBinding.channel_app_id == channel_app_id
            )
        )
    ).scalars().all()
    for binding in bindings:
        await db.delete(binding)
    # Flush before deleting the app: without a mapper relationship SQLAlchemy
    # may order the app DELETE first (FK violation where enforced; on PG the
    # cascade would already have removed the bindings → 0-row SAWarning).
    await db.flush()
    await db.delete(row)
    await db.commit()
    return {"deleted": channel_app_id}


@router.get("/{channel_app_id}/hook-url")
async def get_channel_hook_url(
    channel_app_id: str = Path(max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    row = await _get_owned(db, current_user.user_id, channel_app_id)
    return {"hook_url": _hook_url_for(row)}


@router.post("/{channel_app_id}/test")
async def test_channel_app(
    channel_app_id: str = Path(max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    row = await _get_owned(db, current_user.user_id, channel_app_id)
    raw = decrypt_or_none(row.encrypted_credentials, current_user.user_id)
    if raw is None:
        raise api_error(
            400, "CHANNEL_APP_CREDS_CORRUPTED",
            "Stored credentials are corrupted — delete and re-save the app",
        )
    try:
        creds = json.loads(raw)
    except ValueError:
        raise api_error(
            400, "CHANNEL_APP_CREDS_CORRUPTED",
            "Stored credentials are corrupted — delete and re-save the app",
        ) from None

    from api.services.channel_clients import (
        QQClient,
        WeComClient,
        ChannelSendError,
    )

    secrets_tuple = tuple(v for v in creds.values() if isinstance(v, str))
    try:
        if row.platform == "qq":
            client = QQClient(
                row.app_id or "", creds.get("secret", ""), creds.get("token", "")
            )
        else:
            client = WeComClient(
                row.app_id or "", creds.get("corpsecret", ""),
                row.external_agent_id or "",
            )
        note = await client.test_connection()
    except ChannelSendError as exc:
        error = _redact(str(exc), *secrets_tuple)
        _log.warning(
            "channel app %s: connection test failed: %s",
            row.slug, _redact(str(exc), *secrets_tuple),
        )
        return {"ok": False, "slug": row.slug, "error": error}
    except Exception as exc:
        error = _redact(str(exc) or "connection failed", *secrets_tuple)
        _log.warning("channel app %s: connection test failed: %s", row.slug, error)
        return {"ok": False, "slug": row.slug, "error": error}
    return {"ok": True, "slug": row.slug, "note": note}
