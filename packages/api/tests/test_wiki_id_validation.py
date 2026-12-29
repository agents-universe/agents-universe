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
from api.services.git_client import GitClient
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
    # Server-shaped base → /jira applied automatically (.env.example
    # contract), derived from the PASSED base_url — env-independent, where
    # the old assertion only held under a Cloud system default.
    assert captured["url"] == "https://jira.example.com/jira/rest/api/2/issue/PROJ-1"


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


# ── URL shape follows the URL actually requested ────────────────────────────
# Sub-paths and auth mode used to derive from the SYSTEM default while the
# request went to the per-user base_url — a fresh install's empty default
# reads as Server, so every saved Cloud URL got /jira + bearer (and a Cloud
# default dropped /jira from Server URLs). Pin both directions with the
# global forced to the opposite shape; env-independence is the point.


def test_jira_url_shape_follows_the_effective_base(monkeypatch):
    from api.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "atlassian_base_url", "https://example.atlassian.net")
    server = JiraClient(api_token="tok", base_url="https://jira.example.com")
    assert server.base_url == "https://jira.example.com/jira"
    assert server.auth_type == "bearer"

    monkeypatch.setattr(settings, "atlassian_base_url", "https://jira.example.com")
    cloud = JiraClient(api_token="tok", base_url="https://example.atlassian.net")
    assert cloud.base_url == "https://example.atlassian.net"
    assert cloud.auth_type == "basic"

    # An explicit context path in the override must not be doubled.
    explicit = JiraClient(api_token="tok", base_url="https://jira.example.com/jira")
    assert explicit.base_url == "https://jira.example.com/jira"


def test_confluence_rest_base_follows_the_effective_base(monkeypatch):
    from api.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "atlassian_base_url", "https://example.atlassian.net")
    server = ConfluenceClient(api_token="tok", base_url="https://conf.example.com")
    assert server.base_url == "https://conf.example.com/confluence"
    assert server._rest_base == "https://conf.example.com/confluence/rest/api"

    monkeypatch.setattr(settings, "atlassian_base_url", "https://conf.example.com")
    cloud = ConfluenceClient(api_token="tok", base_url="https://example.atlassian.net")
    assert cloud.base_url == "https://example.atlassian.net"
    assert cloud._rest_base == "https://example.atlassian.net/wiki/rest/api"


# ── Git client (owner/repo/sha segments) ────────────────────────────────────


def test_git_client_rejects_traversal_segments():
    client = GitClient(token="tok", base_url="https://ghe.example.com")
    with pytest.raises(ValueError, match="owner"):
        client._repo_path("..", "repo")
    with pytest.raises(ValueError, match="repo"):
        client._repo_path("owner", "..")
    with pytest.raises(ValueError, match="owner"):
        client._repo_path("a/b", "repo")  # slash smuggled into one segment
    with pytest.raises(ValueError, match="sha"):
        client._validate_sha("../status")
    with pytest.raises(ValueError, match="sha"):
        client._validate_sha("x?y")


def test_git_client_builds_clean_repo_paths():
    client = GitClient(token="tok", base_url="https://ghe.example.com")
    assert client._repo_path("owner", "repo").endswith("/repos/owner/repo")
    # .github-style names are legitimate and must pass.
    assert client._repo_path(".github", ".github").endswith("/repos/.github/.github")
    assert client._validate_sha("abc1234") == "abc1234"


def test_git_api_path_follows_the_effective_base():
    """A per-user GHE base_url gets /api/v3 even under the default
    github.com system setting — it used to get no sub-path (every GHE call
    404'd), while an explicit .../api/v3 tail must not be doubled."""
    ghe = GitClient(token="tok", base_url="https://ghe.example.com")
    assert ghe.api_url == "https://ghe.example.com/api/v3"

    explicit = GitClient(token="tok", base_url="https://ghe.example.com/api/v3")
    assert explicit.api_url == "https://ghe.example.com/api/v3"

    gh = GitClient(token="tok", base_url="https://github.com")
    assert gh.api_url == "https://api.github.com"
