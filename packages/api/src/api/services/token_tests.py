"""Shared "test this credential against its service" logic.

Used by both ``/api/tokens/{service_key}/test`` (user_tokens) and
``/api/projects/{project_id}/secrets/{secret_id}/test`` (project_secrets)
so the two storage scopes behave identically for git / jira / confluence.
"""
from __future__ import annotations

import logging
import traceback

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def test_service_token(
    service_key: str,
    plain: str,
    base_url: str | None,
    db: AsyncSession,
    user_id: str,
    project_id: str | None = None,
) -> dict:
    """Run a live connectivity check for ``plain`` against the service.

    ``base_url`` is the user's custom endpoint override (``None`` means
    fall back to system config inside each client). ``project_id`` enables
    the ``jira:email`` lookup to fall back to project_secrets when the
    credential lives in a project (agent-configured integrations).
    Never raises: returns ``{"ok": False, "error": ...}`` on failure.
    """
    # service_key may or may not contain ":" (e.g. "git", "jira", "jira:email", "kong:dev")
    provider = service_key.split(":", 1)[0]

    def _redact(text: str, *secrets: str) -> str:
        """Scrub the submitted credential(s) out of an error message.

        Jira/Confluence gateways echo the credential in 401 bodies ("Bad
        credentials: <token>") — returning that verbatim to the client prints
        the key it just submitted. httpx/h11 render an illegal header value
        as a bytes repr, where a key with a control character appears escaped
        (\\n, \\xe4), so that form is masked too. Same rule as api_keys.py /
        tokens.py.
        """
        for secret in secrets:
            if not secret:
                continue
            text = text.replace(secret, "[REDACTED]")
            try:
                escaped = repr(secret.encode("utf-8"))[2:-1]
            except Exception:
                escaped = ""
            if escaped and escaped != secret:
                text = text.replace(escaped, "[REDACTED]")
        return text

    email = ""  # bound in the jira/confluence branches; referenced by _redact in except
    try:
        if provider == "git":
            from api.services.git_client import GitClient
            import httpx
            from api.config import get_settings as _cfg
            cfg = _cfg()
            git = GitClient(token=plain, base_url=base_url or "")
            async with httpx.AsyncClient(timeout=10.0, trust_env=True, verify=cfg.git_ssl_verify) as http:
                resp = await http.get(f"{git.api_url}/user", headers=git._headers)
            if resp.status_code == 200:
                login = resp.json().get("login", "")
                return {"ok": True, "provider": provider, "login": login}
            return {"ok": False, "provider": provider, "error": f"HTTP {resp.status_code}"}

        elif provider == "jira" and ":" not in service_key:
            from api.services.jira_client import JiraClient
            import httpx
            from api.config import get_settings as _cfg
            cfg = _cfg()
            effective_base = base_url or cfg.atlassian_base_url
            if not effective_base:
                return {"ok": False, "provider": provider, "error": "No base URL configured - set one in integration settings or system config"}
            email = await _resolve_atlassian_email(db, user_id, project_id, cfg, effective_base)
            if email is None:
                return {"ok": False, "provider": provider, "error": "Jira Email not configured - save it first"}
            jira = JiraClient(api_token=plain, email=email, base_url=base_url or "")
            async with httpx.AsyncClient(timeout=10.0, trust_env=True, verify=cfg.atlassian_ssl_verify) as http:
                resp = await http.get(f"{jira.base_url}/rest/api/2/myself", headers=jira._headers)
            if resp.status_code == 200:
                return {"ok": True, "provider": provider, "display_name": resp.json().get("displayName", "")}
            return {"ok": False, "provider": provider, "error": f"HTTP {resp.status_code}: {_redact(resp.text[:200], plain, email)}"}

        elif provider == "confluence" and ":" not in service_key:
            from api.services.confluence_client import ConfluenceClient
            import httpx
            from api.config import get_settings as _cfg
            cfg = _cfg()
            effective_base = base_url or cfg.atlassian_base_url
            if not effective_base:
                return {"ok": False, "provider": provider, "error": "No base URL configured - set one in integration settings or system config"}
            email = await _resolve_atlassian_email(db, user_id, project_id, cfg, effective_base)
            if email is None:
                return {"ok": False, "provider": provider, "error": "Jira Email not configured - save it first"}
            conf = ConfluenceClient(api_token=plain, email=email, base_url=base_url or "")
            async with httpx.AsyncClient(timeout=10.0, trust_env=True, verify=cfg.atlassian_ssl_verify) as http:
                resp = await http.get(f"{conf._rest_base}/user/current", headers=conf._headers)
            if resp.status_code == 200:
                return {"ok": True, "provider": provider, "display_name": resp.json().get("displayName", "")}
            return {"ok": False, "provider": provider, "error": f"HTTP {resp.status_code}: {_redact(resp.text[:200], plain, email)}"}

        else:
            # jira:email, kong:*, and other plain values - no live test
            return {"ok": True, "provider": provider, "note": "saved"}

    except Exception as exc:
        # str(exc) can embed the submitted credential ("Incorrect API key
        # provided: sk-...") — never return it raw, and never print the raw
        # traceback either: the same message is in the stack, and print_exc
        # bypasses the log pipeline entirely. Log the redacted form, the
        # same rule api_keys.py / tokens.py already follow.
        error = _redact(str(exc) or "Token test failed", plain, email) or "Token test failed"
        logger.error(
            "Token test failed for %s: %s",
            service_key, _redact(traceback.format_exc(), plain, email),
        )
        return {"ok": False, "provider": provider, "error": error}


async def _resolve_atlassian_email(
    db, user_id: str, project_id: str | None, cfg, base_url: str = "",
) -> str | None:
    """Resolve the Atlassian account email: user_tokens first, then
    project_secrets (agent-configured integrations may store it per-project).
    Returns ``None`` when the credential needs an email but none is stored.

    ``base_url`` is the effective base (per-user override or system default)
    — the email requirement must follow the auth mode of the URL actually
    tested, not the system default's shape."""
    from api.models.user import UserToken
    from api.services.token_vault import decrypt

    # Resolve the email in bearer mode too: it is used for credential scrubbing
    # as well as basic auth, so a server error that echoes it must be redacted
    # regardless of auth type.
    email_result = await db.execute(
        select(UserToken).where(
            UserToken.service_key == "jira:email",
            UserToken.user_id == user_id,
        )
    )
    email_token = email_result.scalar_one_or_none()
    if email_token:
        return decrypt(email_token.encrypted_value, user_id)

    if project_id:
        from api.models.project_secret import ProjectSecret
        from api.services.token_vault import decrypt_project_secret

        # Match both the legacy NULL environment and the normalized "" —
        # .first() keeps a pre-normalization duplicate row from raising.
        from sqlalchemy import or_

        ps_result = await db.execute(
            select(ProjectSecret).where(
                ProjectSecret.project_id == project_id,
                ProjectSecret.service_key == "jira:email",
                or_(ProjectSecret.environment.is_(None), ProjectSecret.environment == ""),
                ProjectSecret.secret_name == "default",
                ProjectSecret.is_active == True,  # noqa: E712
            )
        )
        ps = ps_result.scalars().first()
        if ps:
            return decrypt_project_secret(ps.encrypted_value, project_id)
    from api.config import atlassian_auth_type_for
    if atlassian_auth_type_for(base_url or cfg.atlassian_base_url) == "bearer":
        # Not needed for the request, but None would wrongly report
        # "Jira Email not configured" before the live credential test.
        return ""
    return None
