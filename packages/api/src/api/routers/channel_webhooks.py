"""Public platform callbacks for QQ / WeCom group channels.

No session auth — platforms cannot send cookies. The gates are, in order:
``CHANNELS_ENABLED``, the unguessable ``path_secret`` in the URL (capability
URL, same idea as publish keys), and the platform signature (QQ Ed25519 /
WeCom SHA1+AES). Verified events are parsed into :class:`InboundEvent` and
handed to ``services.channel_pipeline``; the mention turn itself runs as a
background task so this handler returns 200 before any LLM call (platforms
retry slow callbacks).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from xml.etree import ElementTree

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import get_settings
from api.database import get_db
from api.errors import api_error
from api.models.channel_app import ChannelApp
from api.services import channel_crypto
from api.services.channel_pipeline import (
    InboundEvent,
    handle_inbound_event,
    inbound_semaphore,
)
from api.services.token_vault import decrypt_or_none

router = APIRouter(prefix="/api/channels/hooks", tags=["channel-webhooks"])

_log = logging.getLogger("agents_universe.channel_webhooks")

# QQ wraps mentions in <@!id> / <@id> markup before the plain text.
_QQ_MENTION_MARKUP = re.compile(r"<@!?\d+>\s*")


def _disabled_check() -> None:
    if not get_settings().channels_enabled:
        raise api_error(403, "CHANNELS_DISABLED", "Channel integrations are disabled")


async def _load_app(db: AsyncSession, path_secret: str) -> ChannelApp | None:
    result = await db.execute(
        select(ChannelApp).where(
            ChannelApp.path_secret == path_secret,
            ChannelApp.enabled.is_(True),  # noqa: E712
        )
    )
    return result.scalar_one_or_none()


def _qq_headers(
    request: Request,
    x_signature: str | None,
    x_timestamp: str | None,
    x_nonce: str | None,
) -> tuple[str, str, str]:
    """QQ header names vary across bot-doc revisions — accept both shapes."""
    signature = (
        x_signature
        or request.headers.get("qq-signature")
        or request.headers.get("x-qq-signature")
        or ""
    )
    timestamp = (
        x_timestamp
        or request.headers.get("qq-timestamp")
        or request.headers.get("x-qq-timestamp")
        or ""
    )
    nonce = (
        x_nonce
        or request.headers.get("qq-nonce")
        or request.headers.get("x-qq-nonce")
        or ""
    )
    return signature, timestamp, nonce


def _qq_sender(author: dict) -> str:
    return (
        author.get("nickname")
        or author.get("member_openid")
        or author.get("username")
        or author.get("id")
        or "成员"
    )


def _parse_qq_event(data: dict) -> tuple[str, str, str, bool, str | None] | None:
    """→ (group_id, sender, content, is_mention, msg_id) or None if not group."""
    group_id = data.get("group_openid")
    if not group_id:
        return None
    event_type = str(data.get("t") or data.get("type") or "")
    content = _QQ_MENTION_MARKUP.sub("", str(data.get("content") or ""))
    sender = _qq_sender(data.get("author") or {})
    # QQ only delivers GROUP_AT_MESSAGE_CREATE to group bots; any other
    # group-typed event is stored but does not trigger the LLM.
    is_mention = event_type.upper() in ("GROUP_AT_MESSAGE_CREATE", "")
    msg_id = data.get("id") or data.get("msg_id")
    return str(group_id), sender, content, is_mention, str(msg_id) if msg_id else None


def _wecom_xml_text(root: ElementTree.Element, tag: str) -> str:
    node = root.find(tag)
    return (node.text or "") if node is not None else ""


def _parse_wecom_payload(xml_text: str) -> tuple[str, str, str, bool, str | None] | None:
    """→ (group_id, sender, content, is_mention, msg_id) or None.

    WeCom only pushes messages addressed to the app (group members must
    @the app), so every parsed inbound group message is a mention. The
    group id comes from ``ChatId`` when present, else ``FromUserName``
    (single-chat callbacks never match a group binding anyway).
    """
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return None
    msg_type = _wecom_xml_text(root, "MsgType")
    if msg_type not in ("text", ""):
        # Media / event callbacks: nothing to persist as group text.
        return None
    chat_id = _wecom_xml_text(root, "ChatId")
    from_user = _wecom_xml_text(root, "FromUserName")
    group_id = chat_id or from_user
    if not group_id:
        return None
    sender = from_user if chat_id else "成员"
    if chat_id and from_user:
        sender = from_user
    content = _wecom_xml_text(root, "Content")
    msg_id = _wecom_xml_text(root, "MsgId") or None
    return group_id, sender or "成员", content, True, msg_id


# ── QQ ────────────────────────────────────────────────────────────────────────

@router.get("/qq/{path_secret}")
async def qq_hook_get(
    path_secret: str,
    request: Request,
    echostr: str = Query(""),
    x_qq_signature: str | None = Header(default=None),
    x_qq_timestamp: str | None = Header(default=None),
    x_qq_nonce: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """URL-verification challenge: sign over timestamp+nonce+echostr."""
    _disabled_check()
    app_row = await _load_app(db, path_secret)
    if app_row is None:
        raise api_error(404, "CHANNEL_HOOK_NOT_FOUND", "Unknown hook")
    raw = decrypt_or_none(app_row.encrypted_credentials, app_row.user_id)
    if not raw:
        raise api_error(403, "CHANNEL_HOOK_UNAVAILABLE", "Hook unavailable")
    creds = json.loads(raw)
    signature, timestamp, nonce = _qq_headers(
        request, x_qq_signature, x_qq_timestamp, x_qq_nonce
    )
    if not channel_crypto.verify_qq_url_challenge(
        creds.get("public_key", ""), timestamp, nonce, echostr, signature
    ):
        raise api_error(401, "CHANNEL_BAD_SIGNATURE", "Signature verification failed")
    return PlainTextResponse(echostr)


@router.post("/qq/{path_secret}")
async def qq_hook_post(
    path_secret: str,
    request: Request,
    x_qq_signature: str | None = Header(default=None),
    x_qq_timestamp: str | None = Header(default=None),
    x_qq_nonce: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    _disabled_check()
    app_row = await _load_app(db, path_secret)
    if app_row is None:
        raise api_error(404, "CHANNEL_HOOK_NOT_FOUND", "Unknown hook")

    body = await request.body()
    raw = decrypt_or_none(app_row.encrypted_credentials, app_row.user_id)
    if not raw:
        raise api_error(403, "CHANNEL_HOOK_UNAVAILABLE", "Hook unavailable")
    creds = json.loads(raw)
    signature, timestamp, nonce = _qq_headers(
        request, x_qq_signature, x_qq_timestamp, x_qq_nonce
    )
    if not channel_crypto.verify_qq_signature(
        creds.get("public_key", ""), timestamp, nonce, body, signature
    ):
        raise api_error(401, "CHANNEL_BAD_SIGNATURE", "Signature verification failed")

    try:
        data = json.loads(body)
    except ValueError:
        raise api_error(400, "CHANNEL_BAD_PAYLOAD", "Invalid JSON body") from None
    if not isinstance(data, dict):
        raise api_error(400, "CHANNEL_BAD_PAYLOAD", "Invalid event payload")

    parsed = _parse_qq_event(data)
    if parsed is None:
        # Non-group event (C2C / channel / URL challenge re-delivery).
        return {"ok": True, "ignored": True}
    group_id, sender, content, is_mention, msg_id = parsed
    return await _dispatch(
        request.app,
        db,
        app_row,
        InboundEvent(
            platform="qq",
            channel_app_id=app_row.channel_app_id,
            external_group_id=group_id,
            sender_name=sender,
            content=content,
            is_mention=is_mention,
            platform_msg_id=msg_id,
            group_display_name=data.get("group_name"),
        ),
    )


# ── WeCom ─────────────────────────────────────────────────────────────────────

@router.get("/wecom/{path_secret}")
async def wecom_hook_get(
    path_secret: str,
    msg_signature: str = Query(""),
    timestamp: str = Query(""),
    nonce: str = Query(""),
    echostr: str = Query(""),
    db: AsyncSession = Depends(get_db),
):
    """URL verification: decrypt echostr and echo the plaintext back."""
    _disabled_check()
    app_row = await _load_app(db, path_secret)
    if app_row is None:
        raise api_error(404, "CHANNEL_HOOK_NOT_FOUND", "Unknown hook")
    creds = _wecom_creds(app_row)
    try:
        plain = channel_crypto.wecom_check_and_decrypt(
            creds["encoding_aes_key"], creds["receive_token"],
            timestamp, nonce, echostr, msg_signature,
            app_row.app_id or "",
        )
    except ValueError:
        raise api_error(401, "CHANNEL_BAD_SIGNATURE", "Signature verification failed") from None
    return PlainTextResponse(plain)


@router.post("/wecom/{path_secret}")
async def wecom_hook_post(
    path_secret: str,
    request: Request,
    msg_signature: str = Query(""),
    timestamp: str = Query(""),
    nonce: str = Query(""),
    db: AsyncSession = Depends(get_db),
):
    _disabled_check()
    app_row = await _load_app(db, path_secret)
    if app_row is None:
        raise api_error(404, "CHANNEL_HOOK_NOT_FOUND", "Unknown hook")
    creds = _wecom_creds(app_row)

    body = await request.body()
    # The callback body is XML whose <Encrypt> (or the whole payload) is
    # the AES blob; signature always covers that base64 encrypt string.
    encrypt = _extract_wecom_encrypt(body)
    if not encrypt:
        raise api_error(400, "CHANNEL_BAD_PAYLOAD", "Missing encrypt payload")
    try:
        plain = channel_crypto.wecom_check_and_decrypt(
            creds["encoding_aes_key"], creds["receive_token"],
            timestamp, nonce, encrypt, msg_signature,
            app_row.app_id or "",
        )
    except ValueError:
        raise api_error(401, "CHANNEL_BAD_SIGNATURE", "Signature verification failed") from None

    parsed = _parse_wecom_payload(plain)
    if parsed is None:
        return PlainTextResponse("success")
    group_id, sender, content, is_mention, msg_id = parsed
    resp = await _dispatch(
        request.app,
        db,
        app_row,
        InboundEvent(
            platform="wecom",
            channel_app_id=app_row.channel_app_id,
            external_group_id=group_id,
            sender_name=sender,
            content=content,
            is_mention=is_mention,
            platform_msg_id=msg_id,
            group_display_name=None,
        ),
    )
    if isinstance(resp, JSONResponse) and resp.status_code >= 400:
        # Congestion (or any dispatch rejection): do NOT ack. WeCom stops
        # retrying on a literal "success", so acking here would silently
        # drop a message the pipeline never persisted.
        return resp
    # WeCom expects a literal "success" body to stop retries.
    return PlainTextResponse("success")


# ── shared ────────────────────────────────────────────────────────────────────

def _wecom_creds(app_row: ChannelApp) -> dict:
    raw = decrypt_or_none(app_row.encrypted_credentials, app_row.user_id)
    if not raw:
        raise api_error(403, "CHANNEL_HOOK_UNAVAILABLE", "Hook unavailable")
    try:
        creds = json.loads(raw)
        creds["encoding_aes_key"]
        creds["receive_token"]
    except (ValueError, KeyError):
        raise api_error(
            403, "CHANNEL_HOOK_UNAVAILABLE", "Hook unavailable"
        ) from None
    return creds


def _extract_wecom_encrypt(body: bytes) -> str:
    """Pull the base64 encrypt blob out of the callback XML/JSON body."""
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return ""
        return str(data.get("encrypt") or data.get("Encrypt") or "")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return ""
    node = root.find("Encrypt")
    if node is not None and node.text:
        return node.text.strip()
    # Some configurations post the AES blob as the document root text.
    return (root.text or "").strip()


async def _dispatch(app, db: AsyncSession, app_row: ChannelApp, event: InboundEvent):
    """Rate-bound handoff to the pipeline; mention turns run in background."""
    sem = inbound_semaphore()
    try:
        await asyncio.wait_for(sem.acquire(), timeout=5.0)
    except (TimeoutError, asyncio.TimeoutError):
        # Congested inbound path: tell the platform to back off (it retries).
        return JSONResponse(
            status_code=429, content={"ok": False, "error": "busy"}
        )
    try:
        outcome, task = await handle_inbound_event(app, event, spawn_turn=True)
        if task is not None:
            # Keep a strong reference until it finishes (pipeline also
            # tracks it; this guards against collection before first tick).
            _spawned.add(task)
            task.add_done_callback(_spawned.discard)
        return {"ok": True, "outcome": outcome}
    finally:
        sem.release()


_spawned: set[asyncio.Task] = set()
