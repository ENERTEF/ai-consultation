"""Tests for the chat API.

DB-dependent tests require DATABASE_URL and are skipped in local dev.
DB-free tests patch app.routers.chat.recommend and run without a database.

Anonymous requests get the retrieved list only (no LLM call); requests with
X-Debug-Sub (stub auth) are signed in and get LLM extraction and explanations.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from alembic import command
from app.llm.base import LLMMessage, LLMProvider, LLMResponse
from app.llm.stub_provider import StubProvider
from app.main import app
from app.reasoning import Evidence, EvidenceFigure, Recommendation, RecommendationResult
from app.retrieval import ScoreBreakdown
from app.routers.chat import get_llm_provider

DATABASE_URL = os.getenv("DATABASE_URL")
SEED_FILE = Path(__file__).parent / "fixtures" / "services.json"

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_EXTRACTION_NULL = '{"node_code": null, "capability_codes": []}'
_EXTRACTION_DSO = '{"node_code": "DSO", "capability_codes": []}'
_EXTRACTION_INVALID = '{"node_code": "FOO_NODE", "capability_codes": ["BAD_CAP"]}'

# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


class CyclingStub:
    """Returns a different fixed response on each call (cycling)."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = responses
        self._idx = 0

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        resp = self._responses[self._idx % len(self._responses)]
        self._idx += 1
        return LLMResponse(text=resp, model="cycling-stub")


class CountingStub(StubProvider):
    """StubProvider that counts calls, to prove a path makes none."""

    def __init__(self, fixed_response: str = _EXTRACTION_NULL) -> None:
        super().__init__(fixed_response=fixed_response)
        self.calls = 0

    def complete(self, messages: list[LLMMessage], **kwargs: object) -> LLMResponse:
        self.calls += 1
        return super().complete(messages, **kwargs)


class ErrorProvider:
    def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        raise RuntimeError("LLM unavailable")


# ---------------------------------------------------------------------------
# Dummy RecommendationResult for DB-free tests
# ---------------------------------------------------------------------------

_DUMMY_REC = RecommendationResult(
    recommendations=[
        Recommendation(
            service_id=9001,
            title="Data-Driven Fuel Cell Performance and Degradation Modelling",
            owner="Example Lab",
            node_code="H2",
            score=0.55,
            score_breakdown=ScoreBreakdown(text=0.55, node=0.0, capability=0.0),
            why="Relevant to your query.",
        )
    ],
    summary="Found 1 matching service.",
    used_llm=True,
)

# ---------------------------------------------------------------------------
# DB fixture (same pattern as test_retrieval.py and test_reasoning.py)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db_engine() -> Iterator[sa.Engine]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping chat integration tests")

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(alembic_cfg, "head")

    from app.ingest import run as ingest_run

    ingest_run(SEED_FILE)

    engine = sa.create_engine(DATABASE_URL)
    yield engine

    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM service_capability"))
        conn.execute(sa.text("DELETE FROM service"))
    engine.dispose()

    command.downgrade(alembic_cfg, "base")


# ---------------------------------------------------------------------------
# Async client helpers
# ---------------------------------------------------------------------------


async def _make_client(provider: LLMProvider | None = None) -> AsyncClient:
    overrides = {}
    if provider is not None:
        overrides[get_llm_provider] = lambda: provider
    app.dependency_overrides.update(overrides)
    transport = ASGITransport(app=app)
    return AsyncClient(transport=transport, base_url="http://test")


# ---------------------------------------------------------------------------
# Test 1: POST /api/chat returns recommendations (DB)
# ---------------------------------------------------------------------------


async def test_guest_gets_retrieved_list_only(db_engine: sa.Engine) -> None:
    """Anonymous chat: code-selected list with score breakdown, no LLM call, no explanations, no cookie."""
    stub = CountingStub()
    app.dependency_overrides[get_llm_provider] = lambda: stub
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/chat", json={"message": "energy monitoring"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert resp.status_code == 200
    data = resp.json()
    assert stub.calls == 0, "An anonymous chat turn must not call the LLM"
    assert len(data["recommendations"]) > 0, "Expected non-empty recommendations"
    for rec in data["recommendations"]:
        assert rec["why"] is None
        assert isinstance(rec["score"], float)
        bd = rec["score_breakdown"]
        assert set(bd) == {"text", "node", "capability", "dense"}
        assert bd["dense"] is None  # dense search is off in tests
        assert bd["text"] + bd["node"] + bd["capability"] == pytest.approx(rec["score"], abs=1e-3)
    assert data["used_llm"] is False
    assert "sign in" in data["reply"].lower()
    assert data["context"] == {"node_code": None, "capability_codes": []}
    assert "set-cookie" not in resp.headers, "The server keeps no per-user state, so it sets no cookie"


# ---------------------------------------------------------------------------
# Test 2: context accumulates across turns (DB)
# ---------------------------------------------------------------------------


async def test_signed_in_user_gets_llm_and_no_state_carries_over(db_engine: sa.Engine) -> None:
    """Signed in: LLM extraction and explanation run. Each turn stands alone; nothing carries over."""
    stub = CyclingStub(
        [
            _EXTRACTION_DSO,  # turn 1 extraction → DSO
            '{"summary": "llm summary", "explanations": {}}',  # turn 1 reasoning
            _EXTRACTION_NULL,  # turn 2 extraction → nothing
            '{"summary": "llm summary", "explanations": {}}',  # turn 2 reasoning
        ]
    )
    app.dependency_overrides[get_llm_provider] = lambda: stub
    headers = {"X-Debug-Sub": "test-sub-chat-user"}
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r1 = await c.post("/api/chat", json={"message": "I work for a DSO"}, headers=headers)
            r2 = await c.post("/api/chat", json={"message": "what monitoring services exist"}, headers=headers)
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert r1.status_code == r2.status_code == 200
    d1, d2 = r1.json(), r2.json()
    assert d1["used_llm"] is True
    assert d1["reply"] == "llm summary"
    assert d1["context"]["node_code"] == "DSO"
    assert all(rec["why"] for rec in d1["recommendations"]), "Signed-in users get an explanation per result"
    assert d2["context"]["node_code"] is None, "No server-side state: turn 2 must not inherit turn 1's node"


# ---------------------------------------------------------------------------
# Test 3: invalid codes from extractor are dropped (fail-closed) — no DB
# ---------------------------------------------------------------------------


async def test_extracted_codes_validated() -> None:
    """Extractor returning unknown codes must NOT apply them to UserContext.

    recommend() is patched to avoid DB access so this runs without a database.
    """
    stub = StubProvider(fixed_response=_EXTRACTION_INVALID)
    app.dependency_overrides[get_llm_provider] = lambda: stub
    try:
        with patch("app.routers.chat.recommend", return_value=_DUMMY_REC):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.post(
                    "/api/chat", json={"message": "tell me about grid services"}, headers={"X-Debug-Sub": "alice"}
                )
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert resp.status_code == 200
    ctx = resp.json()["context"]
    assert ctx["node_code"] != "FOO_NODE", (
        "Invalid node code 'FOO_NODE' was applied to the context — fail-closed violated"
    )
    assert "BAD_CAP" not in ctx["capability_codes"], (
        "Invalid capability 'BAD_CAP' was applied to the context — fail-closed violated"
    )


# ---------------------------------------------------------------------------
# Test 4: guest chat not persisted to any DB table (DB)
# ---------------------------------------------------------------------------


async def test_guest_chat_not_persisted(db_engine: sa.Engine) -> None:
    """After a guest chat exchange, no row is written to user_profile (invariant 5)."""
    stub = StubProvider(fixed_response=_EXTRACTION_NULL)
    app.dependency_overrides[get_llm_provider] = lambda: stub
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/chat", json={"message": "energy services"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert resp.status_code == 200

    # No guest data must be written to the durable store (invariant 5)
    with db_engine.connect() as conn:
        count = conn.execute(sa.text("SELECT COUNT(*) FROM user_profile")).scalar()
    assert count == 0, (
        f"user_profile has {count} row(s) after a guest chat — guest personal data must not be persisted"
    )


# ---------------------------------------------------------------------------
# Test 6: LLM failure → HTTP 200 with used_llm=False (DB)
# ---------------------------------------------------------------------------


async def test_llm_failure_degrades_chat(db_engine: sa.Engine) -> None:
    """If the LLM provider raises on every call, the endpoint still returns 200.

    extract_context() catches the error (returns empty hints).
    recommend() catches the error (returns templated text, used_llm=False).
    """
    app.dependency_overrides[get_llm_provider] = ErrorProvider
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/chat", json={"message": "energy monitoring"}, headers={"X-Debug-Sub": "alice"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert resp.status_code == 200
    data = resp.json()
    assert data["used_llm"] is False, "used_llm should be False when the LLM provider raised"
    assert "recommendations" in data
    assert "reply" in data


# ---------------------------------------------------------------------------
# Test: a slow chat turn must not block the event loop
# ---------------------------------------------------------------------------


async def test_slow_chat_does_not_block_event_loop() -> None:
    """While one chat turn waits on a slow (blocking) LLM/DB call, other requests are still served.

    Regression: chat() was `async def` with blocking calls inside, which froze every request.
    """

    def slow_recommend(*_args: object, **_kwargs: object) -> RecommendationResult:
        time.sleep(1.0)  # stands in for a blocking DB query or LLM call
        return _DUMMY_REC

    app.dependency_overrides[get_llm_provider] = StubProvider
    try:
        with patch("app.routers.chat.recommend", side_effect=slow_recommend):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                # Time from launching the chat: a blocked loop would also delay the sleep below.
                started = time.monotonic()
                chat_task = asyncio.create_task(c.post("/api/chat", json={"message": "anything"}))
                await asyncio.sleep(0.1)  # let the chat request start
                health = await c.get("/health")
                health_seconds = time.monotonic() - started
                chat_resp = await chat_task
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert health.status_code == 200
    assert chat_resp.status_code == 200
    assert health_seconds < 0.5, f"/health waited {health_seconds:.2f}s behind a slow chat turn — event loop blocked"


async def test_chat_exposes_score_breakdown() -> None:
    """Every breakdown component, including dense similarity, reaches the API response (no DB)."""
    rec = RecommendationResult(
        recommendations=[
            Recommendation(
                service_id=9012,
                title="Solar PV Production Forecasting",
                owner="Example Lab",
                node_code="RES",
                score=0.81234,
                score_breakdown=ScoreBreakdown(text=0.12345, node=0.4, capability=0.15, dense=0.13889),
                why="Forecasts PV output.",
                evidence=[
                    Evidence(
                        "D5.9 - Solar",
                        "4 TEF RES > 4.1 PV",
                        "§4.1",
                        "https://example.eu/D5.9",
                        [
                            EvidenceFigure(
                                "Figure 3", "Figure 3 - PV forecast", [41, 42], "CC BY 4.0", "https://cc.example"
                            )
                        ],
                    )
                ],
            )
        ],
        summary="Found 1 matching service.",
        used_llm=True,
    )
    stub = StubProvider(fixed_response=_EXTRACTION_NULL)
    app.dependency_overrides[get_llm_provider] = lambda: stub
    try:
        with patch("app.routers.chat.recommend", return_value=rec):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.post("/api/chat", json={"message": "solar forecast"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    item = resp.json()["recommendations"][0]
    assert item["score_breakdown"] == {"text": 0.1235, "node": 0.4, "capability": 0.15, "dense": 0.1389}
    assert item["score"] == 0.8123
    assert item["evidence"] == [
        {
            "document": "D5.9 - Solar",
            "section": "4 TEF RES > 4.1 PV",
            "anchor": "§4.1",
            "link": "https://example.eu/D5.9",
            "figures": [
                {
                    "label": "Figure 3",
                    "caption": "Figure 3 - PV forecast",
                    "images": ["/api/figures/41", "/api/figures/42"],
                    "licence": "CC BY 4.0",
                    "licence_url": "https://cc.example",
                }
            ],
        }
    ]


async def test_chat_passes_clarifying_question() -> None:
    """A clarifying question reaches the API as the reply, with no recommendations (no DB)."""
    question = "What would you like to forecast?"
    rec = RecommendationResult(recommendations=[], summary=question, used_llm=True, clarifying_question=question)
    stub = StubProvider(fixed_response=_EXTRACTION_NULL)
    app.dependency_overrides[get_llm_provider] = lambda: stub
    try:
        with patch("app.routers.chat.recommend", return_value=rec):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.post("/api/chat", json={"message": "forecasting"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    data = resp.json()
    assert data["clarifying_question"] == data["reply"] == question
    assert data["recommendations"] == []


async def test_chat_focus_is_at_most_five_services() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post("/api/chat", json={"message": "more", "focus": [1, 2, 3, 4, 5, 6]})
    assert resp.status_code == 422


@pytest.mark.parametrize("message", ["", "   \n", "x" * 2001])
async def test_chat_rejects_an_empty_or_too_long_message(message: str) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post("/api/chat", json={"message": message})
    assert resp.status_code == 422


async def test_focused_turn_falls_back_to_the_selected_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the agent fails on a focused turn, the reply is the selection, not an unscoped pipeline search."""
    from app.agent import AgentError
    from app.config import settings

    monkeypatch.setattr(settings, "reasoning_mode", "agent")
    monkeypatch.setattr(settings, "anonymous_llm", True)
    records = {94: {"id": 94, "title": "Grid Stability", "owner": "ELES", "node_code": "TSO"}}
    app.dependency_overrides[get_llm_provider] = lambda: StubProvider(fixed_response=_EXTRACTION_NULL)
    try:
        with (
            patch("app.routers.chat.run_agent", side_effect=AgentError("step cap")),
            patch("app.routers.chat.catalogue.get_services", lambda ids: {i: records[i] for i in ids if i in records}),
            patch("app.routers.chat.recommend") as pipeline,
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                resp = await c.post("/api/chat", json={"message": "compare them", "focus": [94, 999]})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)
    data = resp.json()
    assert [(r["service_id"], r["title"]) for r in data["recommendations"]] == [(94, "Grid Stability")]
    assert "clear the selection" in data["reply"]
    pipeline.assert_not_called()


async def test_anonymous_llm_demo_switch(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """ANONYMOUS_LLM=true gives anonymous users LLM extraction and explanations (demo mode)."""
    from app.config import settings

    monkeypatch.setattr(settings, "anonymous_llm", True)
    stub = CyclingStub([_EXTRACTION_DSO, '{"summary": "llm summary", "explanations": {}}'])
    app.dependency_overrides[get_llm_provider] = lambda: stub
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/chat", json={"message": "I work for a DSO"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    data = resp.json()
    assert data["used_llm"] is True
    assert data["reply"] == "llm summary"
    assert data["context"]["node_code"] == "DSO"
    assert all(rec["why"] for rec in data["recommendations"])
    assert "set-cookie" not in resp.headers
