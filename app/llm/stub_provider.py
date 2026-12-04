"""Stub LLM provider — deterministic, offline, no credentials.

Used by all tests. Configurable fixed response lets the grounding tests
simulate "the LLM named service X" and assert grounding behaviour.
"""

from __future__ import annotations

from app.llm.base import LLMMessage, LLMResponse

_DEFAULT_RESPONSE = "stub response"


class StubProvider:
    """Returns a fixed response without any network calls.

    Args:
        fixed_response: The text returned from every complete() call.
            Defaults to a recognisable sentinel. Override in tests to
            simulate specific LLM outputs (e.g. "I recommend service 76").
    """

    def __init__(self, fixed_response: str = _DEFAULT_RESPONSE) -> None:
        self._response = fixed_response

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        return LLMResponse(text=self._response, model="stub")
