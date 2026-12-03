"""Channel app CRUD: secrets never serialized, hook URL is the capability URL.

Settings → 外部集成 → 群助手渠道. Mirrors test_email_servers_router.py —
the shared test DB persists across tests, so slugs are unique per call.
"""
from __future__ import annotations

import uuid



def _slug() -> str:
    return f"chan-{uuid.uuid4().hex[:8]}"


def _qq_body(**overrides):
    body = {
        "platform": "qq",
        "slug": _slug(),
        "display_name": "研发群机器人",
        "app_id": "102000000",
        "external_agent_id": None,
        "secret": "qq-app-secret-value",
        "token": "qq-bot-token-value",
        "public_key": "dGVzdC1wdWJsaWNfa2V5",  # base64 placeholder
        "corpsecret": None,
        "receive_token": None,
        "encoding_aes_key": None,
        "enabled": True,
    }
    body.update(overrides)
    return body


def _wecom_body(**overrides):
    body = {
        "platform": "wecom",
        "slug": _slug(),
        "display_name": "企微研发群",
        "app_id": "ww1234567890abcdef",
        "external_agent_id": "1000002",
        "secret": None,
        "token": None,
        "public_key": None,
        "corpsecret": "wecom-corpsecret-value",
        "receive_token": "wecom-callback-token",
        "encoding_aes_key": base64_aes_key(),
        "enabled": True,
    }
    body.update(overrides)
    return body


def base64_aes_key() -> str:
    import base64
    import os

    return base64.b64encode(os.urandom(32)).decode().rstrip("=")


async def _create(client, **overrides):
    return await client.post("/api/channel/apps", json=_qq_body(**overrides))


async def test_qq_create_list_update_delete(client):
    resp = await _create(client)
    assert resp.status_code == 200, resp.text
    created = resp.json()
    app_id = created["channel_app_id"]
    # Secrets never serialized — only the last-4 hint.
    for leaked in ("secret", "token", "public_key", "encrypted_credentials", "path_secret"):
        assert leaked not in created, leaked
    assert created["key_hint"].startswith("...")
    # The hook URL is the owner's capability URL (with path_secret).
    assert "/api/channels/hooks/qq/" in created["hook_url"]

    resp = await client.get("/api/channel/apps")
    assert resp.status_code == 200
    listing = {a["channel_app_id"]: a for a in resp.json()}
    assert app_id in listing
    assert listing[app_id]["platform"] == "qq"

    # Update without secrets keeps the stored blob (key_hint unchanged).
    resp = await client.put(
        f"/api/channel/apps/{app_id}",
        json=_qq_body(slug=created["slug"], display_name="改名了", secret=None,
                      token=None, public_key=None),
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["display_name"] == "改名了"
    assert updated["key_hint"] == created["key_hint"]
    assert updated["hook_url"] == created["hook_url"]

    resp = await client.get(f"/api/channel/apps/{app_id}/hook-url")
    assert resp.status_code == 200
    assert resp.json()["hook_url"] == created["hook_url"]

    resp = await client.delete(f"/api/channel/apps/{app_id}")
    assert resp.status_code == 200, resp.text
    resp = await client.get("/api/channel/apps")
    assert app_id not in {a["channel_app_id"] for a in resp.json()}


async def test_wecom_create_requires_all_secrets(client):
    resp = await client.post(
        "/api/channel/apps", json=_wecom_body(corpsecret=None)
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "CHANNEL_APP_SECRETS_REQUIRED"


async def test_qq_create_requires_secrets(client):
    resp = await client.post("/api/channel/apps", json=_qq_body(secret=None))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "CHANNEL_APP_SECRETS_REQUIRED"


async def test_duplicate_slug_conflict(client):
    slug = _slug()
    assert (await _create(client, slug=slug)).status_code == 200
    resp = await _create(client, slug=slug)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CHANNEL_APP_EXISTS"


async def test_rejects_bad_slug_and_platform(client):
    resp = await _create(client, slug="Bad_Slug!")
    assert resp.status_code == 422
    resp = await _create(client, platform="telegram")
    assert resp.status_code == 422


async def test_missing_404(client):
    import uuid as _uuid

    resp = await client.delete(f"/api/channel/apps/{_uuid.uuid4()}")
    assert resp.status_code == 404
    resp = await client.post(f"/api/channel/apps/{_uuid.uuid4()}/test")
    assert resp.status_code == 404


async def test_test_endpoint_redacts_secrets(client, monkeypatch):
    """A failed connection test must not echo the stored credential."""
    resp = await _create(client)
    assert resp.status_code == 200, resp.text
    app_id = resp.json()["channel_app_id"]

    async def _boom(self):
        from api.services.channel_clients import ChannelSendError

        raise ChannelSendError(
            "QQ token request rejected: bad qq-app-secret-value"
        )

    monkeypatch.setattr(
        "api.services.channel_clients.QQClient.get_access_token", _boom
    )
    resp = await client.post(f"/api/channel/apps/{app_id}/test")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "qq-app-secret-value" not in data["error"]
    assert "[REDACTED]" in data["error"]
    await client.delete(f"/api/channel/apps/{app_id}")


async def test_test_endpoint_success(client, monkeypatch):
    resp = await _create(client)
    app_id = resp.json()["channel_app_id"]

    async def _ok(self):
        return "QQ access_token ok"

    monkeypatch.setattr(
        "api.services.channel_clients.QQClient.get_access_token", _ok
    )
    resp = await client.post(f"/api/channel/apps/{app_id}/test")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    await client.delete(f"/api/channel/apps/{app_id}")
