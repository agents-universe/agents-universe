"""OpenAI provider (also used for Azure OpenAI)."""
from __future__ import annotations

import json
import re
from typing import AsyncIterator
from urllib.parse import urlsplit

import httpx
from openai import AsyncOpenAI

from .base import (
    CompletionResult,
    LLMProvider,
    Message,
    StopReason,
    StreamChunk,
    ToolDefinition,
)
from ..compressor import MAX_OUTPUT_RESERVE


def _gpt_version(model: str) -> tuple[int, int] | None:
    """Parse (major, minor) from a gpt-N[.M] model id; None when absent.

    The major-version window 5-9 keeps two things out of the gpt-5+/gpt-6
    tables: Azure's "gpt-35-turbo" (GPT-3.5) deployment names parse to major
    35, and a far-future "gpt-10" falls back to conservative defaults until
    the window/context tables are reviewed for that generation. Minor
    defaults to 0 ("gpt-6" -> (6, 0)) so tuple compares against (5, 6) work.
    """
    match = re.search(r"gpt-(\d+)(?:\.(\d+))?", model.lower())
    if not match:
        return None
    major = int(match.group(1))
    if not 5 <= major <= 9:
        return None
    minor = int(match.group(2)) if match.group(2) else 0
    return (major, minor)


def is_reasoning_model_id(model: str) -> bool:
    """Whether *model* rejects max_tokens/temperature (needs max_completion_tokens).

    gpt-5+ (incl. gpt-5.6/gpt-6.x) and the o-series are reasoning models;
    gpt-4o-class and gateway names are not. Shared by the providers and the
    API routers' test-connection payloads, which hit the same 400s when they
    send max_tokens to a reasoning model.
    """
    if _gpt_version(model) is not None:
        return True
    # o-series at the id start or after a gateway prefix ("openai/o3-mini").
    return re.search(r"(?:^|[/])o\d", model.lower()) is not None


def _context_window(model: str) -> int:
    m = model.lower()
    ver = _gpt_version(model)
    if ver is not None:
        # gpt-5.6 and the whole gpt-6 family share a 922k input window;
        # gpt-5.0-5.5 keep the 1M name-match.
        if ver >= (5, 6):
            return 922_000
        return 1_000_000
    if any(m.startswith(p) for p in ("o1", "o2", "o3", "o4")):
        return 200_000
    # GLM-5.3 is the flagship (1M context); earlier GLM lines get the fallback.
    # Version-tuple compare, not float(): "5.3.1" is not a float at all (and
    # would raise), while float() would rank 5.10 below 5.3.
    glm_ver = re.match(r"^glm[-_]?(\d+(?:\.\d+)*)", m)
    if glm_ver:
        version = tuple(int(part) for part in glm_ver.group(1).split("."))
        if version >= (5, 3):
            return 1_000_000
    if "gemini" in m:
        return 1_000_000
    # gpt-4o, gpt-4-turbo, gpt-4o-mini, etc.
    return 128_000


def _responses_finish(status: str | None, response: object, has_tool_calls: bool) -> str:
    """Map a Responses API status onto the chat-completions finish_reason vocabulary.

    Consumers only ever normalize through StopReason.from_openai, so the raw
    string must stay within {"stop", "tool_calls", "length", "content_filter"}.
    """
    if status == "incomplete":
        details = getattr(response, "incomplete_details", None)
        reason = getattr(details, "reason", None) if details else None
        if reason == "max_output_tokens":
            return "length"
        # content_filter and any future reasons pass through; unmapped ones
        # normalize to UNKNOWN rather than masquerading as a clean stop.
        return reason or "stop"
    return "tool_calls" if has_tool_calls else "stop"


def _http_timeout() -> httpx.Timeout:
    """Phased request timeout for provider HTTP clients.

    A 60s scalar applied to every phase made READ 60s: a large-prompt
    stream (100k+ token histories) routinely needs over a minute for the
    first chunk, so turns died with "Request timed out" after the SDK's
    retries. The openai SDK adopts a custom http_client's timeout as its
    per-request timeout (overriding its own 600s default), so the phases
    must be right here: read generous, connect tight, write sized for
    multi-MB uploads.
    """
    return httpx.Timeout(300.0, connect=10.0, write=120.0, pool=60.0)


class OpenAIProvider(LLMProvider):
    """OpenAI via the openai SDK."""

    def __init__(self, api_key: str, model: str = "gpt-6-luna", base_url: str | None = None, ssl_verify: bool = False, url_mode: str = "base_url", context_window: int | None = None, thinking_enabled: bool | None = None, reasoning_effort: str | None = None) -> None:
        # Kept for secret_values()/scrub() — the SDK holds its own copy but
        # exposes no accessor, and exception text must be redactable.
        self._api_key = api_key
        # Un-normalized endpoint, read by _use_responses to decide whether this
        # config points at the direct OpenAI API (gateways speak Chat
        # Completions only). None = no override = direct api.openai.com.
        self._raw_base_url = base_url
        kwargs: dict = {"api_key": api_key}
        if base_url:
            b = base_url.rstrip("/")
            if url_mode == "full_url":
                # User provided the complete endpoint URL.
                # Strip /chat/completions suffix if present (SDK re-appends it).
                if b.endswith("/chat/completions"):
                    b = b[: -len("/chat/completions")]
                kwargs["base_url"] = b
            else:
                # Base URL mode: auto-append /v1 if no version segment detected.
                kwargs["base_url"] = b if re.search(r"/v\d+$", b) else f"{b}/v1"
        kwargs["http_client"] = httpx.AsyncClient(verify=ssl_verify, timeout=_http_timeout())
        # One retry still covers transient 429/5xx; the SDK default (2) would
        # stretch a dead endpoint to 3 x 300s reads before surfacing.
        kwargs["max_retries"] = 1
        self._client = AsyncOpenAI(**kwargs)
        self._model = model
        # Per-config override from Settings → AI Models; None = name-matched default.
        self._context_window_override = context_window
        # OpenAI CoT arrives from compatible gateways parse-only — there is no
        # request-side thinking switch, so thinking_enabled is accepted and
        # ignored. reasoning_effort IS request-side: sent to reasoning models
        # only (see _reasoning_kwargs).
        self._reasoning_effort = reasoning_effort

    async def close(self) -> None:
        """Close the SDK's httpx client (connection pool).

        Agent.close() iterates _provider_cache and calls provider.close() on
        every provider; without this override each message leaks a keep-alive
        connection pool for the process lifetime.
        """
        try:
            await self._client.close()
        except Exception:
            pass

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def context_window(self) -> int:
        return self._context_window_override or _context_window(self._model)

    @property
    def supports_tool_calls(self) -> bool:
        return True

    @property
    def supports_vision(self) -> bool:
        _NO_VISION = ("gpt-3.5",)
        return not any(self._model.startswith(p) for p in _NO_VISION)

    def _to_openai_messages(self, messages: list[Message]) -> list[dict]:
        out = []
        for msg in messages:
            if msg.role == "tool":
                out.append({
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "content": msg.content if isinstance(msg.content, str) else json.dumps(msg.content),
                })
            elif isinstance(msg.content, list):
                content = []
                for part in msg.content:
                    if part.get("type") == "image":
                        content.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{part['media_type']};base64,{part['data']}"
                            },
                        })
                    else:
                        content.append({"type": "text", "text": part.get("text", "")})
                d: dict = {"role": msg.role, "content": content}
                if msg.tool_calls:
                    d["tool_calls"] = msg.tool_calls
                out.append(d)
            else:
                d: dict = {"role": msg.role, "content": msg.content}
                if msg.tool_calls:
                    d["tool_calls"] = msg.tool_calls
                out.append(d)
        return out

    def _to_openai_tools(self, tools: list[ToolDefinition]) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    def _to_responses_input(self, messages: list[Message]) -> list[dict]:
        """Convert the shared Message history to Responses API input items.

        Chat and Responses keep different item vocabularies: a tool result is
        a `function_call_output` keyed by call_id (not a `role: tool` message),
        and an assistant turn with tool_calls decomposes into a text message
        plus one `function_call` item per call. Images map to `input_image`
        with a plain data-url string (chat uses an image_url object).
        """
        out: list[dict] = []
        for msg in messages:
            if msg.role == "tool":
                out.append({
                    "type": "function_call_output",
                    "call_id": msg.tool_call_id or "",
                    "output": msg.content if isinstance(msg.content, str) else json.dumps(msg.content),
                })
                continue
            parts: list[dict] = []
            if isinstance(msg.content, list):
                for part in msg.content:
                    if part.get("type") == "image":
                        parts.append({
                            "type": "input_image",
                            "image_url": f"data:{part['media_type']};base64,{part['data']}",
                        })
                    else:
                        parts.append({"type": "input_text", "text": part.get("text", "")})
            else:
                parts.append({"type": "input_text", "text": msg.content or ""})
            if msg.role == "assistant" and msg.tool_calls:
                # A tool-only assistant turn has empty content — skip the
                # message item (an empty-text message can 400) and emit just
                # the function_call items.
                if parts and any(p.get("text") for p in parts):
                    out.append({"type": "message", "role": "assistant", "content": parts})
                for tc in msg.tool_calls:
                    fn = tc.get("function") or {}
                    out.append({
                        "type": "function_call",
                        "call_id": tc.get("id") or "",
                        "name": fn.get("name") or "",
                        "arguments": fn.get("arguments") or "",
                    })
                continue
            out.append({"type": "message", "role": msg.role, "content": parts})
        return out

    def _to_responses_tools(self, tools: list[ToolDefinition]) -> list[dict]:
        # Flat {type, name, description, parameters} — Responses does NOT use
        # the chat-completions nested {"function": {...}} wrapper.
        return [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            }
            for t in tools
        ]

    def _use_responses(self, tools: list[ToolDefinition] | None) -> bool:
        """Route this request through the Responses API instead of Chat Completions.

        Chat Completions + tools is broken or reasoning-hostile on the newest
        gpt generations (gpt-5.6+/gpt-6 require reasoning_effort="none" with
        tools, and astra/6.1-sol/6.2/6.3 do not accept "none" at all — the
        official migration guide points those at /v1/responses). Direct
        api.openai.com is required: OpenAI-compatible gateways (vLLM/Ollama/
        LiteLLM) implement Chat Completions only, and Azure routes through
        deployment URLs with its own api-version contract.
        """
        if not tools:
            return False
        ver = _gpt_version(self._model)
        if ver is None or ver < (5, 6):
            return False
        base = getattr(self, "_raw_base_url", None)
        if base:
            host = urlsplit(base.rstrip("/")).hostname
            if host != "api.openai.com":
                return False
        return True

    def _is_reasoning_model(self) -> bool:
        """gpt-5+/o-series reject max_tokens and temperature (HTTP 400).

        Shared implementation (was duplicated on AzureOpenAIProvider) —
        is_reasoning_model_id is also imported by the API's test-connection
        payloads so they stop sending max_tokens to reasoning models.
        """
        return is_reasoning_model_id(self._model)

    def _fixed_sampling(self) -> bool:
        """Kimi k2.5+/k3 pin temperature server-side and 400 on any other.

        Moonshot's model parameter reference: k3 / k2.7-code fix temperature
        at 1.0, k2.6 at 1.0 (0.6 non-thinking) — "passing any other value
        returns an error, so do not pass it explicitly". The agent never
        passes a temperature, so the provider default 0.0 went on the wire
        and the first message failed with "invalid temperature: only 1 is
        allowed for this model". Omit the field and let the server default
        apply.
        """
        m = self._model.lower()
        ver = re.match(r"^kimi-k(\d+(?:\.\d+)*)", m)
        if not ver:
            return False
        # Version-tuple compare, not float(): "2.10" would rank below "2.5".
        version = tuple(int(part) for part in ver.group(1).split("."))
        return version >= (2, 5)

    def _clamp_max_tokens(self, max_tokens: int) -> int:
        """Cap output tokens at the non-reasoning ceiling.

        Agent configs default max_tokens to 128000; gpt-4o-class models cap
        output at 16384 and reject the raw value with a 400. Reasoning
        models accept large max_completion_tokens and are left untouched.
        GLM is exempt too: thinking there is server-side and cannot be
        disabled, so the gpt-4o ceiling left no budget for reasoning plus
        content and truncated agentic turns before any output (the endpoint
        accepts 128000 — verified against the system-default deployment).
        """
        if self._is_reasoning_model():
            return max_tokens
        if re.match(r"^glm[-_]?\d", self._model.lower()):
            return max_tokens
        return min(max_tokens, MAX_OUTPUT_RESERVE)

    def _reasoning_kwargs(self, has_tools: bool = False) -> dict:
        """Request kwargs that only reasoning models may receive.

        `reasoning_effort` outside the reasoning branch 400s on gpt-4o-class
        models and on OpenAI-compatible gateways (vLLM/Ollama model names) —
        gate on _is_reasoning_model() unconditionally.

        Chat Completions also restricts tools + effort on the newer
        generations (OpenAI migration guide):
          - gpt-5.4/5.5 + tools: any explicit effort 400s — the user's
            configured effort is dropped;
          - gpt-5.6+/gpt-6 + tools: reasoning is on by default, so an
            explicit `none` is REQUIRED (sent here even with no user
            config). These are gateway/Azure fallbacks — direct OpenAI
            routes tool requests to the Responses API instead, where
            effort and tools coexist.
        """
        if not self._is_reasoning_model():
            return {}
        ver = _gpt_version(self._model)
        if has_tools and ver is not None:
            if ver >= (5, 6):
                return {"reasoning_effort": "none"}
            if ver >= (5, 4):
                return {}
        if self._reasoning_effort:
            return {"reasoning_effort": self._reasoning_effort}
        return {}

    async def complete(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> CompletionResult:
        if self._use_responses(tools):
            return await self._complete_responses(messages, tools, max_tokens)
        max_tokens = self._clamp_max_tokens(max_tokens)
        kwargs: dict = dict(
            model=self._model,
            messages=self._to_openai_messages(messages),
        )
        if self._is_reasoning_model():
            kwargs["max_completion_tokens"] = max_tokens
            kwargs.update(self._reasoning_kwargs(bool(tools)))
        else:
            kwargs["max_tokens"] = max_tokens
            if not self._fixed_sampling():
                kwargs["temperature"] = temperature
        if tools:
            kwargs["tools"] = self._to_openai_tools(tools)

        response = await self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        msg = Message(
            role="assistant",
            content=choice.message.content or "",
            tool_calls=[
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in (choice.message.tool_calls or [])
            ] or None,
        )
        raw_stop = choice.finish_reason
        # Some OpenAI-compatible gateways (vLLM/LM Studio/Ollama) omit usage —
        # guard against AttributeError or compression silently fails forever
        # on that gateway .
        usage = response.usage
        return CompletionResult(
            message=msg,
            usage={
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
            } if usage is not None else {},
            model=response.model,
            finish_reason=raw_stop,
            stop_reason=StopReason.from_openai(raw_stop),
        )

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> AsyncIterator[StreamChunk]:
        if self._use_responses(tools):
            async for chunk in self._stream_responses(messages, tools, max_tokens):
                yield chunk
            return
        max_tokens = self._clamp_max_tokens(max_tokens)
        kwargs: dict = dict(
            model=self._model,
            messages=self._to_openai_messages(messages),
            stream=True,
            stream_options={"include_usage": True},
        )
        if self._is_reasoning_model():
            kwargs["max_completion_tokens"] = max_tokens
            kwargs.update(self._reasoning_kwargs(bool(tools)))
        else:
            kwargs["max_tokens"] = max_tokens
            if not self._fixed_sampling():
                kwargs["temperature"] = temperature
        if tools:
            kwargs["tools"] = self._to_openai_tools(tools)

        stream = await self._client.chat.completions.create(**kwargs)
        try:
            async for chunk in stream:
                choice = chunk.choices[0] if chunk.choices else None
                if choice:
                    delta = choice.delta
                    # OpenAI-compatible reasoning gateways (DeepSeek/GLM/vLLM)
                    # put the chain-of-thought here — parse-only, never
                    # requested. Official OpenAI leaves it unset (fine).
                    reasoning = getattr(delta, "reasoning", None) or getattr(delta, "reasoning_content", None)
                    if reasoning:
                        yield StreamChunk(thinking=reasoning)
                    text = delta.content or ""
                    finish = choice.finish_reason
                    normalized = StopReason.from_openai(finish) if finish else None

                    if delta.tool_calls:
                        if text:
                            yield StreamChunk(delta=text, tool_call_delta=None, finish_reason=None)
                        for tc in delta.tool_calls:
                            tc_delta = {
                                "index": tc.index,
                                "id": tc.id or "",
                                "function": {
                                    "name": getattr(tc.function, "name", "") or "",
                                    "arguments": getattr(tc.function, "arguments", "") or "",
                                },
                            }
                            yield StreamChunk(
                                delta="",
                                tool_call_delta=tc_delta,
                                finish_reason=finish,
                                stop_reason=normalized,
                            )
                    else:
                        yield StreamChunk(
                            delta=text,
                            tool_call_delta=None,
                            finish_reason=finish,
                            stop_reason=normalized,
                        )
                # Usage is independent of choices: LiteLLM attaches the final
                # usage object to a chunk that still carries an empty choice,
                # and vLLM reports running stats on ordinary chunks. Gating it
                # on an empty choices list dropped those counts entirely.
                if chunk.usage:
                    yield StreamChunk(
                        usage={
                            "prompt_tokens": chunk.usage.prompt_tokens,
                            "completion_tokens": chunk.usage.completion_tokens,
                        },
                    )
        finally:
            # Task cancellation mid-stream otherwise leaves the httpx
            # connection open until Agent.close(); close it here.
            await stream.close()

    async def _complete_responses(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None,
        max_tokens: int,
    ) -> CompletionResult:
        """Non-streaming Responses API call (see _use_responses for routing)."""
        kwargs: dict = dict(
            model=self._model,
            input=self._to_responses_input(messages),
            max_output_tokens=self._clamp_max_tokens(max_tokens),
        )
        if tools:
            kwargs["tools"] = self._to_responses_tools(tools)
        if self._reasoning_effort:
            # No has_tools restriction here: Responses accepts effort alongside
            # tools (that is the point of routing here); never send temperature.
            kwargs["reasoning"] = {"effort": self._reasoning_effort}

        response = await self._client.responses.create(**kwargs)
        if getattr(response, "status", None) == "failed":
            err = getattr(response, "error", None)
            detail = getattr(err, "message", None) if err else None
            raise RuntimeError(self.scrub(str(detail or "Responses API request failed")))

        text_parts: list[str] = []
        tool_calls: list[dict] = []
        for item in getattr(response, "output", None) or []:
            itype = getattr(item, "type", None)
            if itype == "message":
                for part in getattr(item, "content", None) or []:
                    if getattr(part, "type", None) == "output_text":
                        text_parts.append(part.text or "")
            elif itype == "function_call":
                tool_calls.append({
                    "id": item.call_id,
                    "type": "function",
                    "function": {"name": item.name, "arguments": item.arguments or ""},
                })
        msg = Message(
            role="assistant",
            content="".join(text_parts),
            tool_calls=tool_calls or None,
        )
        usage = getattr(response, "usage", None)
        finish_raw = _responses_finish(getattr(response, "status", None), response, bool(tool_calls))
        return CompletionResult(
            message=msg,
            usage={
                "prompt_tokens": usage.input_tokens,
                "completion_tokens": usage.output_tokens,
            } if usage is not None else {},
            model=getattr(response, "model", None) or self._model,
            finish_reason=finish_raw,
            stop_reason=StopReason.from_openai(finish_raw),
        )

    async def _stream_responses(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None,
        max_tokens: int,
    ) -> AsyncIterator[StreamChunk]:
        """Streaming Responses API call, mapped onto the shared StreamChunk protocol.

        Consumers accumulate tool_call_delta by index with string-concatenated
        arguments (agent._merge_tool_args), so function calls are numbered in
        arrival order and their argument fragments streamed as-is.
        """
        kwargs: dict = dict(
            model=self._model,
            input=self._to_responses_input(messages),
            max_output_tokens=self._clamp_max_tokens(max_tokens),
            stream=True,
        )
        if tools:
            kwargs["tools"] = self._to_responses_tools(tools)
        if self._reasoning_effort:
            kwargs["reasoning"] = {"effort": self._reasoning_effort}

        stream = await self._client.responses.create(**kwargs)
        # Responses correlates argument deltas to their call via item_id;
        # translate that to the positional index chat-completions consumers use.
        item_indexes: dict[str, int] = {}
        next_index = 0
        has_tool_calls = False
        try:
            async for event in stream:
                etype = getattr(event, "type", None)
                if etype == "response.output_text.delta":
                    yield StreamChunk(delta=getattr(event, "delta", "") or "")
                elif etype in (
                    "response.reasoning_text.delta",
                    "response.reasoning_summary_text.delta",
                ):
                    yield StreamChunk(thinking=getattr(event, "delta", "") or "")
                elif etype == "response.output_item.added":
                    item = event.item
                    if getattr(item, "type", None) == "function_call":
                        has_tool_calls = True
                        item_id = getattr(item, "id", None)
                        if item_id:
                            item_indexes[item_id] = next_index
                        yield StreamChunk(tool_call_delta={
                            "index": next_index,
                            "id": getattr(item, "call_id", "") or "",
                            "function": {
                                "name": getattr(item, "name", "") or "",
                                "arguments": "",
                            },
                        })
                        next_index += 1
                elif etype == "response.function_call_arguments.delta":
                    idx = item_indexes.get(getattr(event, "item_id", ""))
                    if idx is not None:
                        yield StreamChunk(tool_call_delta={
                            "index": idx,
                            "id": "",
                            "function": {
                                "name": "",
                                "arguments": getattr(event, "delta", "") or "",
                            },
                        })
                elif etype in ("response.completed", "response.incomplete"):
                    response = event.response
                    if getattr(response, "status", None) == "failed":
                        err = getattr(response, "error", None)
                        detail = getattr(err, "message", None) if err else None
                        raise RuntimeError(self.scrub(str(detail or "Responses API stream failed")))
                    finish_raw = _responses_finish(
                        getattr(response, "status", None), response, has_tool_calls
                    )
                    yield StreamChunk(
                        finish_reason=finish_raw,
                        stop_reason=StopReason.from_openai(finish_raw),
                    )
                    usage = getattr(response, "usage", None)
                    if usage is not None:
                        yield StreamChunk(usage={
                            "prompt_tokens": usage.input_tokens,
                            "completion_tokens": usage.output_tokens,
                        })
                elif etype == "response.failed":
                    response = getattr(event, "response", None)
                    err = getattr(response, "error", None) if response else None
                    detail = getattr(err, "message", None) if err else None
                    detail = detail or getattr(event, "message", None)
                    raise RuntimeError(self.scrub(str(detail or "Responses API stream failed")))
                elif etype == "response.error":
                    raise RuntimeError(self.scrub(
                        str(getattr(event, "message", None) or "Responses API stream error")
                    ))
        finally:
            # Same cancellation semantics as the chat stream: closing here
            # releases the httpx connection instead of leaking it to close().
            try:
                await stream.close()
            except Exception:
                pass

    async def embed(self, text: str) -> list[float]:
        response = await self._client.embeddings.create(
            model="text-embedding-3-small",
            input=text,
        )
        return response.data[0].embedding


class AzureOpenAIProvider(OpenAIProvider):
    """Azure OpenAI — uses AsyncAzureOpenAI SDK for proper deployment URL routing."""

    def __init__(
        self,
        api_key: str,
        endpoint: str = "",
        model: str = "gpt-6-luna",
        api_version: str = "2024-08-01-preview",
        ssl_verify: bool = False,
        context_window: int | None = None,
        thinking_enabled: bool | None = None,
        reasoning_effort: str | None = None,
        **_kwargs,
    ) -> None:
        from openai import AsyncAzureOpenAI
        base = endpoint.strip().rstrip("/")
        parsed = urlsplit(base)
        if not base:
            raise ValueError("Azure OpenAI requires an endpoint")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Azure OpenAI endpoint must be an HTTP or HTTPS URL with a hostname")
        # Same _api_key contract as OpenAIProvider (no super().__init__ here).
        self._api_key = api_key
        # Azure deployments never route to the Responses API — the hostname
        # check in _use_responses excludes any non-api.openai.com endpoint.
        self._raw_base_url = base
        self._client = AsyncAzureOpenAI(
            api_key=api_key,
            azure_endpoint=base,
            azure_deployment=model,
            api_version=api_version,
            http_client=httpx.AsyncClient(verify=ssl_verify, timeout=_http_timeout()),
            max_retries=1,
        )
        self._model = model
        self._display_model = model
        # Per-config override from Settings → AI Models; None = name-matched default.
        self._context_window_override = context_window
        # Explicit params (not swallowed by **_kwargs): Azure configs must
        # honor the same thinking/effort overrides as plain openai configs —
        # silently dropping them would leave Azure env-only with no error.
        # thinking_enabled itself is still ignored: OpenAI CoT is parse-only.
        self._reasoning_effort = reasoning_effort

    async def complete(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> CompletionResult:
        max_tokens = self._clamp_max_tokens(max_tokens)
        kwargs: dict = dict(
            model=self._model,
            messages=self._to_openai_messages(messages),
        )
        # Azure rejects max_completion_tokens for non-reasoning
        # models (gpt-4o and earlier API versions error with 400). Base class
        # splits by reasoning model — Azure must too.
        if self._is_reasoning_model():
            kwargs["max_completion_tokens"] = max_tokens
            kwargs.update(self._reasoning_kwargs(bool(tools)))
        else:
            kwargs["max_tokens"] = max_tokens
            if not self._fixed_sampling():
                kwargs["temperature"] = temperature
        if tools:
            kwargs["tools"] = self._to_openai_tools(tools)

        response = await self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        msg = Message(
            role="assistant",
            content=choice.message.content or "",
            tool_calls=[
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in (choice.message.tool_calls or [])
            ] or None,
        )
        raw_stop = choice.finish_reason
        # Some OpenAI-compatible gateways (vLLM/LM Studio/Ollama) omit usage —
        # guard against AttributeError or compression silently fails forever
        # on that gateway .
        usage = response.usage
        return CompletionResult(
            message=msg,
            usage={
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
            } if usage is not None else {},
            model=response.model,
            finish_reason=raw_stop,
            stop_reason=StopReason.from_openai(raw_stop),
        )

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> AsyncIterator[StreamChunk]:
        max_tokens = self._clamp_max_tokens(max_tokens)
        kwargs: dict = dict(
            model=self._model,
            messages=self._to_openai_messages(messages),
            stream=True,
            stream_options={"include_usage": True},
        )
        if self._is_reasoning_model():
            kwargs["max_completion_tokens"] = max_tokens
            kwargs.update(self._reasoning_kwargs(bool(tools)))
        else:
            kwargs["max_tokens"] = max_tokens
            if not self._fixed_sampling():
                kwargs["temperature"] = temperature
        if tools:
            kwargs["tools"] = self._to_openai_tools(tools)

        stream = await self._client.chat.completions.create(**kwargs)
        try:
            async for chunk in stream:
                choice = chunk.choices[0] if chunk.choices else None
                if choice:
                    delta = choice.delta
                    # Same reasoning-channel parse as the OpenAI path above —
                    # Azure-fronted gateways (DeepSeek via Azure) emit it too.
                    reasoning = getattr(delta, "reasoning", None) or getattr(delta, "reasoning_content", None)
                    if reasoning:
                        yield StreamChunk(thinking=reasoning)
                    text = delta.content or ""
                    finish = choice.finish_reason
                    normalized = StopReason.from_openai(finish) if finish else None

                    if delta.tool_calls:
                        if text:
                            yield StreamChunk(delta=text, tool_call_delta=None, finish_reason=None)
                        for tc in delta.tool_calls:
                            tc_delta = {
                                "index": tc.index,
                                "id": tc.id or "",
                                "function": {
                                    "name": getattr(tc.function, "name", "") or "",
                                    "arguments": getattr(tc.function, "arguments", "") or "",
                                },
                            }
                            yield StreamChunk(
                                delta="",
                                tool_call_delta=tc_delta,
                                finish_reason=finish,
                                stop_reason=normalized,
                            )
                    else:
                        yield StreamChunk(
                            delta=text,
                            tool_call_delta=None,
                            finish_reason=finish,
                            stop_reason=normalized,
                        )
                # Same independent usage capture as the OpenAI path: gateways
                # may attach usage to a chunk that still carries a choice.
                if chunk.usage:
                    yield StreamChunk(
                        usage={
                            "prompt_tokens": chunk.usage.prompt_tokens,
                            "completion_tokens": chunk.usage.completion_tokens,
                        },
                    )
        finally:
            # Task cancellation mid-stream otherwise leaves the httpx
            # connection open until Agent.close(); close it here.
            await stream.close()
