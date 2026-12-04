"""llama.cpp provider — self-hosted llama-server, OpenAI-compatible chat completions.

Confirmed against the project's self-hosted llama-server on 2026-11-19:
  Base URL : LLAMACPP_BASE_URL (that server needs no auth)
  Endpoint : POST /v1/chat/completions
  Mode     : router — several models, loaded on demand by the "model" field

Base URL and model come from settings (LLAMACPP_BASE_URL, LLAMACPP_MODEL).

Thinking is disabled via chat_template_kwargs. The Gemma 4 template honours
the flag and the server thinks by default: on 2026-11-23 a short question took
14 completion tokens and 0.4 s with the flag off, 296 tokens and 2.3 s without
it (the reasoning arrives in reasoning_content, which we don't read). Every
agent step would pay that cost, and with a small max_tokens the reasoning can
use the whole budget and leave the content empty. Templates that don't use the
flag ignore it.

JSON mode (response_format json_object) is always on: every caller parses the
reply as one JSON object. On 2026-12-03, without it, Gemma 4 answered 3 of 6
agent turns with its own tool-call syntax ("<|tool_call>call:get_readme{...}")
or with JSON that did not parse, and those turns fell back to the pipeline.
The server then constrains sampling to a JSON object.

IMPORTANT: this module must only be imported via the factory. Never import
it directly from reasoning, routing, or test code.
"""

from __future__ import annotations

import httpx

from app.config import settings
from app.llm.base import LLMMessage, LLMResponse

# Generous: the router may have to load the model into memory on first use.
_TIMEOUT = 120.0


class LlamaCppProvider:
    """Calls a llama-server OpenAI-compatible chat completions endpoint."""

    def __init__(self) -> None:
        self._url = f"{settings.llamacpp_base_url.rstrip('/')}/chat/completions"
        self._model = settings.llamacpp_model

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        payload = {
            "model": self._model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_object"},
        }
        response = httpx.post(self._url, json=payload, timeout=_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        return LLMResponse(
            text=data["choices"][0]["message"]["content"] or "",
            model=data.get("model", self._model),
        )
