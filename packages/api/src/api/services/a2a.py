"""A2A (Agent2Agent) protocol adapter for published agents.

Maps the A2A data model onto the publish runtime: a *task* is one
``conversation_runs`` row (one turn), a *context* is the publish
conversation it ran in, and the agent run itself is untouched — the
adapter only reshapes auth'd HTTP+JSON-RPC traffic into ``run_turn``
calls and its events back into A2A frames.

Dual dialect: clients speak either A2A v1.0 (PascalCase methods,
member-name part discriminators, ``TASK_STATE_*`` enums, wrapper stream
events) or the 0.3 legacy dialect (``message/send``-style methods,
``kind`` discriminators, lowercase states). The dialect is picked from
the request's method name and every outbound frame is rendered in it.

Security invariants (see credential-leak-redaction memory):

- Auth is delegated to ``routers.publish._authorize_publish_key``; keys
  are only ever read from the Authorization / X-API-Key header.
- The Agent Card is public metadata (it must be, for discovery) and
  never contains keys, tokens, or non-public project details.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from api.config import get_settings

# ── JSON-RPC / A2A error codes ──────────────────────────────────────────────

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
PUSH_NOTIFICATION_NOT_SUPPORTED = -32003
UNSUPPORTED_OPERATION = -32004
VERSION_NOT_SUPPORTED = -32009

# Methods that map to an operation we implement. The dialect follows the
# method name: slash-form methods are 0.3 legacy, PascalCase are v1.0.
_METHOD_OPS: dict[str, str] = {
    # legacy 0.3
    "message/send": "send",
    "message/stream": "stream",
    "tasks/get": "get",
    "tasks/list": "list",
    "tasks/cancel": "cancel",
    "tasks/resubscribe": "subscribe",
    # v1.0
    "SendMessage": "send",
    "SendStreamingMessage": "stream",
    "GetTask": "get",
    "ListTasks": "list",
    "CancelTask": "cancel",
    "SubscribeToTask": "subscribe",
}

# Known-but-refused methods: answering with the spec's dedicated error code
# beats a generic method-not-found (capability validation, spec 3.3.4).
_REFUSED_METHODS: dict[str, tuple[int, str]] = {
    "tasks/pushNotificationConfig/set": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "tasks/pushNotificationConfig/get": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "tasks/pushNotificationConfig/list": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "tasks/pushNotificationConfig/delete": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "CreateTaskPushNotificationConfig": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "GetTaskPushNotificationConfig": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "ListTaskPushNotificationConfigs": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "DeleteTaskPushNotificationConfig": (
        PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported"),
    "GetExtendedAgentCard": (
        UNSUPPORTED_OPERATION, "Extended agent card is not supported"),
    "agent/getAuthenticatedExtendedCard": (
        UNSUPPORTED_OPERATION, "Extended agent card is not supported"),
}


def resolve_method(method: str) -> tuple[str | None, str | None, tuple[int, str] | None]:
    """Map a JSON-RPC method to (op, dialect, refused_error).

    ``dialect`` is "legacy" (0.3 shapes) or "v1" — only meaningful when an
    op is returned; a refused method returns its dedicated error instead.
    """
    if method in _REFUSED_METHODS:
        return None, None, _REFUSED_METHODS[method]
    op = _METHOD_OPS.get(method)
    if op is None:
        return None, None, None
    dialect = "legacy" if "/" in method else "v1"
    return op, dialect, None


def is_supported_version(header_value: str | None) -> bool:
    """True when the optional ``A2A-Version`` header is absent or 0.x/1.x."""
    if not header_value:
        return True
    major = header_value.strip().split(".", 1)[0]
    return major in ("0", "1")


# ── Envelopes ───────────────────────────────────────────────────────────────


def rpc_result(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(
    request_id: Any,
    code: int,
    message: str,
    *,
    reason: str | None = None,
    **metadata: object,
) -> dict:
    """JSON-RPC error with a google.rpc.ErrorInfo-shaped ``data`` entry."""
    info: dict[str, object] = {"@type": "type.googleapis.com/google.rpc.ErrorInfo"}
    if reason:
        info["reason"] = reason
    info["domain"] = "a2a-protocol.org"
    if metadata:
        info["metadata"] = {k: v for k, v in metadata.items() if v is not None}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message, "data": [info]},
    }


class RpcInvalidParams(Exception):
    """Raised by inbound parsing; the dispatcher maps it to -32602."""

    def __init__(self, message: str, *, reason: str = "INVALID_PARAMS", **metadata: object):
        super().__init__(message)
        self.message = message
        self.reason = reason
        self.metadata = metadata


class RpcTaskNotFound(Exception):
    """Raised when a task id does not resolve inside this publish."""

    def __init__(self, task_id: str | None = None):
        super().__init__("Task not found")
        self.task_id = task_id


class RpcTaskNotCancelable(Exception):
    def __init__(self, task_id: str | None = None):
        super().__init__("Task is not in a cancelable state")
        self.task_id = task_id


# ── Dialect shapes ──────────────────────────────────────────────────────────

# Legacy 0.3 states are lowercase / hyphenated; v1.0 uses ProtoJSON enums.
_STATE_TO_V1: dict[str, str] = {
    "submitted": "TASK_STATE_SUBMITTED",
    "working": "TASK_STATE_WORKING",
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "canceled": "TASK_STATE_CANCELED",
    "input-required": "TASK_STATE_INPUT_REQUIRED",
    "auth-required": "TASK_STATE_AUTH_REQUIRED",
    "rejected": "TASK_STATE_REJECTED",
}
_STATE_TO_LEGACY: dict[str, str] = {v: k for k, v in _STATE_TO_V1.items()}


def out_state(state: str, dialect: str) -> str:
    """Render a state (either casing) in the target dialect."""
    if dialect == "legacy":
        return _STATE_TO_LEGACY.get(state, state.lower())
    return _STATE_TO_V1.get(state, state.upper() if state.islower() else state)


def normalize_state(value: str) -> str | None:
    """Accept either casing from a client filter; None when unrecognized."""
    if value in _STATE_TO_V1:
        return value
    if value in _STATE_TO_LEGACY:
        return _STATE_TO_LEGACY[value]
    return None


def iso_ts(dt: datetime | None = None) -> str:
    """ISO 8601 UTC with milliseconds and Z suffix (spec 5.6.1)."""
    if dt is None:
        from api.models._compat import now_utc
        dt = now_utc()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S.')}{dt.microsecond // 1000:03d}Z"


def out_role(role: str, dialect: str) -> str:
    if dialect == "legacy":
        # 0.3 role enum is user/agent (v1.0 renamed the second to ROLE_ASSISTANT).
        return "agent" if role in ("assistant", "ROLE_ASSISTANT", "agent") else "user"
    return "ROLE_ASSISTANT" if role in ("assistant", "ROLE_ASSISTANT", "agent") else "ROLE_USER"


def out_text_part(text: str, dialect: str) -> dict:
    if dialect == "legacy":
        return {"kind": "text", "text": text}
    return {"text": text}


def out_file_part(
    url: str, dialect: str, *, filename: str | None = None, media_type: str | None = None
) -> dict:
    if dialect == "legacy":
        file: dict[str, object] = {"fileUri": url}
        if filename:
            file["name"] = filename
        if media_type:
            file["mimeType"] = media_type
        return {"kind": "file", "file": file}
    part: dict[str, object] = {"url": url}
    if filename:
        part["filename"] = filename
    if media_type:
        part["mediaType"] = media_type
    return part


def out_message(
    message_id: str,
    role: str,
    text: str,
    dialect: str,
    *,
    context_id: str | None = None,
    task_id: str | None = None,
) -> dict:
    msg: dict[str, object] = {
        "messageId": message_id,
        "role": out_role(role, dialect),
        "parts": [out_text_part(text, dialect)] if text else [],
    }
    if context_id:
        msg["contextId"] = context_id
    if task_id:
        msg["taskId"] = task_id
    if dialect == "legacy":
        msg["kind"] = "message"
    return msg


def out_task(
    *,
    task_id: str,
    context_id: str,
    state: str,
    dialect: str,
    status_message: dict | None = None,
    artifacts: list[dict] | None = None,
    history: list[dict] | None = None,
    status_timestamp: datetime | None = None,
) -> dict:
    status: dict[str, object] = {
        "state": out_state(state, dialect),
        "timestamp": iso_ts(status_timestamp),
    }
    if status_message is not None:
        status["message"] = status_message
    task: dict[str, object] = {
        "id": task_id,
        "contextId": context_id,
        "status": status,
    }
    if artifacts is not None:
        task["artifacts"] = artifacts
    if history:
        task["history"] = history
    if dialect == "legacy":
        task["kind"] = "task"
    return task


def send_result(task: dict, dialect: str) -> dict:
    """SendMessage response: v1 wraps in the SendMessageResponse oneof;
    legacy returns the Task object itself (``kind: "task"``)."""
    if dialect == "legacy":
        return task
    return {"task": task}


def status_update_event(
    *, task_id: str, context_id: str, state: str, dialect: str,
    final: bool = False, status_message: dict | None = None,
) -> dict:
    status: dict[str, object] = {"state": out_state(state, dialect), "timestamp": iso_ts()}
    if status_message is not None:
        status["message"] = status_message
    if dialect == "legacy":
        event: dict[str, object] = {
            "taskId": task_id, "contextId": context_id, "status": status,
            "final": final, "kind": "status-update",
        }
        return event
    return {"statusUpdate": {"taskId": task_id, "contextId": context_id, "status": status}}


def artifact_update_event(
    *, task_id: str, context_id: str, artifact: dict, dialect: str, append: bool,
) -> dict:
    if dialect == "legacy":
        return {
            "taskId": task_id, "contextId": context_id, "artifact": artifact,
            "append": append, "lastChunk": False, "kind": "artifact-update",
        }
    return {
        "artifactUpdate": {"taskId": task_id, "contextId": context_id,
                           "artifact": artifact, "append": append}
    }


# ── Inbound message parsing ─────────────────────────────────────────────────

_MEDIA_URL_PREFIX = "/api/media/"


@dataclass
class InboundMessage:
    """One parsed A2A request message, dialect-normalized."""

    text: str = ""
    message_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    context_id: str | None = None
    task_id: str | None = None
    # Media-URL file parts (cheap prefix candidates; deep validation stays
    # in the run kernel, same split as RunRequest.attachments).
    attachments: list[dict] = field(default_factory=list)


def parse_inbound_message(params: dict) -> InboundMessage:
    """Extract text + context/task ids from a SendMessage(S/Request) params.

    Both dialects' part shapes are accepted regardless of which method name
    was used (spec A.2.2: servers MAY accept both forms during overlap).
    Raises RpcInvalidParams on structurally unusable input.
    """
    if not isinstance(params, dict):
        raise RpcInvalidParams("params must be an object", reason="INVALID_PARAMS")
    msg = params.get("message")
    if not isinstance(msg, dict):
        raise RpcInvalidParams("params.message is required", reason="MISSING_MESSAGE")
    role = msg.get("role")
    if role not in ("user", "ROLE_USER"):
        raise RpcInvalidParams(
            "Only user messages are accepted", reason="UNSUPPORTED_ROLE", role=str(role)
        )
    parts = msg.get("parts")
    if not isinstance(parts, list) or not parts:
        raise RpcInvalidParams("message.parts must be a non-empty array")

    out = InboundMessage(message_id=str(msg.get("messageId") or uuid.uuid4()))
    text_chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            raise RpcInvalidParams("message.parts entries must be objects")
        kind = part.get("kind")
        if kind == "text" or (kind is None and "text" in part and "url" not in part
                              and "raw" not in part and "file" not in part
                              and "data" not in part):
            text_chunks.append(str(part.get("text") or ""))
        elif kind == "file" or "url" in part or "raw" in part:
            _parse_file_part(part, out)
        elif kind == "data" or "data" in part:
            # Structured data parts carry no conversational text here; they
            # are ignored rather than rejected (forward compatibility).
            continue
        else:
            raise RpcInvalidParams(
                "Unsupported message part", reason="UNSUPPORTED_PART", kind=str(kind)
            )
    out.text = "\n".join(c for c in text_chunks if c).strip()
    if not out.text and not out.attachments:
        raise RpcInvalidParams("message must contain text or file parts")
    # Same ≤10 bound as RunRequest.attachments and the WS message path —
    # without it a client could push an unbounded part list past the caps
    # every other entry point enforces.
    if len(out.attachments) > 10:
        raise RpcInvalidParams(
            "message may carry at most 10 file parts", reason="TOO_MANY_ATTACHMENTS"
        )
    context_id = msg.get("contextId")
    task_id = msg.get("taskId")
    if context_id is not None:
        if not isinstance(context_id, str) or not (1 <= len(context_id) <= 100):
            raise RpcInvalidParams("message.contextId must be 1-100 characters")
        out.context_id = context_id
    if task_id is not None:
        if not isinstance(task_id, str) or not (1 <= len(task_id) <= 36):
            raise RpcInvalidParams("message.taskId must be a task id")
        out.task_id = task_id
    return out


def _parse_file_part(part: dict, out: InboundMessage) -> None:
    """Collect a file part as an attachment candidate (media URLs only)."""
    if "raw" in part and part.get("raw"):
        raise RpcInvalidParams(
            "Base64 file parts are not supported — upload via the publish upload API",
            reason="RAW_PART_UNSUPPORTED",
        )
    if part.get("kind") == "file":
        file = part.get("file")
        if not isinstance(file, dict):
            raise RpcInvalidParams("file part must carry a file object")
        if file.get("fileBytes"):
            raise RpcInvalidParams(
                "Base64 file parts are not supported — upload via the publish upload API",
                reason="RAW_PART_UNSUPPORTED",
            )
        url = file.get("fileUri") or file.get("url")
        name = file.get("name")
        media_type = file.get("mimeType")
    else:
        url = part.get("url")
        name = part.get("filename")
        media_type = part.get("mediaType")
    if not isinstance(url, str) or not url.startswith(_MEDIA_URL_PREFIX):
        raise RpcInvalidParams(
            "File parts must reference /api/media/ URLs from the publish upload API",
            reason="UNSUPPORTED_FILE_URL",
        )
    out.attachments.append({
        "url": url,
        "name": str(name) if name else None,
        "media_type": str(media_type) if media_type else None,
    })


# ── Artifacts from a finished run ───────────────────────────────────────────


def artifact_from_collector(collector, dialect: str) -> dict | None:
    """One artifact holding the final reply of a CollectingTransport run."""
    parts: list[dict] = []
    if collector.content:
        parts.append(out_text_part(collector.content, dialect))
    for img in collector.images or []:
        if isinstance(img, dict) and img.get("url"):
            parts.append(out_file_part(
                str(img["url"]), dialect,
                filename=str(img.get("id") or img.get("name") or "") or None,
                media_type="image/png" if str(img["url"]).lower().endswith(".png") else None,
            ))
    for f in collector.files or []:
        if isinstance(f, dict) and f.get("url"):
            parts.append(out_file_part(
                str(f["url"]), dialect,
                filename=str(f.get("name") or "") or None,
                media_type=f.get("media_type"),
            ))
    if not parts:
        return None
    end = collector.stream_end or {}
    artifact_id = str(end.get("message_id") or uuid.uuid4())
    return {"artifactId": artifact_id, "parts": parts}


def artifact_from_message(msg, dialect: str) -> dict | None:
    """Artifact built from a persisted assistant Message row (GetTask)."""
    parts: list[dict] = []
    if msg.content:
        parts.append(out_text_part(msg.content, dialect))
    refs = _parse_json(msg.knowledge_refs)
    for img in (refs or {}).get("images") or []:
        if isinstance(img, dict) and img.get("url"):
            parts.append(out_file_part(str(img["url"]), dialect,
                                       filename=str(img.get("id") or "") or None))
    for f in (refs or {}).get("attachments") or []:
        if isinstance(f, dict) and f.get("url"):
            parts.append(out_file_part(str(f["url"]), dialect,
                                       filename=str(f.get("name") or "") or None,
                                       media_type=f.get("media_type")))
    if not parts:
        return None
    return {"artifactId": str(msg.message_id), "parts": parts}


def _parse_json(raw, default=None):
    if not raw:
        return default
    import json
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


# ── Agent Card ──────────────────────────────────────────────────────────────


def a2a_urls(publish_id: str) -> dict:
    """Absolute card/endpoint URLs for API responses and the UI."""
    base = get_settings().app_base_url.rstrip("/")
    return {
        "card_url": f"{base}/api/p/{publish_id}/agent-card.json",
        "endpoint_url": f"{base}/api/p/{publish_id}/a2a",
    }


def build_agent_card(publish, agent: dict | None) -> dict:
    """Agent Card served at the publish's well-known paths.

    Hybrid shape: ``supportedInterfaces`` (v1.0, normative) plus a
    top-level ``url`` (0.3 legacy clients read that field), and security
    schemes carrying both the v1 oneof member and the legacy OpenAPI
    ``type``/``scheme`` keys under one scheme name — unknown fields are
    ignored per dialect, so one document serves both.
    """
    urls = a2a_urls(str(publish.publish_id))
    endpoint = urls["endpoint_url"]
    name = publish.title or (agent or {}).get("display_name") or publish.agent_slug
    description = publish.description or (agent or {}).get("description") or name
    skill_id = (agent or {}).get("slug") or publish.agent_slug
    skill_name = (agent or {}).get("display_name") or skill_id
    skill_desc = (agent or {}).get("description") or description
    return {
        "name": name,
        "description": description,
        # Legacy 0.3 top-level endpoint; v1 clients read supportedInterfaces.
        "url": endpoint,
        "supportedInterfaces": [
            {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "version": "1.0.0",
        "capabilities": {"streaming": True, "pushNotifications": False},
        "securitySchemes": {
            "publishKey": {
                # Legacy OpenAPI form (0.3) alongside the v1 oneof member.
                "type": "http",
                "scheme": "bearer",
                "httpAuthSecurityScheme": {
                    "scheme": "Bearer",
                    "bearerFormat": "publish API key",
                    "description": "Publish API key, sent as an Authorization bearer token",
                },
            }
        },
        "securityRequirements": [{"schemes": {"publishKey": {"list": []}}}],
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": skill_id,
                "name": skill_name,
                "description": skill_desc,
                "tags": [],
            }
        ],
    }
