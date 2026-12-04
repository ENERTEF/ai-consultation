# EnerTEF AI Consultation — LLM Provider Abstraction

## Interface

All reasoning code imports from `app.llm`, never from a vendor module:

```python
from app.llm import LLMProvider, LLMMessage, LLMResponse, get_provider

provider = get_provider()  # uses LLM_PROVIDER env var, default "stub"

response: LLMResponse = provider.complete(
    messages=[
        LLMMessage(role="system", content="You are a helpful assistant."),
        LLMMessage(role="user", content="Which service handles EV charging?"),
    ],
    temperature=0.2,
    max_tokens=1024,
)
print(response.text)
```

### Types

```python
@dataclass
class LLMMessage:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass
class LLMResponse:
    text: str
    model: str
    # Raw prompts and full response bodies are never stored (AGENTS.md invariant 7)


class LLMProvider(Protocol):
    def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> LLMResponse: ...
```

## Provider selection

| Setting | Env var | Default | Effect |
|---------|---------|---------|--------|
| `llm_provider` | `LLM_PROVIDER` | `"stub"` | Which provider the factory returns |
| `llamacpp_base_url` | `LLAMACPP_BASE_URL` | `http://localhost:8080/v1` | llama.cpp server, used when provider is `"llamacpp"` |
| `llamacpp_model` | `LLAMACPP_MODEL` | `unsloth/Qwen3.6-35B-A3B:Q4_K_XL` | Model the llama.cpp router should serve |

```bash
# A real model (the production compose sets llamacpp)
LLM_PROVIDER=llamacpp
LLAMACPP_BASE_URL=https://llm.example.eu/v1

# CI / local without a key (default)
# LLM_PROVIDER not set → factory uses "stub"
```

### Factory

```python
from app.llm import get_provider

provider = get_provider()  # from settings
provider = get_provider("stub")  # explicit
provider = get_provider("llamacpp")  # self-hosted llama.cpp server
```

Unknown names raise `ValueError`.

## Providers

### Stub (default, `"stub"`)

`app/llm/stub_provider.py` — deterministic, offline, no credentials.

```python
from app.llm.stub_provider import StubProvider

# Default: returns "stub response"
stub = StubProvider()

# Configurable: for grounding tests
stub = StubProvider(fixed_response="I recommend service 76.")
result = stub.complete([LLMMessage(role="user", content="...")])
assert result.text == "I recommend service 76."
```

The configurable response is the hook that the grounding tests use: build a
stub that names a specific service ID and assert the reasoning layer only
surfaces that service if it was in the retrieved candidate set.

### llama.cpp (`"llamacpp"`)

`app/llm/llamacpp_provider.py` — self-hosted `llama-server` on the internal
network, OpenAI-compatible REST API over httpx. No credentials.

**Confirmed against the project's self-hosted server on 2026-11-19:**
- Base URL: set with `LLAMACPP_BASE_URL`; the project's own server URL is
  deployment configuration and is not kept in the repository
- Endpoint: `POST /v1/chat/completions`
- Auth: none
- Router mode: the server hosts several models and loads the one named in the
  request's `model` field on demand. `GET /v1/models` lists them. Picking an
  unloaded model can evict another one, and the first request may be slow
  (the provider uses a 120 s timeout).
- Default model: `unsloth/Qwen3.6-35B-A3B:Q4_K_XL`, chosen over Gemma 4
  26B for fewer wrong services and fewer agent fallbacks, at a longer
  response time; results in [retrieval.md](retrieval.md#evaluation).

The provider always sends `chat_template_kwargs: {"enable_thinking": false}`.
Qwen3-family models think by default and, with the 128-token extraction budget,
returned empty content (`finish_reason: length`), which silently disabled
context extraction. Templates that don't use the flag ignore it.

Data stays on infrastructure we operate, which suits the privacy boundary;
prompts are still not logged or stored (invariant 7).

## Swapping providers

To add a new provider (e.g. a local Ollama model):

1. Create `app/llm/ollama_provider.py` implementing `complete()` with the
   same signature.
2. Add a branch in `app/llm/factory.py`.
3. No other code changes. The reasoning layer is unaware.

## Security notes

- The llama.cpp provider sends no credentials; its server URL is deployment
  configuration, kept out of the repository and never logged.
- `LLMResponse` carries only `text` and `model`. Raw prompts and full response
  bodies are not persisted anywhere (AGENTS.md invariant 7).
- Vendor modules are imported lazily (inside the factory branch), so
  importing `app.llm` loads no vendor code.
