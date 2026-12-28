"""Public webhook endpoints: kill switch, path_secret, platform signatures, parsing.

The pipeline handoff is stubbed (``handle_inbound_event``) so these tests
own only the router's gates and payload parsing — no LLM, no platform HTTP.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid

import pytest

from api.services import channel_crypto


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _create_qq_app(client) -> tuple[dict, str, str, str]:
    """Create a QQ app; returns (app_json, path_secret, private_b64, public_b64)."""
    priv, pub = channel_crypto.generate_qq_keypair()
    resp = await client.post(
        "/api/channel/apps",
        json={
            "platform": "qq",
            "slug": _unique("hook"),
            "app_id": "102000000",
            "secret": "s3cret",
            "token": "tok",
            "public_key": pub,
        },
    )
    assert resp.status_code == 200, resp.text
    app = resp.json()
    path_secret = app["hook_url"].rsplit("/", 1)[-1]
    return app, path_secret, priv, pub


async def _create_wecom_app(client) -> tuple[dict, str, str, str]:
    """Create a WeCom app; returns (app_json, path_secret, aes_key, receive_token)."""
    aes_key = base64.b64encode(os.urandom(32)).decode().rstrip("=")
    receive_token = "wecom-callback-token"
    resp = await client.post(
        "/api/channel/apps",
        json={
            "platform": "wecom",
            "slug": _unique("hook"),
            "app_id": "ww1234567890abcdef",
            "external_agent_id": "1000002",
            "corpsecret": "s3cret",
            "receive_token": receive_token,
            "encoding_aes_key": aes_key,
        },
    )
    assert resp.status_code == 200, resp.text
    app = resp.json()
    path_secret = app["hook_url"].rsplit("/", 1)[-1]
    return app, path_secret, aes_key, receive_token


def _qq_headers(priv: str, body: bytes) -> dict:
    ts, nonce = "1700000000", "nonce-1"
    sig = channel_crypto.sign_qq_message(priv, ts, nonce, body)
    return {
        "X-QQ-Signature": sig,
        "X-QQ-Timestamp": ts,
        "X-QQ-Nonce": nonce,
        "Content-Type": "application/json",
    }


def _wecom_query(token: str, aes_key: str, encrypt: str) -> dict:
    ts, nonce = "1700000000", "nonce-1"
    items = sorted([token, ts, nonce, encrypt])
    sig = hashlib.sha1("".join(items).encode()).hexdigest()
    return {"msg_signature": sig, "timestamp": ts, "nonce": nonce}


@pytest.fixture
def recorder(monkeypatch):
    """Replace the pipeline handoff with an event recorder."""
    captured: list = []

    async def fake_handle(app, event, *, spawn_turn=True):
        captured.append((event, spawn_turn))
        return "scheduled", None

    monkeypatch.setattr(
        "api.routers.channel_webhooks.handle_inbound_event", fake_handle
    )
    return captured


# ── gates ─────────────────────────────────────────────────────────────────────

async def test_unknown_path_secret_404(client, recorder):
    resp = await client.post(
        "/api/channels/hooks/qq/not-a-real-secret", json={}, headers={}
    )
    assert resp.status_code == 404
    assert recorder == []


async def test_disabled_kill_switch_403(client, recorder, monkeypatch):
    from api.config import get_settings

    monkeypatch.setattr(get_settings(), "channels_enabled", False)
    _app, path_secret, priv, _pub = await _create_qq_app(client)
    body = json.dumps({"t": "GROUP_AT_MESSAGE_CREATE"}).encode()
    resp = await client.post(
        f"/api/channels/hooks/qq/{path_secret}",
        content=body,
        headers=_qq_headers(priv, body),
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "CHANNELS_DISABLED"
    assert recorder == []


async def test_bad_signature_401(client, recorder):
    _app, path_secret, _priv, _pub = await _create_qq_app(client)
    body = json.dumps({"t": "GROUP_AT_MESSAGE_CREATE"}).encode()
    headers = _qq_headers(_priv, body)
    headers["X-QQ-Signature"] = base64.b64encode(b"forged").decode()
    resp = await client.post(
        f"/api/channels/hooks/qq/{path_secret}", content=body, headers=headers
    )
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "CHANNEL_BAD_SIGNATURE"
    assert recorder == []


# ── QQ parsing ────────────────────────────────────────────────────────────────

async def test_qq_mention_event_parsed(client, recorder):
    _app, path_secret, priv, _pub = await _create_qq_app(client)
    payload = {
        "t": "GROUP_AT_MESSAGE_CREATE",
        "id": "ROBOTMSGID.abc",
        "group_openid": "group-openid-1",
        "group_name": "研发一群",
        "content": "<@!102000000> 部署流程是什么？",
        "author": {"member_openid": "member-openid-9", "nickname": ""},
    }
    body = json.dumps(payload).encode()
    resp = await client.post(
        f"/api/channels/hooks/qq/{path_secret}",
        content=body,
        headers=_qq_headers(priv, body),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["outcome"] == "scheduled"
    assert len(recorder) == 1
    event, spawn = recorder[0]
    assert spawn is True
    assert event.platform == "qq"
    assert event.external_group_id == "group-openid-1"
    # <@!id> markup stripped by the parser.
    assert event.content == "部署流程是什么？"
    assert event.sender_name == "member-openid-9"
    assert event.is_mention is True
    assert event.platform_msg_id == "ROBOTMSGID.abc"
    assert event.group_display_name == "研发一群"


async def test_qq_non_group_event_ignored(client, recorder):
    _app, path_secret, priv, _pub = await _create_qq_app(client)
    payload = {"t": "C2C_AT_MESSAGE_CREATE", "content": "hi", "author": {"id": "u1"}}
    body = json.dumps(payload).encode()
    resp = await client.post(
        f"/api/channels/hooks/qq/{path_secret}",
        content=body,
        headers=_qq_headers(priv, body),
    )
    assert resp.status_code == 200
    assert resp.json().get("ignored") is True
    assert recorder == []


async def test_qq_url_challenge_get(client):
    _app, path_secret, priv, _pub = await _create_qq_app(client)
    echostr = "challenge-token"
    ts, nonce = "1700000000", "n1"
    sig = channel_crypto.sign_qq_message(priv, ts, nonce, echostr.encode())
    resp = await client.get(
        f"/api/channels/hooks/qq/{path_secret}",
        params={"echostr": echostr},
        headers={
            "X-QQ-Signature": sig,
            "X-QQ-Timestamp": ts,
            "X-QQ-Nonce": nonce,
        },
    )
    assert resp.status_code == 200
    assert resp.text == echostr


# ── WeCom ─────────────────────────────────────────────────────────────────────

def _wecom_xml(encrypt: str) -> bytes:
    return (
        "<xml><ToUserName><![CDATA[ww1234567890abcdef]]></ToUserName>"
        f"<Encrypt><![CDATA[{encrypt}]]></Encrypt></xml>"
    ).encode()


async def test_wecom_url_verification_get(client):
    _app, path_secret, aes_key, token = await _create_wecom_app(client)
    echostr = channel_crypto.wecom_encrypt(aes_key, "echo-me", "ww1234567890abcdef")
    query = _wecom_query(token, aes_key, echostr)
    query["echostr"] = echostr
    resp = await client.get(
        f"/api/channels/hooks/wecom/{path_secret}", params=query
    )
    assert resp.status_code == 200
    assert resp.text == "echo-me"


async def test_wecom_text_message_parsed(client, recorder):
    _app, path_secret, aes_key, token = await _create_wecom_app(client)
    inner = (
        "<xml><ToUserName><![CDATA[ww1234567890abcdef]]></ToUserName>"
        "<FromUserName><![CDATA[UserIDA]]></FromUserName>"
        "<CreateTime>1348831860</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[@企微机器人 你好]]></Content>"
        "<MsgId>1234567890</MsgId>"
        "<ChatId><![CDATA[chatid-77]]></ChatId>"
        "<AgentID>1000002</AgentID></xml>"
    )
    encrypt = channel_crypto.wecom_encrypt(aes_key, inner, "ww1234567890abcdef")
    query = _wecom_query(token, aes_key, encrypt)
    resp = await client.post(
        f"/api/channels/hooks/wecom/{path_secret}",
        content=_wecom_xml(encrypt),
        params=query,
        headers={"Content-Type": "application/xml"},
    )
    assert resp.status_code == 200
    assert resp.text == "success"
    assert len(recorder) == 1
    event, _spawn = recorder[0]
    assert event.platform == "wecom"
    assert event.external_group_id == "chatid-77"
    assert event.sender_name == "UserIDA"
    assert event.content == "@企微机器人 你好"
    assert event.is_mention is True
    assert event.platform_msg_id == "1234567890"


async def test_wecom_bad_signature_401(client, recorder):
    _app, path_secret, aes_key, _token = await _create_wecom_app(client)
    encrypt = channel_crypto.wecom_encrypt(
        aes_key, "<xml><MsgType>text</MsgType></xml>", "ww1234567890abcdef"
    )
    resp = await client.post(
        f"/api/channels/hooks/wecom/{path_secret}",
        content=_wecom_xml(encrypt),
        params={
            "msg_signature": "0" * 40,
            "timestamp": "1700000000",
            "nonce": "n",
        },
    )
    assert resp.status_code == 401
    assert recorder == []


async def test_wecom_missing_encrypt_400(client, recorder):
    _app, path_secret, _aes, _token = await _create_wecom_app(client)
    resp = await client.post(
        f"/api/channels/hooks/wecom/{path_secret}",
        content=b"<xml><MsgType>text</MsgType></xml>",
        params={
            "msg_signature": "0" * 40,
            "timestamp": "1700000000",
            "nonce": "n",
        },
    )
    assert resp.status_code == 400
    assert recorder == []


# ── congestion backpressure ──────────────────────────────────────────────────


class _BusySemaphore:
    """Inbound path at capacity: acquire times out immediately."""

    async def acquire(self):
        raise TimeoutError

    def release(self) -> None:
        pass


def _busy_semaphore() -> _BusySemaphore:
    return _BusySemaphore()


async def test_wecom_busy_dispatch_is_not_acked(client, recorder, monkeypatch):
    """A congested inbound path must not answer 'success'.

    WeCom stops retrying on a literal success body, so acking a dispatch
    that never persisted the event would silently drop the message with
    no platform retry.
    """
    _app, path_secret, aes_key, token = await _create_wecom_app(client)
    monkeypatch.setattr(
        "api.routers.channel_webhooks.inbound_semaphore", _busy_semaphore
    )
    inner = (
        "<xml><ToUserName><![CDATA[ww1234567890abcdef]]></ToUserName>"
        "<FromUserName><![CDATA[UserIDA]]></FromUserName>"
        "<CreateTime>1348831860</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[@企微机器人 你好]]></Content>"
        "<MsgId>1234567890</MsgId>"
        "<ChatId><![CDATA[chatid-77]]></ChatId>"
        "<AgentID>1000002</AgentID></xml>"
    )
    encrypt = channel_crypto.wecom_encrypt(aes_key, inner, "ww1234567890abcdef")
    resp = await client.post(
        f"/api/channels/hooks/wecom/{path_secret}",
        content=_wecom_xml(encrypt),
        params=_wecom_query(token, aes_key, encrypt),
        headers={"Content-Type": "application/xml"},
    )
    assert resp.status_code == 429
    assert resp.text != "success"
    assert recorder == []  # the event never reached the pipeline


async def test_qq_busy_dispatch_returns_429(client, recorder, monkeypatch):
    """QQ relies on a non-2xx to retry — the busy path must propagate."""
    _app, path_secret, priv, _pub = await _create_qq_app(client)
    monkeypatch.setattr(
        "api.routers.channel_webhooks.inbound_semaphore", _busy_semaphore
    )
    payload = {
        "t": "GROUP_AT_MESSAGE_CREATE",
        "id": "ROBOTMSGID.busy",
        "group_openid": "group-openid-1",
        "content": "<@!102000000> hello",
        "author": {"member_openid": "member-openid-9", "nickname": ""},
    }
    body = json.dumps(payload).encode()
    resp = await client.post(
        f"/api/channels/hooks/qq/{path_secret}",
        content=body,
        headers=_qq_headers(priv, body),
    )
    assert resp.status_code == 429
    assert recorder == []
