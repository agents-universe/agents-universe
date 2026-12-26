"""Responses API routing, input conversion, and stream/completion mapping.

gpt-5.6+/gpt-6 tool calls route through /v1/responses (Chat Completions
either 400s or forces reasoning off). These tests pin the routing predicate,
the Message→input-item conversion, and the StreamChunk contract consumers
rely on (positional tool_call index, string-concatenated arguments).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.providers.base import Message, StopReason, ToolDefinition
from agent_core.providers.openai import (
    OpenAIProvider,
    AzureOpenAIProvider,
    _responses_finish,
    is_reasoning_model_id,
)

_TOOLS = [ToolDefinition(name="get_weather", description="d", parameters={"type": "object"})]
_MSGS = [Message(role="user", content="hi")]


def _provider(model: str = "gpt-6-luna", **kwargs) -> OpenAIProvider:
    return OpenAIProvider(api_key="x", model=model, **kwargs)


# ---------------------------------------------------------------- predicate

def test_use_responses_predicate_matrix():
    # direct + tools + gpt-6 → Responses
    assert _provider()._use_responses(_TOOLS) is True
    assert _provider("gpt-5.6-luna")._use_responses(_TOOLS) is True
    # no tools → Chat Completions (gpt-6 without tools works there)
    assert _provider()._use_responses(None) is False
    assert _provider()._use_responses([]) is False
    # gateway base_url → Chat Completions only
    gw = _provider(base_url="https://gateway.example.com/v1")
    assert gw._use_responses(_TOOLS) is False
    # explicit direct endpoint keeps Responses
    direct = _provider(base_url="https://api.openai.com/v1")
    assert direct._use_responses(_TOOLS) is True
    # pre-5.6 generations and non-gpt ids stay on Chat Completions
    assert _provider("gpt-5.4")._use_responses(_TOOLS) is False
    assert _provider("gpt-4o")._use_responses(_TOOLS) is False
    assert _provider("glm-5.3")._use_responses(_TOOLS) is False


def test_azure_never_routes_to_responses():
    az = AzureOpenAIProvider(
        api_key="x", endpoint="https://example.openai.azure.com", model="gpt-6-luna"
    )
    assert az._use_responses(_TOOLS) is False
    assert az._raw_base_url == "https://example.openai.azure.com"


def test_is_reasoning_model_id():
    for mid in ("gpt-5", "gpt-5.6-luna", "gpt-6-luna", "gpt-6.3-astra", "o3", "o4-mini",
                "openai/o3-mini"):
        assert is_reasoning_model_id(mid), mid
    for mid in ("gpt-4o", "gpt-4.1", "gpt-35-turbo", "glm-5.3", "qwen3-32b", "ollama/llama3"):
        assert not is_reasoning_model_id(mid), mid


# --------------------------------------------------------- input conversion

def test_to_responses_input_tool_roundtrip():
    p = _provider()
    msgs = [
        Message(role="system", content="sys"),
        Message(role="user", content="hi"),
        Message(role="assistant", content="thinking...", tool_calls=[
            {"id": "call_1", "type": "function",
             "function": {"name": "get_weather", "arguments": "{\"city\":\"SF\"}"}},
        ]),
        Message(role="tool", content="sunny", tool_call_id="call_1"),
        Message(role="assistant", content="done"),
    ]
    items = p._to_responses_input(msgs)
    assert [i["type"] for i in items] == [
        "message", "message", "message", "function_call", "function_call_output", "message",
    ]
    assert items[0]["role"] == "system"
    assert items[0]["content"] == [{"type": "input_text", "text": "sys"}]
    fc = items[3]
    assert fc == {"type": "function_call", "call_id": "call_1",
                  "name": "get_weather", "arguments": "{\"city\":\"SF\"}"}
    out = items[4]
    assert out == {"type": "function_call_output", "call_id": "call_1", "output": "sunny"}
    # assistant text before its tool_calls is preserved
    assert items[2]["content"] == [{"type": "input_text", "text": "thinking..."}]


def test_to_responses_input_images():
    p = _provider()
    msgs = [Message(role="user", content=[
        {"type": "text", "text": "look"},
        {"type": "image", "media_type": "image/png", "data": "AAAA"},
    ])]
    items = p._to_responses_input(msgs)
    assert items[0]["content"] == [
        {"type": "input_text", "text": "look"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
    ]


def test_to_responses_input_skips_empty_assistant_text():
    # A tool-only assistant turn (content="") must not emit an empty-text
    # message item — only the function_call.
    p = _provider()
    msgs = [
        Message(role="user", content="hi"),
        Message(role="assistant", content="", tool_calls=[
            {"id": "call_1", "type": "function",
             "function": {"name": "f", "arguments": "{}"}},
        ]),
        Message(role="tool", content="ok", tool_call_id="call_1"),
    ]
    items = p._to_responses_input(msgs)
    assert [i["type"] for i in items] == ["message", "function_call", "function_call_output"]


def test_to_responses_tools_is_flat():
    p = _provider()
    assert p._to_responses_tools(_TOOLS) == [{
        "type": "function", "name": "get_weather", "description": "d",
        "parameters": {"type": "object"},
    }]


# ------------------------------------------------------------ non-streaming

def _ns(**kw):
    return SimpleNamespace(**kw)


def _completed_response(has_tool: bool, status: str = "completed"):
    output = [_ns(type="message", content=[_ns(type="output_text", text="hello")])]
    if has_tool:
        output.append(_ns(type="function_call", call_id="call_x", name="get_weather",
                          arguments='{"city":"SF"}'))
    return _ns(
        status=status,
        output=output,
        model="gpt-6-luna",
        usage=_ns(input_tokens=11, output_tokens=7),
        incomplete_details=_ns(reason="max_output_tokens") if status == "incomplete" else None,
        error=None,
    )


@pytest.mark.asyncio
async def test_complete_routes_to_responses_and_parses():
    p = _provider()
    p._client.responses.create = AsyncMock(return_value=_completed_response(has_tool=True))
    p._client.chat.completions.create = AsyncMock()

    result = await p.complete(_MSGS, tools=_TOOLS, max_tokens=128000, temperature=0.7)

    p._client.chat.completions.create.assert_not_called()
    kwargs = p._client.responses.create.await_args.kwargs
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["max_output_tokens"] == 128000
    assert "temperature" not in kwargs
    assert kwargs["tools"] == p._to_responses_tools(_TOOLS)
    assert "reasoning" not in kwargs  # no user effort configured

    assert result.message.content == "hello"
    assert result.message.tool_calls == [
        {"id": "call_x", "type": "function",
         "function": {"name": "get_weather", "arguments": '{"city":"SF"}'}},
    ]
    assert result.usage == {"prompt_tokens": 11, "completion_tokens": 7}
    assert result.finish_reason == "tool_calls"
    assert result.stop_reason == StopReason.TOOL_USE


@pytest.mark.asyncio
async def test_complete_maps_status_and_usage():
    p = _provider(reasoning_effort="xhigh")
    # no tools → chat path is used, so drive _complete_responses directly
    p._client.responses.create = AsyncMock(return_value=_completed_response(has_tool=False))
    result = await p._complete_responses(_MSGS, None, 4096)
    kwargs = p._client.responses.create.await_args.kwargs
    assert kwargs["reasoning"] == {"effort": "xhigh"}
    assert result.finish_reason == "stop"
    assert result.stop_reason == StopReason.END_TURN
    assert result.message.tool_calls is None

    # incomplete + max_output_tokens → length / MAX_TOKENS
    p._client.responses.create = AsyncMock(
        return_value=_completed_response(has_tool=False, status="incomplete")
    )
    result = await p._complete_responses(_MSGS, None, 4096)
    assert result.finish_reason == "length"
    assert result.stop_reason == StopReason.MAX_TOKENS


def test_responses_finish_mapping():
    done = _ns(incomplete_details=None)
    assert _responses_finish("completed", done, has_tool_calls=False) == "stop"
    assert _responses_finish("completed", done, has_tool_calls=True) == "tool_calls"
    inc = _ns(incomplete_details=_ns(reason="max_output_tokens"))
    assert _responses_finish("incomplete", inc, has_tool_calls=False) == "length"


# ---------------------------------------------------------------- streaming

class _FakeStream:
    def __init__(self, events):
        self._events = events
        self.closed = False

    def __aiter__(self):
        async def gen():
            for e in self._events:
                yield e
        return gen()

    async def close(self):
        self.closed = True


def _stream_events():
    return [
        _ns(type="response.created"),
        _ns(type="response.output_item.added", item=_ns(type="reasoning", id="rs_1")),
        _ns(type="response.reasoning_summary_text.delta", delta="think-1"),
        _ns(type="response.output_item.added",
            item=_ns(type="message", id="msg_1")),
        _ns(type="response.output_text.delta", delta="hello "),
        _ns(type="response.output_text.delta", delta="world"),
        _ns(type="response.output_item.added",
            item=_ns(type="function_call", id="fc_1", call_id="call_a",
                     name="get_weather")),
        _ns(type="response.function_call_arguments.delta", item_id="fc_1", delta='{"city":'),
        _ns(type="response.function_call_arguments.delta", item_id="fc_1", delta='"SF"}'),
        _ns(type="response.completed", response=_ns(
            status="completed",
            model="gpt-6-luna",
            usage=_ns(input_tokens=5, output_tokens=2),
            incomplete_details=None,
            error=None,
        )),
    ]


@pytest.mark.asyncio
async def test_stream_maps_events_to_stream_chunks():
    p = _provider()
    fake = _FakeStream(_stream_events())
    p._client.responses.create = AsyncMock(return_value=fake)

    chunks = [c async for c in p.stream(_MSGS, tools=_TOOLS, max_tokens=1000)]

    # thinking / text deltas
    thinking = [c.thinking for c in chunks if c.thinking]
    assert thinking == ["think-1"]
    text = "".join(c.delta for c in chunks if c.delta)
    assert text == "hello world"

    # tool call: stable positional index, id+name first, args concatenated
    tc_chunks = [c.tool_call_delta for c in chunks if c.tool_call_delta]
    assert tc_chunks[0]["index"] == 0
    assert tc_chunks[0]["id"] == "call_a"
    assert tc_chunks[0]["function"]["name"] == "get_weather"
    args = "".join(tc["function"]["arguments"] for tc in tc_chunks)
    assert args == '{"city":"SF"}'

    # terminal chunks: finish first, then usage (chat-path order)
    finishes = [c for c in chunks if c.stop_reason]
    assert finishes[-1].stop_reason == StopReason.TOOL_USE
    assert finishes[-1].finish_reason == "tool_calls"
    usages = [c.usage for c in chunks if c.usage]
    assert usages == [{"prompt_tokens": 5, "completion_tokens": 2}]

    # cancellation/close parity with the chat stream
    assert fake.closed is True


@pytest.mark.asyncio
async def test_stream_failed_event_raises_scrubbed():
    # api_key is the credential the scrub must remove from the raised text.
    p = OpenAIProvider(api_key="sk-SECRET", model="gpt-6-luna")
    fake = _FakeStream([
        _ns(type="response.failed",
            response=_ns(error=_ns(message="bad key sk-SECRET"), status="failed"),
            message=None),
    ])
    p._client.responses.create = AsyncMock(return_value=fake)
    with pytest.raises(RuntimeError) as exc:
        _ = [c async for c in p.stream(_MSGS, tools=_TOOLS)]
    # secret_values scrub applied to the raised text
    assert "sk-SECRET" not in str(exc.value)
    assert "[REDACTED]" in str(exc.value)
    assert fake.closed is True
