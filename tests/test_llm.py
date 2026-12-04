"""Tests for the LLM provider abstraction.

All tests run offline without credentials — they use the stub provider.
The real llama.cpp provider is smoke-tested only when LLAMACPP_BASE_URL is set
(skipped in CI).
"""

from __future__ import annotations

import inspect
import json
import os
import sys

import httpx
import pytest

from app.llm.base import LLMMessage, LLMProvider, LLMResponse, parse_json_reply
from app.llm.factory import get_provider
from app.llm.stub_provider import StubProvider


def test_factory_returns_stub() -> None:
    """get_provider('stub') must return an instance that satisfies LLMProvider."""
    provider = get_provider("stub")
    assert isinstance(provider, StubProvider)
    # Also verify it satisfies the Protocol structurally
    assert isinstance(provider, LLMProvider)


def test_factory_unknown_provider_errors() -> None:
    """Requesting an unknown provider name must raise ValueError with the name."""
    with pytest.raises(ValueError, match="unknown_xyz"):
        get_provider("unknown_xyz")


def test_stub_is_deterministic() -> None:
    """Same messages → same response; no network involved."""
    stub = StubProvider()
    msgs = [LLMMessage(role="user", content="hello")]
    r1 = stub.complete(msgs)
    r2 = stub.complete(msgs)
    assert r1.text == r2.text
    assert r1.model == r2.model == "stub"


def test_stub_configurable_response() -> None:
    """A stub built with a specific text returns exactly that text.

    This is the hook the grounding tests rely on: instantiate StubProvider
    with a response that names a particular service and assert the reasoning
    layer handles it correctly.
    """
    target = "I recommend service 76 for fuel cell monitoring."
    stub = StubProvider(fixed_response=target)
    result = stub.complete([LLMMessage(role="user", content="what do you recommend?")])
    assert result.text == target


def test_interface_contract() -> None:
    """LlamaCppProvider satisfies the LLMProvider interface without instantiation."""
    from app.llm.llamacpp_provider import LlamaCppProvider

    # Structural check: has complete() with the required parameters
    assert hasattr(LlamaCppProvider, "complete"), "LlamaCppProvider missing complete()"
    sig = inspect.signature(LlamaCppProvider.complete)
    params = sig.parameters
    assert "messages" in params, "complete() missing 'messages' parameter"
    assert "temperature" in params, "complete() missing 'temperature' parameter"
    assert "max_tokens" in params, "complete() missing 'max_tokens' parameter"

    # Return annotation must resolve to LLMResponse (get_type_hints handles
    # the string form produced by `from __future__ import annotations`)
    import typing

    hints = typing.get_type_hints(LlamaCppProvider.complete)
    assert hints.get("return") is LLMResponse, (
        f"complete() return type is {hints.get('return')!r}, expected LLMResponse"
    )


def test_no_vendor_sdk_leak() -> None:
    """Importing app.llm base and factory must not eagerly load the vendor module.

    The vendor module (llamacpp_provider) is loaded only when get_provider('llamacpp')
    is explicitly called. This test resets any previously loaded copy and checks
    the lazy-import boundary holds.
    """
    # Remove any previously loaded llamacpp_provider (other tests may have loaded it)
    vendor_key = "app.llm.llamacpp_provider"
    sys.modules.pop(vendor_key, None)

    # Re-import only the base and factory (these should not trigger vendor load)
    import importlib

    import app.llm.base
    import app.llm.factory

    importlib.reload(app.llm.base)
    importlib.reload(app.llm.factory)

    assert vendor_key not in sys.modules, (
        "app.llm.llamacpp_provider was loaded when importing app.llm.base / "
        "app.llm.factory — vendor import has leaked out of the vendor module"
    )


# ---------------------------------------------------------------------------
# llama.cpp provider — offline request-shape tests + optional live smoke test
# ---------------------------------------------------------------------------


def test_llamacpp_request_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """Posts to <base>/chat/completions with model from settings and thinking disabled."""
    from app.config import settings

    monkeypatch.setattr(settings, "llamacpp_base_url", "http://llm.test/v1/")
    monkeypatch.setattr(settings, "llamacpp_model", "test-model")
    sent: dict = {}

    def fake_post(url: str, *, json: dict, timeout: float) -> httpx.Response:
        sent.update(url=url, json=json)
        body = {"model": "test-model", "choices": [{"message": {"content": "pong"}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = get_provider("llamacpp")
    assert isinstance(provider, LLMProvider)

    result = provider.complete([LLMMessage(role="user", content="ping")], temperature=0.0, max_tokens=16)

    assert sent["url"] == "http://llm.test/v1/chat/completions"
    assert sent["json"]["model"] == "test-model"
    assert sent["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["json"]["response_format"] == {"type": "json_object"}  # every caller parses one JSON object
    assert sent["json"]["max_tokens"] == 16
    # compare fields: test_no_vendor_sdk_leak reloads app.llm.base, so class identity differs
    assert (result.text, result.model) == ("pong", "test-model")


def test_llamacpp_http_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP errors propagate so reasoning/profiling fall back instead of using a bad body."""

    def fake_post(url: str, *, json: dict, timeout: float) -> httpx.Response:
        return httpx.Response(503, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(httpx.HTTPStatusError):
        get_provider("llamacpp").complete([LLMMessage(role="user", content="ping")])


@pytest.mark.skipif(
    not os.getenv("LLAMACPP_BASE_URL"),
    reason="LLAMACPP_BASE_URL not set — skipping live llama.cpp smoke test",
)
def test_llamacpp_smoke() -> None:
    """Live round-trip to the llama.cpp server. Skipped unless LLAMACPP_BASE_URL is set."""
    response = get_provider("llamacpp").complete(
        [LLMMessage(role="user", content="Reply with exactly the word: pong")],
        max_tokens=16,
    )
    assert response.text.strip()
    assert response.model


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1}',
        '  {"a": 1}\n',
        '```json\n{"a": 1}\n```',
        '```\n{"a": 1}\n```\n',
        '{"a": 1}\n{"b": 2}',  # several objects: the first counts
        '```json\n{"a": 1}\n```\n```json\n{"b": 2}\n```',
    ],
)
def test_parse_json_reply_accepts_bare_and_fenced(text: str) -> None:
    assert parse_json_reply(text) == {"a": 1}


@pytest.mark.parametrize("text", ["", "not json", "```json\nnot json\n```", "```json"])
def test_parse_json_reply_rejects_non_json(text: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        parse_json_reply(text)


def test_parse_json_reply_accepts_raw_line_breaks_in_strings() -> None:
    assert parse_json_reply('{"answer": "Two services:\n- **A**\n- **B**"}') == {
        "answer": "Two services:\n- **A**\n- **B**"
    }
