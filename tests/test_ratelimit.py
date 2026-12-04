"""Rate limits on chat, submissions and profile writes (SEC-04, SEC-06). No DB needed."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app import ratelimit
from app.llm.stub_provider import StubProvider
from app.main import app
from app.ratelimit import RateLimiter
from app.reasoning import RecommendationResult
from app.routers.chat import get_llm_provider

_NO_RESULTS = RecommendationResult(recommendations=[], summary="none", used_llm=False)


def test_limiter_allows_up_to_limit_then_refuses() -> None:
    limiter = RateLimiter("test", limit=2, window_seconds=60)
    limiter.check("a")
    limiter.check("a")
    with pytest.raises(Exception) as exc:  # noqa: PT011 — HTTPException, checked below
        limiter.check("a")
    assert exc.value.status_code == 429
    assert int(exc.value.headers["Retry-After"]) >= 1
    limiter.check("b")  # other callers are unaffected


def test_limiter_window_slides(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: now[0])
    limiter = RateLimiter("test", limit=1, window_seconds=60)
    limiter.check("a")
    now[0] += 60
    limiter.check("a")  # the first hit has left the window


def test_zero_limit_disables() -> None:
    limiter = RateLimiter("test", limit=0, window_seconds=60)
    for _ in range(100):
        limiter.check("a")


async def test_chat_is_rate_limited_per_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit.CHAT, "limit", 2)
    app.dependency_overrides[get_llm_provider] = lambda: StubProvider(fixed_response="{}")
    try:
        with patch("app.routers.chat.recommend", return_value=_NO_RESULTS):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
                codes = [(await c.post("/api/chat", json={"message": "hi"})).status_code for _ in range(3)]
                other = await c.post("/api/chat", json={"message": "hi"}, headers={"X-Debug-Sub": "alice"})
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)

    assert codes == [200, 200, 429]
    assert other.status_code == 200  # an authenticated caller is counted by subject, not IP


async def test_submissions_are_rate_limited_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit.SUBMISSIONS, "limit", 1)
    ratelimit.SUBMISSIONS.check("sub:bob")  # bob has used his allowance
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/api/submissions", headers={"X-Debug-Sub": "bob"}, json={"title": "t", "body": "b"})
    assert resp.status_code == 429


async def test_profile_writes_are_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit.PROFILE_WRITES, "limit", 1)
    ratelimit.PROFILE_WRITES.check("sub:carol")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        put = await c.put("/api/profile", headers={"X-Debug-Sub": "carol"}, json={})
        delete = await c.delete("/api/profile", headers={"X-Debug-Sub": "carol"})
    assert put.status_code == delete.status_code == 429
