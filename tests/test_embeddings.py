"""Unit tests for the embeddings client (no DB; network only for the live smoke test)."""

from __future__ import annotations

import os

import httpx
import pytest

from app import embeddings
from app.config import settings


def _fake_post(calls: list, dims: int = 2) -> object:
    def fake_post(url: str, *, json: dict, timeout: float) -> httpx.Response:
        calls.append((url, json))
        # Reverse order: the client must place vectors by "index", not position.
        data = [{"index": i, "embedding": [3.0, 4.0] + [0.0] * (dims - 2)} for i in range(len(json["input"]))][::-1]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

    return fake_post


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> list:
    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1/")
    monkeypatch.setattr(settings, "embedding_model", "test-embed")
    calls: list = []
    monkeypatch.setattr(httpx, "post", _fake_post(calls))
    return calls


def test_disabled_without_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_base_url", "")
    assert embeddings.enabled() is False


def test_query_request_shape_and_normalisation(server: list) -> None:
    assert embeddings.embed_query("wind forecast") == [0.6, 0.8]
    url, payload = server[0]
    assert url == "http://embed.test/v1/embeddings"
    assert payload == {"model": "test-embed", "input": ["task: search result | query: wind forecast"]}


def test_documents_prefixed_and_batched(server: list) -> None:
    docs = [(f"T{i}", f"body {i}") for i in range(20)]
    vectors = embeddings.embed_documents(docs)
    assert len(vectors) == 20
    assert [len(call[1]["input"]) for call in server] == [16, 4]
    assert server[0][1]["input"][0] == "title: T0 | text: body 0"


def test_missing_vector_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, *, json: dict, timeout: float) -> httpx.Response:
        return httpx.Response(200, json={"data": []}, request=httpx.Request("POST", url))

    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1")
    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(ValueError, match="every input"):
        embeddings.embed_query("q")


def test_http_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, *, json: dict, timeout: float) -> httpx.Response:
        return httpx.Response(503, request=httpx.Request("POST", url))

    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1")
    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(httpx.HTTPStatusError):
        embeddings.embed_query("q")


@pytest.mark.skipif(
    not os.getenv("EMBEDDING_BASE_URL"),
    reason="EMBEDDING_BASE_URL not set — skipping live embedding smoke test",
)
def test_embedding_smoke() -> None:
    """Live call: a relevant service must be more similar than an unrelated one."""
    query = embeddings.embed_query("wind power forecast")
    relevant, unrelated = embeddings.embed_documents(
        [("Wind Power Short-Term Forecasting", "Forecasts wind farm output."), ("Sourdough", "How to bake bread.")]
    )

    def dot(a: list[float], b: list[float]) -> float:  # cosine similarity: the vectors are L2-normalised
        return sum(x * y for x, y in zip(a, b, strict=True))

    assert dot(query, relevant) > dot(query, unrelated)
