"""Provider factory — maps a name to a concrete LLMProvider.

Vendor modules are imported lazily (inside each branch) so that:
  - importing app.llm does NOT pull in vendor-specific code at startup;
  - the llamacpp_provider module is only loaded when "llamacpp" is requested.

Callers should use get_provider() rather than importing vendor modules.
"""

from __future__ import annotations

from app.llm.base import LLMProvider

_KNOWN_PROVIDERS = ("stub", "llamacpp")


def get_provider(name: str | None = None) -> LLMProvider:
    """Return a provider instance for *name*.

    Args:
        name: "stub" or "llamacpp". Defaults to the value of the
              ``llm_provider`` setting (env LLM_PROVIDER, default "stub").

    Raises:
        ValueError: for unknown provider names.
        RuntimeError: if a real provider's credentials are missing.
    """
    if name is None:
        from app.config import settings

        name = settings.llm_provider

    if name == "stub":
        from app.llm.stub_provider import StubProvider

        return StubProvider()

    if name == "llamacpp":
        from app.llm.llamacpp_provider import LlamaCppProvider

        return LlamaCppProvider()

    raise ValueError(f"Unknown LLM provider: {name!r}. Known providers: {_KNOWN_PROVIDERS}")
