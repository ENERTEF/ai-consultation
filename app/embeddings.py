"""Dense embeddings from an OpenAI-compatible /v1/embeddings endpoint.

Deployed as a CPU llama.cpp server running embeddinggemma-2 (see the `embed`
service in docker-compose.yml). Confirmed 2026-11-19 with
ggml-org/embeddinggemma-2-GGUF:Q8_0 on llama.cpp b12464, mean pooling:
response {"data": [{"index": i, "embedding": [...]}, ...]}.

EmbeddingGemma expects task prefixes on queries and documents. They are a
model quirk and stay in this module; callers pass plain text.
"""

from __future__ import annotations

import math

import httpx

from app.config import settings

_TIMEOUT = 30.0
_BATCH = 16


def enabled() -> bool:
    return bool(settings.embedding_base_url)


def _embed(texts: list[str]) -> list[list[float]]:
    response = httpx.post(
        f"{settings.embedding_base_url.rstrip('/')}/embeddings",
        json={"model": settings.embedding_model, "input": texts},
        timeout=_TIMEOUT,
    )
    response.raise_for_status()
    vectors: list[list[float] | None] = [None] * len(texts)
    for item in response.json()["data"]:
        vector = [float(x) for x in item["embedding"]]
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        vectors[item["index"]] = [x / norm for x in vector]
    complete = [v for v in vectors if v is not None]
    if len(complete) != len(texts):
        raise ValueError("Embedding server did not return a vector for every input")
    return complete


def embed_query(query: str) -> list[float]:
    """L2-normalised embedding of a search query."""
    return _embed([f"task: search result | query: {query}"])[0]


def embed_documents(documents: list[tuple[str, str]]) -> list[list[float]]:
    """L2-normalised embeddings of (title, text) pairs, in input order."""
    texts = [f"title: {title} | text: {text}" for title, text in documents]
    return [v for i in range(0, len(texts), _BATCH) for v in _embed(texts[i : i + _BATCH])]
