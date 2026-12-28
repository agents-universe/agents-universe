"""Integration-proxy id validation: path/CQL parameters fail closed.

The integration routes take issue_key / page_id / root_page_id as path
params (percent-encoded values decode to any single segment, and ``..``
normalizes one level up inside httpx; a CQL fragment needs no slash at
all). The service clients validate before the transport so both the REST
proxy and any api_request-driven caller share one gate.
"""
from __future__ import annotations

import pytest

from api.services.confluence_client import ConfluenceClient
from api.services.jira_client import JiraClient


def _jira() -> JiraClient:
    return JiraClient(api_token="tok", email="u@example.com",
                      base_url="https://jira.example.com")


def _conf() -> ConfluenceClient:
    return ConfluenceClient(api_token="tok", email="u@example.com",
                            base_url="https://conf.example.com")


@pytest.mark.asyncio
async def test_jira_service_client_rejects_bad_keys():
    client = _jira()
    with pytest.raises(ValueError, match="issue_key"):
        await client.get_issue("..")
    with pytest.raises(ValueError, match="issue_key"):
        await client.get_issue_comments("PROJ-1?fields=*all")
    with pytest.raises(ValueError, match="issue_key"):
        await client.add_comment("../../myself", "hi")
    with pytest.raises(ValueError, match="issue_key"):
        await client.update_issue("PROJ-1/../x", {"summary": "x"})
    with pytest.raises(ValueError, match="issue_key"):
        await client.transition_issue("bad key", "10")


@pytest.mark.asyncio
async def test_jira_service_client_passes_clean_key_to_transport(monkeypatch):
    # A well-formed key clears validation and reaches the transport with the
    # interpolated URL — MockTransport keeps the assertion network-free.
    import httpx

    captured: dict[str, str] = {}
    real_async_client = httpx.AsyncClient  # capture BEFORE patching (self-recursion)

    def _make(*args, **kwargs):
        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            return httpx.Response(200, json={})

        return real_async_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", _make)
    client = _jira()
    await client.get_issue("PROJ-1")
    assert captured["url"] == "https://jira.example.com/rest/api/2/issue/PROJ-1"


@pytest.mark.asyncio
async def test_confluence_service_client_rejects_bad_ids():
    client = _conf()
    with pytest.raises(ValueError, match="page_id"):
        await client.get_page("../../myself")
    with pytest.raises(ValueError, match="page_id"):
        await client.get_page("1 OR title ~ \"x\"")
    with pytest.raises(ValueError, match="root_page_id"):
        await client.get_page_tree("1 OR title ~ \"x\"")
    with pytest.raises(ValueError, match="root_page_id"):
        await client.get_page_tree("..")
