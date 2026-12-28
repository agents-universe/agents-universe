"""External-service id validation: keys/ids must never reach a URL or CQL raw.

issue keys and page ids arrive from the model (tool params). An unvalidated
one can carry ``../`` — httpx normalizes dot segments, so a "read this page"
call becomes a GET of an arbitrary path on the Jira/Confluence host with the
stored token — or ``?``/``#`` (query/fragment injection), or a CQL fragment
under ``ancestor=`` (built by string interpolation). The shared helpers in
tools/_http.py fail closed; every client that interpolates must call them.
"""
from __future__ import annotations

import httpx
import pytest

from agent_core.tools._http import issue_key_problem, page_id_problem
from agent_core.tools.confluence import _ConfluenceClient
from agent_core.tools.jira import _JiraClient


# ── shared helpers ──────────────────────────────────────────────────────────


def test_issue_key_problem_accepts_real_keys():
    for key in ("PROJ-1", "DDM-1234", "abc-9", "A1B2-999999"):
        assert issue_key_problem(key) is None, key


@pytest.mark.parametrize("bad", [
    "../../myself",          # path traversal (httpx resolves dot segments)
    "PROJ-1?fields=*all",    # query injection
    "PROJ-1#frag",           # fragment injection
    "PROJ-1/comment",        # extra path segment
    "PROJ",                  # no dash/number
    "-1",                    # no project key
    "PROJ-abc",              # non-numeric issue number
    "",                      # empty
    123,                     # not a string
    "PROJ-1;drop",           # separator characters
])
def test_issue_key_problem_rejects_injection_shapes(bad):
    assert issue_key_problem(bad) is not None


def test_page_id_problem_accepts_numeric_ids():
    assert page_id_problem("123456789") is None
    assert page_id_problem(123456789) is None  # LLM may stringify ints as ints


@pytest.mark.parametrize("bad", [
    "../../myself",
    "1 OR title ~ \"x\"",    # CQL fragment (spaces, quotes)
    "123/../../myself",
    "",
    True,                    # bool is not an id
    "abc",
    "1;2",
])
def test_page_id_problem_rejects_injection_shapes(bad):
    assert page_id_problem(bad) is not None


# ── tool-side Jira client ───────────────────────────────────────────────────


def _jira_client(sent: list[str]) -> _JiraClient:
    """Client whose transport records URLs instead of hitting the network —
    a validation regression shows up as a recorded bad URL (or a request at
    all) instead of a silent pass."""
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={})

    return _JiraClient(
        api_token="tok", email="u@example.com",
        base_url="https://jira.example.com", jira_path="",
        auth_type="basic", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_jira_issue_url_validates_before_building():
    client = _jira_client([])
    assert client._issue_url("DDM-1") == "https://jira.example.com/rest/api/2/issue/DDM-1"
    with pytest.raises(ValueError, match="PROJECT-123"):
        client._issue_url("../../myself")
    with pytest.raises(ValueError, match="PROJECT-123"):
        client._issue_url("DDM-1?fields=*all")


@pytest.mark.asyncio
async def test_jira_client_methods_reject_traversal_keys():
    sent: list[str] = []
    client = _jira_client(sent)
    bad = "../../myself"
    calls = (
        client.get_issue(bad),
        client.get_comments(bad),
        client.get_transitions(bad),
        client.add_comment(bad, "body"),
        client.update_issue(bad, {"summary": "x"}),
        client.transition_issue(bad, "1"),
    )
    for coro in calls:
        with pytest.raises(ValueError, match="issue_key"):
            await coro
    assert sent == []  # nothing reached the transport


@pytest.mark.asyncio
async def test_jira_valid_key_reaches_transport_cleanly():
    sent: list[str] = []
    client = _jira_client(sent)
    await client.get_issue("DDM-1")
    assert sent == ["https://jira.example.com/rest/api/2/issue/DDM-1"]


@pytest.mark.asyncio
async def test_jira_get_comment_rejects_non_numeric_comment_id():
    sent: list[str] = []
    client = _jira_client(sent)
    with pytest.raises(ValueError, match="comment_id"):
        await client.get_comment("DDM-1", "../admin")
    with pytest.raises(ValueError, match="issue_key"):
        await client.get_comment("../../myself", "1")
    assert sent == []


# ── tool-side Confluence client ─────────────────────────────────────────────


def _conf_client() -> _ConfluenceClient:
    return _ConfluenceClient(
        api_token="tok", email="u@example.com",
        base_url="https://conf.example.com", conf_path="",
        auth_type="basic", http=None,
    )


@pytest.mark.asyncio
async def test_confluence_get_page_rejects_traversal_without_http():
    client = _conf_client()
    result = await client.get_page("../../myself")
    # Validation error (raised before the try) vs transport error (the broad
    # except turns http=None's AttributeError into a generic failure) — the
    # messages differ only when validation fired first.
    assert result.get("error") == "page_id must be a numeric content id"
    reached_transport = await client.get_page("12345")
    assert reached_transport.get("error") == "Confluence request failed"


@pytest.mark.asyncio
async def test_confluence_get_page_tree_rejects_cql_fragment():
    client = _conf_client()
    with pytest.raises(ValueError, match="root_page_id"):
        await client.get_page_tree("1 OR title ~ \"x\"")
    with pytest.raises(ValueError, match="root_page_id"):
        await client.get_page_tree("../../myself")
