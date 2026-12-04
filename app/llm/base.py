"""LLM provider interface — the stable seam all callers depend on.

All reasoning code imports from here, never from a vendor module.
Swapping providers requires zero change to callers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass
class LLMMessage:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass
class LLMResponse:
    text: str
    model: str
    # Raw prompts and full response bodies are NOT stored here or anywhere
    # persistent — AGENTS.md invariant 7.


@runtime_checkable
class LLMProvider(Protocol):
    """Structural protocol every provider implementation must satisfy."""

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> LLMResponse: ...


def parse_json_reply(text: str) -> object:
    """The first JSON value in a reply, also when it is wrapped in a ```json fenced block.

    Models are told to answer with one bare JSON object, but some (e.g. Gemma)
    still fence it, or write several objects in a row (e.g. two agent actions
    at once); only the first counts. Line breaks and tabs written raw inside
    a string (common in Markdown answers) are accepted. Raises json.JSONDecodeError like
    json.loads when the reply doesn't start with JSON.
    """
    text = text.strip()
    if text.startswith("```") and "\n" in text:
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.JSONDecoder(strict=False).raw_decode(text.strip())[0]
