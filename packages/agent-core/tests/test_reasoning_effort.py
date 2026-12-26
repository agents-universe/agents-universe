"""reasoning_effort threading: constructor storage and request-kwargs gating.

The effort must reach reasoning-model request bodies and MUST NOT leak into
non-reasoning requests — chat-completions on gpt-4o-class models and on
OpenAI-compatible gateways (vLLM/Ollama model names) 400 on the unknown
parameter.
"""
from __future__ import annotations

from agent_core.providers.openai import AzureOpenAIProvider, OpenAIProvider
from agent_core.providers.registry import get_provider

_AZURE = {"api_key": "x", "endpoint": "https://example.openai.azure.com"}


def test_constructor_stores_effort():
    p = OpenAIProvider(api_key="x", model="gpt-5", reasoning_effort="high")
    assert p._reasoning_effort == "high"
    assert p._reasoning_kwargs() == {"reasoning_effort": "high"}


def test_omitted_effort_defaults_to_none_and_empty_kwargs():
    p = OpenAIProvider(api_key="x", model="gpt-5")
    assert p._reasoning_effort is None
    assert p._reasoning_kwargs() == {}


def test_reasoning_models_get_effort():
    for model in ("gpt-5", "gpt-5-mini", "o4-mini", "o3", "gpt-6-luna", "gpt-6.3-astra"):
        p = OpenAIProvider(api_key="x", model=model, reasoning_effort="medium")
        assert p._reasoning_kwargs() == {"reasoning_effort": "medium"}, model


def test_non_reasoning_models_never_get_effort():
    # Even with the effort set, non-reasoning and gateway-style names
    # routed through provider "openai" must send an empty kwargs dict.
    # gpt-35-turbo is Azure's GPT-3.5 deployment name — the gpt-N version
    # parse must not sweep it into the gpt-5+ reasoning family.
    for model in ("gpt-4o", "gpt-4.1", "gpt-35-turbo", "glm-5.3", "qwen3-32b"):
        p = OpenAIProvider(api_key="x", model=model, reasoning_effort="high")
        assert p._reasoning_kwargs() == {}, model


def test_tools_force_none_from_gpt_56():
    """gpt-5.6+/gpt-6 reasoning is on by default: Chat Completions + tools
    requires an explicit none (sent even with no user config); a user-set
    effort would 400 and is overridden."""
    for model in ("gpt-5.6-luna", "gpt-6-luna", "gpt-6.2-sol"):
        p = OpenAIProvider(api_key="x", model=model)
        assert p._reasoning_kwargs(has_tools=True) == {"reasoning_effort": "none"}, model
        p2 = OpenAIProvider(api_key="x", model=model, reasoning_effort="high")
        assert p2._reasoning_kwargs(has_tools=True) == {"reasoning_effort": "none"}, model
        # No tools: user config flows through untouched.
        assert p2._reasoning_kwargs() == {"reasoning_effort": "high"}, model


def test_tools_drop_effort_on_gpt_54_to_55():
    """gpt-5.4/5.5 accept tools only WITHOUT an explicit effort (any value
    400s); the configured effort is dropped for the tools request."""
    for model in ("gpt-5.4", "gpt-5.5"):
        p = OpenAIProvider(api_key="x", model=model, reasoning_effort="high")
        assert p._reasoning_kwargs(has_tools=True) == {}, model
        # No tools: effort still flows.
        assert p._reasoning_kwargs() == {"reasoning_effort": "high"}, model


def test_tools_keep_effort_before_gpt_54():
    # The Chat Completions tools+effort restriction starts at gpt-5.4 —
    # older reasoning models keep sending the configured value.
    p = OpenAIProvider(api_key="x", model="gpt-5", reasoning_effort="high")
    assert p._reasoning_kwargs(has_tools=True) == {"reasoning_effort": "high"}
    o = OpenAIProvider(api_key="x", model="o3", reasoning_effort="high")
    assert o._reasoning_kwargs(has_tools=True) == {"reasoning_effort": "high"}


def test_azure_stores_effort_as_explicit_param():
    """AzureOpenAIProvider takes **_kwargs — without explicit params the
    effort would be swallowed silently, leaving Azure configs env-only."""
    az = AzureOpenAIProvider(**_AZURE, model="gpt-5", reasoning_effort="low")
    assert az._reasoning_effort == "low"
    assert az._reasoning_kwargs() == {"reasoning_effort": "low"}
    # thinking_enabled must also be an explicit param (accepted, unused:
    # OpenAI CoT is parse-only — there is no request-side switch).
    az2 = AzureOpenAIProvider(**_AZURE, model="gpt-4o", thinking_enabled=False, reasoning_effort="high")
    assert az2._reasoning_effort == "high"


def test_openai_accepts_thinking_flag_without_storing_request_param():
    # Construction must not TypeError; there is no request-side thinking
    # param to build for OpenAI (CoT arrives parse-only from gateways).
    p = OpenAIProvider(api_key="x", model="gpt-4o", thinking_enabled=False)
    assert p._reasoning_kwargs() == {}


def test_registry_passthrough():
    p = get_provider("openai", {"api_key": "x", "model": "gpt-5", "reasoning_effort": "high"})
    assert p._reasoning_kwargs() == {"reasoning_effort": "high"}
    az = get_provider("azure_openai", {**_AZURE, "model": "gpt-5", "reasoning_effort": "minimal"})
    assert az._reasoning_kwargs() == {"reasoning_effort": "minimal"}
