"""Tests for the auth layer.

Test matrix:
  1.  StubAuthenticator returns user when X-Debug-Sub is present
  2.  StubAuthenticator returns None when header is absent
  3.  Guest requests to GET /api/profile → 401
  4.  Guest requests to PUT /api/profile → 401
  5.  Authenticated user can upsert and retrieve their profile (DB)
  6.  Authenticated user can delete their profile (DB)
  7.  Profile seeding: chat seeds context from stored profile on first turn (DB)
  9.  Startup guard R2 blocks auth_mode=stub in production
  10. Cross-subject isolation: user B cannot read user A's profile (DB)
  11. Expired/invalid token → unauthenticated (guest for chat, 401 for profile)

DB tests require DATABASE_URL and are skipped when it is not set.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from alembic import command
from app.auth.base import AuthenticatedUser
from app.auth.stub_auth import StubAuthenticator
from app.main import app
from app.routers.chat import get_llm_provider
from app.startup import validate_production_config

DATABASE_URL = os.getenv("DATABASE_URL")
SEED_FILE = Path(__file__).parent / "fixtures" / "services.json"


# ---------------------------------------------------------------------------
# DB fixture
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db_engine() -> Iterator[sa.Engine]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping auth integration tests")

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(alembic_cfg, "head")

    from app.ingest import run as ingest_run

    ingest_run(SEED_FILE)

    engine = sa.create_engine(DATABASE_URL)
    yield engine

    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM user_profile"))
        conn.execute(sa.text("DELETE FROM service_capability"))
        conn.execute(sa.text("DELETE FROM service"))
    engine.dispose()

    command.downgrade(alembic_cfg, "base")


# ---------------------------------------------------------------------------
# Test 1: StubAuthenticator returns user when header present
# ---------------------------------------------------------------------------


def test_stub_authenticator_with_header() -> None:
    """StubAuthenticator must return AuthenticatedUser when X-Debug-Sub is set."""
    from unittest.mock import MagicMock

    request = MagicMock()
    request.headers.get.return_value = "user-sub-001"

    auth = StubAuthenticator()
    result = auth.authenticate(request)

    assert result is not None
    assert isinstance(result, AuthenticatedUser)
    assert result.sub == "user-sub-001"


# ---------------------------------------------------------------------------
# Test 2: StubAuthenticator returns None when header absent
# ---------------------------------------------------------------------------


def test_stub_authenticator_without_header() -> None:
    """StubAuthenticator must return None when X-Debug-Sub is absent."""
    from unittest.mock import MagicMock

    request = MagicMock()
    request.headers.get.return_value = None

    auth = StubAuthenticator()
    result = auth.authenticate(request)

    assert result is None


# ---------------------------------------------------------------------------
# Test 3: Guest GET /api/profile → 401
# ---------------------------------------------------------------------------


async def test_guest_get_profile_returns_401() -> None:
    """GET /api/profile without auth header must return 401."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/api/profile")
    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}"


# ---------------------------------------------------------------------------
# Test 4: Guest PUT /api/profile → 401
# ---------------------------------------------------------------------------


async def test_guest_put_profile_returns_401() -> None:
    """PUT /api/profile without auth header must return 401."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.put(
            "/api/profile",
            json={
                "user_type": "SME",
                "consent_version": "v1",
                "node_hint": None,
                "capability_hints": [],
                "domain_tags": [],
                "skills": [],
                "strategic_goals": None,
            },
        )
    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}"


# ---------------------------------------------------------------------------
# Test 5: Authenticated user can upsert and retrieve their profile (DB)
# ---------------------------------------------------------------------------


async def test_profile_upsert_and_get(db_engine: sa.Engine) -> None:
    """Authenticated user can create and retrieve their profile via API."""
    sub = "test-sub-profile-upsert"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        put_resp = await c.put(
            "/api/profile",
            headers={"X-Debug-Sub": sub},
            json={
                "user_type": "SME",
                "node_hint": "DSO",
                "capability_hints": ["MONITORING_ANOMALY"],
                "domain_tags": ["grid", "anomaly"],
                "skills": ["python"],
                "strategic_goals": "Reduce outages",
                "consent_version": "v1",
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        data = put_resp.json()
        assert data["sub"] == sub
        assert data["user_type"] == "SME"
        assert data["node_hint"] == "DSO"
        assert "MONITORING_ANOMALY" in data["capability_hints"]
        assert data["consent_version"] == "v1"

        get_resp = await c.get("/api/profile", headers={"X-Debug-Sub": sub})
        assert get_resp.status_code == 200, get_resp.text
        got = get_resp.json()
        assert got["sub"] == sub
        assert got["node_hint"] == "DSO"

    # Cleanup
    with db_engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM user_profile WHERE sub = :sub"), {"sub": sub})


# ---------------------------------------------------------------------------
# Test 6: Authenticated user can delete their profile (DB)
# ---------------------------------------------------------------------------


async def test_profile_delete(db_engine: sa.Engine) -> None:
    """DELETE /api/profile removes the row; subsequent GET returns 404."""
    sub = "test-sub-profile-delete"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        await c.put(
            "/api/profile",
            headers={"X-Debug-Sub": sub},
            json={
                "user_type": "SME",
                "consent_version": "v1",
                "node_hint": None,
                "capability_hints": [],
                "domain_tags": [],
                "skills": [],
                "strategic_goals": None,
            },
        )

        del_resp = await c.delete("/api/profile", headers={"X-Debug-Sub": sub})
        assert del_resp.status_code == 204, del_resp.text

        get_resp = await c.get("/api/profile", headers={"X-Debug-Sub": sub})
        assert get_resp.status_code == 404, f"Profile should be gone after DELETE, got {get_resp.status_code}"


# ---------------------------------------------------------------------------
# Test 7: Profile seeding in chat (DB)
# ---------------------------------------------------------------------------


async def test_chat_seeds_context_from_profile(db_engine: sa.Engine) -> None:
    """Chat seeds the signed-in user's context from their stored profile on every turn.

    Profile has node_hint=TSO and capability_hints=[DATA_INTEGRATION].
    First chat turn uses a stub extraction that returns null codes — so the
    seeded profile values must appear in the response context.
    """
    from app.llm.stub_provider import StubProvider

    sub = "test-sub-chat-seed"
    transport = ASGITransport(app=app)
    null_extraction = '{"node_code": null, "capability_codes": []}'
    stub = StubProvider(fixed_response=null_extraction)
    app.dependency_overrides[get_llm_provider] = lambda: stub

    try:
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # Store a profile with TSO + DATA_INTEGRATION
            await c.put(
                "/api/profile",
                headers={"X-Debug-Sub": sub},
                json={
                    "user_type": "TSO",
                    "node_hint": "TSO",
                    "capability_hints": ["DATA_INTEGRATION"],
                    "domain_tags": [],
                    "skills": [],
                    "strategic_goals": None,
                    "consent_version": "v1",
                },
            )

            chat_resp = await c.post(
                "/api/chat",
                headers={"X-Debug-Sub": sub},
                json={"message": "what services are available"},
            )
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)
        with db_engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM user_profile WHERE sub = :sub"), {"sub": sub})

    assert chat_resp.status_code == 200, chat_resp.text
    ctx = chat_resp.json()["context"]
    assert ctx["node_code"] == "TSO", f"Expected node_code=TSO from profile seed, got {ctx['node_code']!r}"
    assert "DATA_INTEGRATION" in ctx["capability_codes"], "Expected DATA_INTEGRATION from profile seed"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Test 9: Startup guard R2 (stub auth in production)
# ---------------------------------------------------------------------------


def test_startup_guard_r2_blocks_stub_in_production() -> None:
    """validate_production_config() raises RuntimeError in production with stub auth."""
    with (
        patch("app.startup.settings") as mock_settings,
    ):
        mock_settings.env = "production"
        mock_settings.auth_mode = "stub"

        with pytest.raises(RuntimeError, match="R2"):
            validate_production_config()


# ---------------------------------------------------------------------------
# Test 10: Cross-subject isolation — user B cannot read user A's profile (DB)
# ---------------------------------------------------------------------------


async def test_profile_keyed_by_subject(db_engine: sa.Engine) -> None:
    """Profile access is scoped to the caller's own subject.

    User A creates a profile. User B (different subject) gets their own 404
    — not A's data. User B cannot overwrite A's profile: B's PUT creates
    a separate row keyed by B's sub, and A's row is unchanged afterwards.
    """
    sub_a = "test-sub-isolation-a"
    sub_b = "test-sub-isolation-b"
    transport = ASGITransport(app=app)

    try:
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # User A creates a profile
            put_a = await c.put(
                "/api/profile",
                headers={"X-Debug-Sub": sub_a},
                json={
                    "user_type": "DSO",
                    "node_hint": "DSO",
                    "capability_hints": ["MONITORING_ANOMALY"],
                    "domain_tags": [],
                    "skills": [],
                    "strategic_goals": None,
                    "consent_version": "v1",
                },
            )
            assert put_a.status_code == 200, put_a.text

            # User B has no profile yet → 404
            get_b = await c.get("/api/profile", headers={"X-Debug-Sub": sub_b})
            assert get_b.status_code == 404, f"User B should get 404 (no profile), got {get_b.status_code}"

            # User B creates their own profile
            put_b = await c.put(
                "/api/profile",
                headers={"X-Debug-Sub": sub_b},
                json={
                    "user_type": "SME",
                    "node_hint": "EV",
                    "capability_hints": [],
                    "domain_tags": [],
                    "skills": [],
                    "strategic_goals": None,
                    "consent_version": "v1",
                },
            )
            assert put_b.status_code == 200, put_b.text
            assert put_b.json()["sub"] == sub_b

            # User A's profile is unchanged (B's PUT did not overwrite it)
            get_a = await c.get("/api/profile", headers={"X-Debug-Sub": sub_a})
            assert get_a.status_code == 200, get_a.text
            a_data = get_a.json()
            assert a_data["sub"] == sub_a
            assert a_data["node_hint"] == "DSO", f"User A's node_hint was altered; got {a_data['node_hint']!r}"
    finally:
        with db_engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM user_profile WHERE sub IN (:a, :b)"),
                {"a": sub_a, "b": sub_b},
            )


# ---------------------------------------------------------------------------
# Test 11: Expired / invalid token → unauthenticated (no DB needed)
# ---------------------------------------------------------------------------


async def test_expired_token_is_guest_or_401() -> None:
    """A bearer token that stub auth does not recognise → unauthenticated.

    StubAuthenticator only recognises X-Debug-Sub. Sending Authorization:Bearer
    (as a Keycloak client would) without X-Debug-Sub is treated as no auth:
    - POST /api/chat → 200 (guests allowed)
    - GET /api/profile → 401 (requires auth)

    This exercises the fail-closed auth boundary: an unrecognised or expired
    credential is always treated as unauthenticated, never as authenticated.
    """
    from unittest.mock import patch as _patch

    from app.reasoning import Recommendation, RecommendationResult
    from app.retrieval import ScoreBreakdown

    dummy_rec = RecommendationResult(
        recommendations=[
            Recommendation(
                service_id=1,
                title="Test Service",
                owner=None,
                node_code=None,
                score=0.5,
                score_breakdown=ScoreBreakdown(text=0.5, node=0.0, capability=0.0),
                why="Test.",
            )
        ],
        summary="Found 1 service.",
        used_llm=False,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        # Bearer token in Authorization header — stub auth ignores it
        with _patch("app.routers.chat.recommend", return_value=dummy_rec):
            chat_resp = await c.post(
                "/api/chat",
                headers={"Authorization": "Bearer eyJ.fake.expired-token"},
                json={"message": "energy services"},
            )
        profile_resp = await c.get(
            "/api/profile",
            headers={"Authorization": "Bearer eyJ.fake.expired-token"},
        )

    # Guest chat still works
    assert chat_resp.status_code == 200, (
        f"Chat should succeed for unauthenticated request; got {chat_resp.status_code}"
    )
    # Profile requires auth → 401
    assert profile_resp.status_code == 401, (
        f"Profile should return 401 for unauthenticated request; got {profile_resp.status_code}"
    )


# ---------------------------------------------------------------------------
# Keycloak: realm roles are read from a validated token (no network)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("claims", "roles"),
    [
        (
            {"realm_access": {"roles": ["enertef-moderator", "offline_access"]}},
            {"enertef-moderator", "offline_access"},
        ),
        ({}, set()),  # no realm_access claim
        ({"realm_access": {"roles": "enertef-moderator"}}, set()),  # malformed: not a list
        ({"realm_access": ["enertef-moderator"]}, set()),  # malformed: not an object
    ],
)
def test_keycloak_reads_realm_roles(claims: dict, roles: set[str]) -> None:
    import time
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.auth.keycloak_auth import KeycloakAuthenticator

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with patch("app.auth.keycloak_auth.settings") as mock_settings:
        mock_settings.keycloak_issuer = "https://kc.test/realms/enertef"
        mock_settings.keycloak_audience = "enertef-recommender"
        mock_settings.keycloak_jwks_url = "https://kc.test/certs"
        token = jwt.encode(
            {
                "sub": "user-1",
                "iss": mock_settings.keycloak_issuer,
                "aud": mock_settings.keycloak_audience,
                "exp": int(time.time()) + 60,
                **claims,
            },
            key,
            algorithm="RS256",
        )
        auth = KeycloakAuthenticator()
        auth._jwks_client = MagicMock()  # no JWKS endpoint in tests
        auth._jwks_client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=key.public_key())
        request = MagicMock()
        request.headers.get.return_value = f"Bearer {token}"

        user = auth.authenticate(request)

    assert user is not None
    assert user.sub == "user-1"
    assert user.roles == roles


def test_keycloak_unreachable_jwks_fails_closed() -> None:
    """A JWKS fetch error makes the caller unauthenticated instead of a 500."""
    from unittest.mock import MagicMock

    import jwt

    from app.auth.keycloak_auth import KeycloakAuthenticator

    with patch("app.auth.keycloak_auth.settings") as mock_settings:
        mock_settings.keycloak_jwks_url = "https://kc.test/certs"
        auth = KeycloakAuthenticator()
        auth._jwks_client = MagicMock()  # no JWKS endpoint in tests
        auth._jwks_client.get_signing_key_from_jwt.side_effect = jwt.PyJWKClientError("JWKS fetch failed")
        request = MagicMock()
        request.headers.get.return_value = "Bearer eyJ.any.token"

        assert auth.authenticate(request) is None


def test_startup_guard_r3_needs_keycloak_urls() -> None:
    """Guard R3: Keycloak mode in production without issuer/JWKS URL fails at startup, not per request."""
    with patch("app.startup.settings") as mock_settings:
        mock_settings.env = "production"
        mock_settings.auth_mode = "keycloak"
        mock_settings.keycloak_issuer = "https://kc.test/realms/enertef"
        mock_settings.keycloak_jwks_url = ""

        with pytest.raises(RuntimeError, match="R3"):
            validate_production_config()


def test_authenticator_is_reused() -> None:
    """One authenticator per process, so the Keycloak JWKS cache survives between requests (SEC-03)."""
    from app.auth.factory import get_authenticator

    assert get_authenticator() is get_authenticator()
