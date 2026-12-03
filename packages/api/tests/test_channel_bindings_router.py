"""Group binding CRUD: owner/app/project gates + (app, group) uniqueness."""
from __future__ import annotations

import uuid



def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _create_app(client, platform: str = "qq") -> dict:
    import base64
    import os

    if platform == "qq":
        body = {
            "platform": "qq",
            "slug": _unique("app"),
            "app_id": "102000000",
            "secret": "s3cret",
            "token": "tok",
            "public_key": base64.b64encode(os.urandom(32)).decode().rstrip("="),
        }
    else:
        body = {
            "platform": "wecom",
            "slug": _unique("app"),
            "app_id": "ww1234567890abcdef",
            "external_agent_id": "1000002",
            "corpsecret": "s3cret",
            "receive_token": "tok",
            "encoding_aes_key": base64.b64encode(os.urandom(32)).decode().rstrip("="),
        }
    resp = await client.post("/api/channel/apps", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _binding_body(app: dict, project_id: str, **overrides):
    body = {
        "channel_app_id": app["channel_app_id"],
        "project_id": project_id,
        "external_group_id": _unique("group"),
        "display_name": "测试群",
        "agent_slug": None,
        "inbound_enabled": True,
        "trigger_on_mention": True,
        "enabled": True,
    }
    body.update(overrides)
    return body


async def test_create_list_update_delete(client, make_project):
    app = await _create_app(client)
    project = await make_project()

    resp = await client.post(
        "/api/channel/bindings",
        json=_binding_body(app, str(project.project_id)),
    )
    assert resp.status_code == 200, resp.text
    created = resp.json()
    binding_id = created["channel_binding_id"]
    assert created["conversation_id"] is None  # sticky on first message

    resp = await client.get("/api/channel/bindings")
    assert resp.status_code == 200
    assert binding_id in {b["channel_binding_id"] for b in resp.json()}

    resp = await client.put(
        f"/api/channel/bindings/{binding_id}",
        json=_binding_body(
            app, str(project.project_id),
            external_group_id=created["external_group_id"],
            display_name="改名群",
            agent_slug=None,
        ),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["display_name"] == "改名群"

    resp = await client.delete(f"/api/channel/bindings/{binding_id}")
    assert resp.status_code == 200, resp.text
    resp = await client.get("/api/channel/bindings")
    assert binding_id not in {b["channel_binding_id"] for b in resp.json()}

    await client.delete(f"/api/channel/apps/{app['channel_app_id']}")


async def test_duplicate_group_conflict(client, make_project):
    app = await _create_app(client)
    project = await make_project()
    group_id = _unique("group")
    body = _binding_body(app, str(project.project_id), external_group_id=group_id)
    assert (await client.post("/api/channel/bindings", json=body)).status_code == 200
    resp = await client.post("/api/channel/bindings", json=body)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CHANNEL_BINDING_EXISTS"


async def test_foreign_app_rejected(client, make_project, as_user):
    """The binding's app must belong to the caller."""
    app = await _create_app(client)
    project = await make_project()
    async with as_user("other-user"):
        resp = await client.post(
            "/api/channel/bindings",
            json=_binding_body(app, str(project.project_id)),
        )
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "CHANNEL_APP_NOT_FOUND"


async def test_foreign_project_rejected(client, make_project, as_user):
    """A project the caller does not manage cannot be bound.

    The app must belong to the caller too — otherwise the earlier app-ownership
    gate 404s and the project gate is never reached.
    """
    project = await make_project(created_by="someone-else", visibility="private")
    async with as_user("other-user"):
        app = await _create_app(client)
        resp = await client.post(
            "/api/channel/bindings",
            json=_binding_body(app, str(project.project_id)),
        )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "PROJECT_FORBIDDEN"


async def test_unknown_agent_rejected(client, make_project):
    app = await _create_app(client)
    project = await make_project()
    resp = await client.post(
        "/api/channel/bindings",
        json=_binding_body(app, str(project.project_id), agent_slug="no-such-agent"),
    )
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "AGENT_NOT_FOUND"
    await client.delete(f"/api/channel/apps/{app['channel_app_id']}")


async def test_invalid_group_id_rejected(client, make_project):
    app = await _create_app(client)
    project = await make_project()
    resp = await client.post(
        "/api/channel/bindings",
        json=_binding_body(app, str(project.project_id), external_group_id="bad group id!"),
    )
    assert resp.status_code == 422
    await client.delete(f"/api/channel/apps/{app['channel_app_id']}")


async def test_delete_app_cascades_bindings(client, make_project):
    app = await _create_app(client)
    project = await make_project()
    resp = await client.post(
        "/api/channel/bindings",
        json=_binding_body(app, str(project.project_id)),
    )
    binding_id = resp.json()["channel_binding_id"]

    await client.delete(f"/api/channel/apps/{app['channel_app_id']}")
    resp = await client.get("/api/channel/bindings")
    assert binding_id not in {b["channel_binding_id"] for b in resp.json()}
