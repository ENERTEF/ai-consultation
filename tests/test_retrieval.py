"""Integration tests for the retrieval spine.

Requires DATABASE_URL. Skipped otherwise. CI runs against postgres:16.

The fixture loads the test catalogue (tests/fixtures/services.json) so tests assert against
real catalogue content. All tests verify ranking behaviour, not merely
that results are non-empty.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.ingest import run as ingest_run
from app.retrieval import (
    CAPABILITY_BOOST,
    DENSE_WEIGHT,
    NODE_BOOST,
    RetrievalFilters,
    retrieve,
)

DATABASE_URL = os.getenv("DATABASE_URL")
SEED_FILE = Path(__file__).parent / "fixtures" / "services.json"


@pytest.fixture(scope="module")
def db_engine() -> Iterator[sa.Engine]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping retrieval integration tests")

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(alembic_cfg, "head")

    ingest_run(SEED_FILE)

    engine = sa.create_engine(DATABASE_URL)
    yield engine

    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM service_capability"))
        conn.execute(sa.text("DELETE FROM service"))
    engine.dispose()

    command.downgrade(alembic_cfg, "base")


# ---------------------------------------------------------------------------
# test_text_match_ranks_relevant_first
# ---------------------------------------------------------------------------


def test_text_match_ranks_relevant_first(db_engine: sa.Engine) -> None:
    """'fuel cell degradation' must place the H2 fuel-cell service (9001) in the top 5."""
    results = retrieve(
        "fuel cell degradation",
        RetrievalFilters(),
        limit=10,
    )
    top_ids = [r.service_id for r in results[:5]]
    # Service 9001: "Data-Driven Fuel Cell Performance and Degradation Modelling"
    assert 9001 in top_ids, f"Service 9001 (fuel cell title) not in top-5; got {top_ids}"
    # Matching services score positive and rank above non-matching ones (text 0.0).
    top5_text_scores = [r.score_breakdown.text for r in results[:5]]
    assert top5_text_scores[0] > 0, f"Top result has no text match; got {top5_text_scores}"
    assert top5_text_scores == sorted(top5_text_scores, reverse=True), f"Text matches not first: {top5_text_scores}"


# ---------------------------------------------------------------------------
# test_node_boost_raises_matching_node
# ---------------------------------------------------------------------------


def test_node_boost_raises_matching_node(db_engine: sa.Engine) -> None:
    """DSO filter boosts DSO services — non-DSO services still appear (soft model)."""
    # Without filter
    base = retrieve("grid anomaly", RetrievalFilters(), limit=64)
    base_positions = {r.service_id: i for i, r in enumerate(base)}

    # With DSO node filter
    filtered = retrieve("grid anomaly", RetrievalFilters(node_code="DSO"), limit=64)
    filtered_positions = {r.service_id: i for i, r in enumerate(filtered)}

    # All DSO services must have node_score == NODE_BOOST in filtered results
    dso_results = [r for r in filtered if r.node_code == "DSO"]
    assert dso_results, "No DSO results in filtered set"
    for r in dso_results:
        assert r.score_breakdown.node == pytest.approx(NODE_BOOST), (
            f"Service {r.service_id} (DSO) node_score {r.score_breakdown.node} != NODE_BOOST {NODE_BOOST}"
        )

    # Non-DSO services must still be present (soft filtering)
    non_dso_ids = {r.service_id for r in filtered if r.node_code != "DSO"}
    assert non_dso_ids, "Non-DSO services completely absent — filter is excluding, not boosting"

    # At least one DSO service must have moved up relative to no-filter baseline
    improved = [
        sid
        for sid in (r.service_id for r in dso_results)
        if filtered_positions.get(sid, 999) < base_positions.get(sid, 999)
    ]
    assert improved, "No DSO service improved its rank when DSO node filter was applied"


# ---------------------------------------------------------------------------
# test_capability_boost_is_additive
# ---------------------------------------------------------------------------


def test_capability_boost_is_additive(db_engine: sa.Engine) -> None:
    """Service matching both capabilities scores higher than one matching only one."""
    # Empty query: text_score = 0 for all, so capability is the only differentiator
    results = retrieve(
        None,
        RetrievalFilters(capability_codes=["MONITORING_ANOMALY", "PREDICTIVE_PRESCRIPTIVE"]),
        limit=64,
    )

    two_boost = pytest.approx(2 * CAPABILITY_BOOST)
    one_boost = pytest.approx(CAPABILITY_BOOST)
    two_cap = [r for r in results if r.score_breakdown.capability == two_boost]
    one_cap = [r for r in results if r.score_breakdown.capability == one_boost]
    zero_cap = [r for r in results if r.score_breakdown.capability == pytest.approx(0.0)]

    assert two_cap, "Expected services matching both capabilities"
    assert one_cap, "Expected services matching exactly one capability"

    # Every two-cap service must rank above every zero-cap service
    positions = {r.service_id: i for i, r in enumerate(results)}
    two_cap_worst = max(positions[r.service_id] for r in two_cap)
    zero_cap_best = min(positions[r.service_id] for r in zero_cap) if zero_cap else len(results)

    assert two_cap_worst < zero_cap_best, (
        f"A two-cap service sits at position {two_cap_worst} but a "
        f"zero-cap service sits at {zero_cap_best} — additive boost not working"
    )

    # Every two-cap service scores higher than every one-cap service (all else zero)
    min_two_score = min(r.score for r in two_cap)
    max_one_score = max(r.score for r in one_cap)
    assert min_two_score > max_one_score, f"Two-cap min score {min_two_score} not > one-cap max score {max_one_score}"


# ---------------------------------------------------------------------------
# test_text_outranks_pure_facet
# ---------------------------------------------------------------------------


def test_text_outranks_pure_facet(db_engine: sa.Engine) -> None:
    """Strong text match with no facet beats a node-only match with no text relevance.

    Query:  'fuel cell degradation performance data-driven'  — all tokens appear
            in service 9001's title; service 9001 is H2 (not DSO).
    Filter: node_code='DSO'
    Expected: service 9001 (H2, strong text, no node boost) ranks above DSO-only
              services that have zero text relevance.
    """
    results = retrieve(
        "fuel cell degradation performance data-driven",
        RetrievalFilters(node_code="DSO"),
        limit=64,
    )

    positions = {r.service_id: i for i, r in enumerate(results)}

    assert 9001 in positions, "Service 9001 missing from results"
    pos_fuel_cell = positions[9001]

    # Collect DSO services with zero text score (no text relevance to fuel cells)
    dso_zero_text = [r for r in results if r.node_code == "DSO" and r.score_breakdown.text == pytest.approx(0.0)]
    assert dso_zero_text, "Need at least one DSO service with no text relevance for this test"

    worst_dso_zero_pos = max(results.index(r) for r in dso_zero_text)
    best_dso_zero_pos = min(results.index(r) for r in dso_zero_text)

    # Service 9001 must rank above ALL DSO services with zero text score
    assert pos_fuel_cell < best_dso_zero_pos, (
        f"Service 9001 is at position {pos_fuel_cell} but a DSO zero-text service is "
        f"at position {best_dso_zero_pos} — text is not outranking pure facet match"
    )
    _ = worst_dso_zero_pos  # referenced to keep linter happy


# ---------------------------------------------------------------------------
# test_empty_query_is_deterministic
# ---------------------------------------------------------------------------


def test_empty_query_is_deterministic(db_engine: sa.Engine) -> None:
    """Empty query + empty filters returns identical ordering on repeated calls."""
    r1 = retrieve(None, RetrievalFilters(), limit=64)
    r2 = retrieve("", RetrievalFilters(), limit=64)

    assert len(r1) == len(r2), "Result counts differ between calls"
    ids1 = [r.service_id for r in r1]
    ids2 = [r.service_id for r in r2]
    assert ids1 == ids2, f"Ordering differs: {ids1[:5]} vs {ids2[:5]}"

    # All text scores must be exactly 0 (no query → no text signal)
    assert all(r.score_breakdown.text == 0.0 for r in r1), "text_score should be 0 for empty query"

    # Ordering must equal ascending service_id (tiebreaker) since no facets set
    assert ids1 == sorted(ids1), "Empty-query result is not sorted ascending by service_id"


# ---------------------------------------------------------------------------
# test_unpublished_excluded
# ---------------------------------------------------------------------------


def test_unpublished_excluded(db_engine: sa.Engine) -> None:
    """A service with is_published=FALSE must never appear in any result set."""
    unpublished_id = 99999

    with db_engine.begin() as conn:
        conn.execute(
            sa.text("INSERT INTO service (id, title, description, is_published) VALUES (:id, :title, :desc, FALSE)"),
            {
                "id": unpublished_id,
                "title": "hydrogen fuel cell secret unpublished service",
                "desc": "hydrogen fuel cell anomaly monitoring predictive secret",
            },
        )

    try:
        # Broad query that should match the title if retrieval reads it
        r1 = retrieve("hydrogen fuel cell secret", RetrievalFilters(), limit=64)
        # Empty query returns all published
        r2 = retrieve(None, RetrievalFilters(), limit=64)
        # Facet match — if the row had capabilities it would boost
        r3 = retrieve(
            None,
            RetrievalFilters(capability_codes=["MONITORING_ANOMALY"]),
            limit=64,
        )

        all_ids = {r.service_id for r in r1} | {r.service_id for r in r2} | {r.service_id for r in r3}
        assert unpublished_id not in all_ids, f"Unpublished service {unpublished_id} appeared in retrieval results"
    finally:
        with db_engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM service WHERE id = :id"),
                {"id": unpublished_id},
            )


# ---------------------------------------------------------------------------
# test_limit_caps_results
# ---------------------------------------------------------------------------


def test_limit_caps_results(db_engine: sa.Engine) -> None:
    """limit=3 returns exactly 3 results for a broad query."""
    results = retrieve("energy", RetrievalFilters(), limit=3)
    assert len(results) == 3, f"Expected 3 results with limit=3, got {len(results)}"


# ---------------------------------------------------------------------------
# test_score_breakdown_present
# ---------------------------------------------------------------------------


def test_score_breakdown_present(db_engine: sa.Engine) -> None:
    """Every result exposes text/node/capability components that sum to score."""
    results = retrieve(
        "anomaly detection",
        RetrievalFilters(
            node_code="DSO",
            capability_codes=["MONITORING_ANOMALY"],
        ),
        limit=20,
    )

    assert results, "Expected non-empty results"
    for r in results:
        bd = r.score_breakdown
        computed = bd.text + bd.node + bd.capability
        assert computed == pytest.approx(r.score, abs=1e-5), (
            f"Service {r.service_id}: breakdown {bd.text}+{bd.node}+{bd.capability}={computed} != score {r.score}"
        )
        # Components are non-negative
        assert bd.text >= 0
        assert bd.node >= 0
        assert bd.capability >= 0


def test_evaluation_runs_over_seed(db_engine: sa.Engine) -> None:
    """The eval harness runs end to end (against the test catalogue here, so only the mechanics are checked)."""
    from app.evaluate import evaluate, load_set, summarise

    cases = load_set()
    summary = summarise(evaluate(cases))
    assert summary["queries"] == len(cases)
    assert 0.0 <= summary["hit@5"] <= 1.0


# ---------------------------------------------------------------------------
# Hybrid (dense) retrieval — fake embeddings, no embedding server
# ---------------------------------------------------------------------------

WAVE_SERVICE = 9007  # stands apart in the fake embedding space
_SET_VECTOR = sa.text("UPDATE service SET embedding = CAST(:v AS vector) WHERE id = :id")


def _vec(*xs: float) -> list[float]:
    """A 768-d vector (the column's size) whose first components are xs."""
    return [float(x) for x in xs] + [0.0] * (768 - len(xs))


@pytest.fixture
def dense_on(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every service embedded as [0, 1] except WAVE_SERVICE at [1, 0]."""
    from app.config import settings

    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1")
    monkeypatch.setattr(settings, "dense_min_similarity", 0.65)
    with db_engine.begin() as conn:
        conn.execute(sa.text("UPDATE service SET embedding = CAST(:v AS vector)"), {"v": _vec(0, 1)})
        conn.execute(_SET_VECTOR, {"v": _vec(1, 0), "id": WAVE_SERVICE})
    yield
    with db_engine.begin() as conn:
        conn.execute(sa.text("UPDATE service SET embedding = NULL"))


def _query_vector(monkeypatch: pytest.MonkeyPatch, vector: list[float]) -> None:
    from app import embeddings

    monkeypatch.setattr(embeddings, "embed_query", lambda q: _vec(*vector))


@pytest.mark.usefixtures("dense_on")
def test_dense_gate_returns_nothing_for_offtopic(monkeypatch: pytest.MonkeyPatch) -> None:
    _query_vector(monkeypatch, [-1.0, 0.0])  # similarity <= 0 to everything
    assert retrieve("how do I bake sourdough bread", RetrievalFilters(), limit=5) == []


@pytest.mark.usefixtures("dense_on")
def test_dense_similarity_ranks_and_scores(monkeypatch: pytest.MonkeyPatch) -> None:
    _query_vector(monkeypatch, [1.0, 0.0])
    results = retrieve("waves", RetrievalFilters(), limit=5)

    assert [r.service_id for r in results] == [WAVE_SERVICE]  # all others have similarity 0, below the gate
    bd = results[0].score_breakdown
    assert bd.dense == pytest.approx(DENSE_WEIGHT)  # similarity 1.0 rescaled over the gate
    assert bd.text + bd.node + bd.capability + bd.dense == pytest.approx(results[0].score, abs=1e-5)


@pytest.mark.usefixtures("dense_on")
def test_relative_cutoff_drops_weak_tail(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Items above the gate but far below the best match are dropped."""
    with db_engine.begin() as conn:
        conn.execute(_SET_VECTOR, {"v": _vec(0.95, 0.312), "id": 9012})  # sim 0.95
        conn.execute(_SET_VECTOR, {"v": _vec(0.7, 0.714), "id": 9004})  # sim 0.70
    _query_vector(monkeypatch, [1.0, 0.0])

    results = retrieve("zzqq no keyword match", RetrievalFilters(), limit=5)

    # Rescaled similarity: 9007 -> 1.0, 9012 -> ~0.86, 9004 -> ~0.14 (passes the 0.65 gate, far below the top).
    assert [r.service_id for r in results] == [WAVE_SERVICE, 9012]


@pytest.mark.usefixtures("dense_on")
def test_unembedded_item_needs_text_match(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    with db_engine.begin() as conn:
        conn.execute(sa.text("UPDATE service SET embedding = NULL WHERE id = 9001"))
    _query_vector(monkeypatch, [-1.0, 0.0])

    results = retrieve("fuel cell degradation", RetrievalFilters(), limit=5)

    assert [r.service_id for r in results] == [9001]
    assert results[0].score_breakdown.dense is None


@pytest.mark.usefixtures("dense_on")
def test_dense_never_reads_unpublished(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    with db_engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO service (id, title, description, is_published, embedding) "
                "VALUES (999001, 'Hidden', 'unpublished', FALSE, CAST(:v AS vector))"
            ),
            {"v": _vec(1, 0)},
        )
    try:
        _query_vector(monkeypatch, [1.0, 0.0])
        ids = [r.service_id for r in retrieve("hidden", RetrievalFilters(), limit=50)]
        assert 999001 not in ids
    finally:
        with db_engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM service WHERE id = 999001"))


@pytest.mark.usefixtures("dense_on")
def test_embedding_failure_falls_back_to_full_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import embeddings
    from app.config import settings

    monkeypatch.setattr(settings, "embedding_base_url", "")
    expected = retrieve("fuel cell degradation", RetrievalFilters(), limit=5)

    def broken(query: str) -> list[float]:
        raise ConnectionError("embed service down")

    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1")
    monkeypatch.setattr(embeddings, "embed_query", broken)
    results = retrieve("fuel cell degradation", RetrievalFilters(), limit=5)

    assert [r.service_id for r in results] == [r.service_id for r in expected]
    assert all(r.score_breakdown.dense is None for r in results)
