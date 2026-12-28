"""Shared HTTP client factory for agent tools.

Configures proxy, SSL, timeout, and SSRF protection from environment.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlparse

import httpx

from .base import ToolContext
from ._ssrf import SSRFError, resolve_and_validate, validate_url, validate_redirect

_DEFAULT_TIMEOUT = 60.0


def _header_value_problem(value: str) -> str | None:
    """Why *value* cannot be sent as an HTTP header value, or None if it can.

    httpx/h11 reject an illegal value by echoing it back ("Illegal header
    value b'...'") — for a rendered secret that message IS the credential,
    and it would reach connection warnings, tool error results, and test
    endpoint responses (format_exc-style chains carry it too). Validate
    before the transport ever sees the value; the caller's error names only
    the header. Non-ASCII fails anyway (httpx encodes str values as ascii)
    and its UnicodeEncodeError quotes the offending character.
    """
    if not value.isascii():
        return "contains a non-ASCII character"
    if any(ch != "\t" and ord(ch) < 0x20 for ch in value):
        return "contains a control character (a pasted trailing newline, perhaps)"
    # h11 rejects leading/trailing OWS and echoes the whole value in the
    # error — for a rendered secret that message IS the credential. Interior
    # spaces/tabs between non-space runs are legal.
    if value != value.strip(" \t"):
        return "has leading or trailing whitespace (a pasted trailing space, perhaps)"
    return None


# Path/CQL parameters interpolated into external-service request targets.
_ISSUE_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}-\d{1,12}$")
_NUMERIC_ID_RE = re.compile(r"^\d{1,20}$")


def issue_key_problem(key: object) -> str | None:
    """Why *key* cannot be interpolated into a Jira URL path, or None.

    Issue keys arrive from the model (tool params) or the URL (integration
    proxy path params). An unvalidated key can carry ``../`` — httpx
    normalizes dot segments, so ``issue/../../myself`` becomes a GET of an
    arbitrary path on the Jira host with the stored token — or ``?`` / ``#``
    to append query/fragment data. The shape below is Atlassian's own
    project-key + issue-number format; anything else fails closed.
    """
    if not isinstance(key, str) or not _ISSUE_KEY_RE.fullmatch(key):
        return "must look like PROJECT-123 (a project key, one dash, a number)"
    return None


def page_id_problem(page_id: object) -> str | None:
    """Why *page_id* cannot be interpolated into a Confluence path/CQL, or None.

    Same rationale as :func:`issue_key_problem`: ``../`` in a content path
    reaches arbitrary endpoints on the Confluence host, and an unquoted
    CQL fragment (``ancestor=`` is built by string interpolation) can widen
    a tree walk into an arbitrary search. Content ids are numeric in every
    supported Confluence edition; bare ints pass (they stringify to digits).
    """
    if isinstance(page_id, bool):
        return "must be a numeric content id"
    if isinstance(page_id, int):
        page_id = str(page_id)
    if not isinstance(page_id, str) or not _NUMERIC_ID_RE.fullmatch(page_id):
        return "must be a numeric content id"
    return None


# GitHub path components: owner/repo pairs and single segments (owner, repo
# name, sha/branch ref). Dot-only segments are the traversal payload —
# httpx resolves ``.``/``..`` against the RFC 3986 path-merge rules.
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_URL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def url_segment_problem(value: object) -> str | None:
    """Why *value* cannot be one GitHub URL path segment, or None.

    Single segments cannot carry a slash, so the only traversal left is a
    dot-only segment (``..`` climbs out of ``/repos/{owner}/{repo}/...``
    and httpx normalizes it before the request is sent). The charset also
    excludes ``?``/``#``/``%`` (query, fragment, percent-encoding).
    """
    if not isinstance(value, str) or not _URL_SEGMENT_RE.fullmatch(value):
        return "contains characters that are not allowed in a URL path segment"
    if value in (".", ".."):
        return "must not be a relative path segment"
    return None


def github_repo_problem(repo: object) -> str | None:
    """Why *repo* cannot be interpolated as ``owner/repo``, or None.

    Exactly one slash, each side a valid segment (see
    :func:`url_segment_problem`) — ``../..``, ``a/b/c`` and ``a?b`` all
    fail closed. Covers both the ``repository`` tool parameter and the
    repo pair regex-extracted from a PR URL.
    """
    if not isinstance(repo, str) or not _GITHUB_REPO_RE.fullmatch(repo):
        return "must look like owner/repo"
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return "must look like owner/repo"
    return None


def redact_secret(text: str, secret: str | None) -> str:
    """Replace *secret* in *text* with ``[REDACTED]``.

    Both the raw value and its bytes-repr escaped form are matched: h11 and
    tracebacks quote values via repr, so a pasted trailing newline appears
    there as a literal backslash-n that a raw substring replace would miss.
    Same rule as the ``_redact_key`` helpers in the token/api-key routers.
    """
    if not text or not secret:
        return text
    text = text.replace(secret, "[REDACTED]")
    try:
        escaped = repr(secret.encode("utf-8"))[2:-1]
    except Exception:
        return text
    if escaped and escaped != secret:
        text = text.replace(escaped, "[REDACTED]")
    return text


def _should_bypass_proxy(target_url: str, no_proxy: str) -> bool:
    """Check if target_url matches any entry in the NO_PROXY list."""
    if not no_proxy or not target_url:
        return False
    host = urlparse(target_url).hostname or ""
    if not host:
        return False
    for pattern in no_proxy.split(","):
        pattern = pattern.strip().lower()
        if not pattern:
            continue
        if pattern == "*":
            return True
        if host == pattern or host.endswith("." + pattern.lstrip(".")):
            return True
    return False


def _is_ssrf_enabled() -> bool:
    """SSRF protection is OFF by default. Set SSRF_ENABLED=true to enable."""
    return os.environ.get("SSRF_ENABLED", "").lower() in ("1", "true", "yes")


def validate_outbound_url(url: str) -> None:
    """Validate a URL for SSRF safety before making an outbound request.

    SSRF protection is disabled by default. Enable via SSRF_ENABLED=true env var.
    When enabled, checks scheme, port, and resolves DNS to verify the target IP
    is not in a blocked range (private, loopback, link-local, metadata, etc.).

    Raises SSRFError if the URL is unsafe.
    """
    if not _is_ssrf_enabled():
        return
    validate_url(url)
    parsed = urlparse(url)
    hostname = parsed.hostname
    if hostname:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        resolve_and_validate(hostname, port)


class _SSRFPinningTransport(httpx.AsyncBaseTransport):
    """Close the DNS-rebinding TOCTOU window on agent-facing requests.

    The tools validate a URL (DNS included) BEFORE the request, but httpx
    re-resolves the hostname at connect time - a rebinding DNS server can
    answer the validation lookup with a public IP and the connect lookup
    with 127.0.0.1. This transport re-resolves at request time and pins the
    connection to a validated IP: the URL host is rewritten to the IP, while
    the Host header and TLS SNI (httpcore's sni_hostname extension) keep the
    original name so vhosts and certificate validation behave normally.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def aclose(self) -> None:
        # AsyncBaseTransport.aclose is a no-op; without this override closing
        # the client leaves the inner transport's connection pool open.
        await self._inner.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if _is_ssrf_enabled():
            await self._pin(request)
        return await self._inner.handle_async_request(request)

    async def _pin(self, request: httpx.Request) -> None:
        import asyncio
        import ipaddress

        url = request.url
        host = url.host
        if not host:
            return
        # Literal IPs were already validated by the call site's validate_url;
        # port/scheme checks likewise happened pre-request (several call
        # sites legitimately use non-allowlisted ports, so no re-check here).
        try:
            ipaddress.ip_address(host)
            return
        except ValueError:
            pass
        port = url.port or (443 if url.scheme == "https" else 80)
        # getaddrinfo is blocking - keep it off the event loop.
        safe_ips = await asyncio.to_thread(resolve_and_validate, host, port)
        ip = safe_ips[0]
        # Request.url is a plain attribute - reassigning it before the inner
        # transport sees the request redirects the connection; the proxy
        # CONNECT target and Host header derive from what we set here.
        # copy_with(host=...) brackets IPv6 and preserves the URL's own port;
        # copy_with(netloc=...) cannot parse bracketed IPv6.
        request.url = url.copy_with(host=ip)
        request.headers["Host"] = host if (port == 80 or port == 443) else f"{host}:{port}"
        request.extensions["sni_hostname"] = host
        # Never reuse the pinned connection: httpcore pools by the REWRITTEN
        # origin (scheme, IP, port), so a later request to a different
        # hostname that resolves to the same IP would ride this connection —
        # its TLS session was only ever validated for the first hostname, and
        # its headers (Authorization!) would reach whoever controls the IP.
        # Closing after each response forces a fresh handshake whose
        # certificate is validated for the current hostname.
        request.headers["Connection"] = "close"


def _ssrf_transport_kwargs(ssl_verify: bool, proxy: str | None) -> dict:
    """Transport kwargs for ensure_http_client's clients.

    With SSRF enabled, wrap the real transport in the pinning layer and move
    the proxy onto the inner transport (httpx ignores proxy= when a custom
    transport is passed). Disabled -> proxy as a plain client kwarg.
    """
    if not _is_ssrf_enabled():
        return {"proxy": proxy} if proxy else {}
    return {
        "transport": _SSRFPinningTransport(
            httpx.AsyncHTTPTransport(verify=ssl_verify, proxy=proxy)
        )
    }


def ensure_http_client(context: ToolContext, target_url: str = "") -> httpx.AsyncClient:
    """Return the shared httpx client from context, creating one if needed.

    Uses a generous default timeout since various tools (Kong, Confluence)
    may need longer than 30s. Individual requests can override with
    httpx per-request timeout if needed.

    If target_url matches NO_PROXY, a separate non-proxied client is used.

    NOTE: This returns the shared client. Callers should use
    validate_outbound_url() BEFORE making requests to untrusted URLs.
    Internal/trusted URLs (LLM providers, configured integrations) may
    skip SSRF validation.
    """
    no_proxy = context.cfg("NO_PROXY") or os.environ.get("no_proxy", "")
    bypass = _should_bypass_proxy(target_url, no_proxy)

    ssl_verify = context.ssl_verify

    # Lazy resources live on the SHARED context (copy_for_task's owner
    # reference): a task clone must reuse the session's client, or every
    # parallel task opens its own connection pool that cleanup() never sees.
    owner = getattr(context, "_shared", None) or context

    if bypass:
        if owner.http_client_no_proxy is not None:
            context.http_client_no_proxy = owner.http_client_no_proxy
            return owner.http_client_no_proxy
        # When SSRF is enabled the pinning transport wraps the real one -
        # httpx ignores proxy= alongside a custom transport, so the proxy
        # must live on the INNER transport (none here - this client is
        # explicitly non-proxied).
        owner.http_client_no_proxy = httpx.AsyncClient(
            verify=ssl_verify,
            timeout=_DEFAULT_TIMEOUT,
            trust_env=False,
            max_redirects=0,
            **_ssrf_transport_kwargs(ssl_verify, None),
        )
        context.http_client_no_proxy = owner.http_client_no_proxy
        return owner.http_client_no_proxy

    if owner.http_client is not None:
        context.http_client = owner.http_client
        return owner.http_client

    proxy = context.proxy_url()
    owner.http_client = httpx.AsyncClient(
        verify=ssl_verify,
        timeout=_DEFAULT_TIMEOUT,
        max_redirects=0,
        **_ssrf_transport_kwargs(ssl_verify, proxy),
    )
    context.http_client = owner.http_client
    return owner.http_client
