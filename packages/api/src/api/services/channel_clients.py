"""Thin async outbound clients for QQ official bot / WeCom self-built app.

Base URLs are hardcoded module constants — structurally SSRF-safe (the
caller cannot redirect these clients). Tokens and secrets never appear in
returned errors: every failure path goes through ``_redact``.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

_log = logging.getLogger("agents_universe.channel_clients")

_QQ_BASE = "https://api.sgroup.qq.com"
_QQ_TOKEN_BASE = "https://bots.qq.com"
_WECOM_BASE = "https://qyapi.weixin.qq.com"

_TIMEOUT = 15.0


def _redact(text: str, *secrets: str) -> str:
    """Scrub credentials out of an error message (email_servers pattern)."""
    for secret in secrets:
        if not secret:
            continue
        text = text.replace(secret, "[REDACTED]")
    return text


class ChannelSendError(RuntimeError):
    """Outbound platform send failed; message already scrubbed of secrets."""


class QQClient:
    """QQ official bot API: access token + group message send."""

    def __init__(self, app_id: str, secret: str, token: str = ""):
        self.app_id = app_id
        self._secret = secret
        self._token = token
        self._access_token: str | None = None

    async def get_access_token(self) -> str:
        """Exchange app credentials for a bot access token (cached briefly)."""
        if self._access_token:
            return self._access_token
        # QQ issues a token per app; no expiry is returned in older docs, so
        # cache in-memory for the client instance lifetime (one send flow).
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.get(
                    f"{_QQ_TOKEN_BASE}/appid/{self.app_id}/secret",
                    headers={"Authorization": f"Bot {self.app_id}.{self._secret}"},
                )
                data = resp.json()
        except Exception as exc:
            raise ChannelSendError(
                _redact(f"QQ token request failed: {exc}", self._secret, self._token)
            ) from None
        token = data.get("access_token")
        if not token:
            raise ChannelSendError(
                _redact(
                    f"QQ token request rejected: {data.get('message') or data}",
                    self._secret, self._token,
                )
            )
        self._access_token = token
        return token

    async def test_connection(self) -> str:
        """Fetch an access token as a liveness probe. Returns a short note."""
        await self.get_access_token()
        return "QQ access_token ok"

    async def send_group_message(
        self, group_openid: str, content: str, *, msg_id: str | None = None
    ) -> dict[str, Any]:
        """Send (or passively reply to) a group message.

        ``msg_id`` is the inbound event id — QQ's passive-reply window is
        ~5 minutes; omit to send actively.
        """
        access_token = await self.get_access_token()
        payload: dict[str, Any] = {"content": content, "msg_type": 0}
        if msg_id:
            payload["msg_id"] = msg_id
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.post(
                    f"{_QQ_BASE}/v2/groups/{group_openid}/messages",
                    json=payload,
                    headers={
                        "Authorization": f"Bot {self.app_id}.{access_token}",
                        "Content-Type": "application/json",
                    },
                )
                data = resp.json()
        except Exception as exc:
            raise ChannelSendError(
                _redact(
                    f"QQ group send failed: {exc}",
                    self._secret, self._token, access_token,
                )
            ) from None
        if resp.status_code >= 400 or data.get("code"):
            raise ChannelSendError(
                _redact(
                    f"QQ group send rejected ({resp.status_code}): "
                    f"{data.get('message') or data}",
                    self._secret, self._token, access_token,
                )
            )
        return data


class WeComClient:
    """WeCom self-built app: access token + appchat group send."""

    def __init__(self, corpid: str, corpsecret: str, agentid: str = ""):
        self.corpid = corpid
        self._corpsecret = corpsecret
        self.agentid = agentid
        self._access_token: str | None = None

    async def get_access_token(self) -> str:
        if self._access_token:
            return self._access_token
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.get(
                    f"{_WECOM_BASE}/cgi-bin/gettoken",
                    params={"corpid": self.corpid, "corpsecret": self._corpsecret},
                )
                data = resp.json()
        except Exception as exc:
            raise ChannelSendError(
                _redact(f"WeCom token request failed: {exc}", self._corpsecret)
            ) from None
        if data.get("errcode", 0) != 0:
            raise ChannelSendError(
                _redact(
                    f"WeCom token request rejected: {data.get('errmsg') or data}",
                    self._corpsecret,
                )
            )
        self._access_token = data["access_token"]
        return self._access_token

    async def test_connection(self) -> str:
        await self.get_access_token()
        return "WeCom access_token ok"

    async def appchat_send(self, chatid: str, content: str) -> dict[str, Any]:
        """Send a text message into an internal-WeChat group (appchat)."""
        access_token = await self.get_access_token()
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.post(
                    f"{_WECOM_BASE}/cgi-bin/appchat/send",
                    params={"access_token": access_token},
                    json={
                        "chatid": chatid,
                        "msgtype": "text",
                        "text": {"content": content},
                    },
                )
                data = resp.json()
        except Exception as exc:
            raise ChannelSendError(
                _redact(f"WeCom appchat send failed: {exc}",
                        self._corpsecret, access_token)
            ) from None
        if data.get("errcode", 0) != 0:
            raise ChannelSendError(
                _redact(
                    f"WeCom appchat send rejected: {data.get('errmsg') or data}",
                    self._corpsecret, access_token,
                )
            )
        return data
