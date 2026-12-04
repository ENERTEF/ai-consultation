"""Retrieval spine: hybrid (full-text + dense) search with facet boosts.

Public entry point: retrieve(query, filters, limit) -> list[RetrievalResult]

This is the stable seam all higher layers depend on. Future vector/RAG
implementations must satisfy the same signature so the reasoning layer
never needs to change.

Scoring model (transparent sum of components):
    score = text_score + node_score + capability_score [+ dense_score]

    text_score      ts_rank(search_tsv, plainto_tsquery(query)) in [0, 1],
                    times TEXT_WEIGHT when dense search is on.
                    0 when query is absent or no query word matches.
    node_score      NODE_BOOST when service.node_code == filters.node_code.
    capability_score CAPABILITY_BOOST * (# filters.capability_codes the
                    service has). Additive per matched capability.

    dense_score     Only when dense search is on (settings.embedding_base_url).
                    DENSE_WEIGHT * (sim - min) / (1 - min), where sim is the
                    cosine similarity of query and item embeddings and min is
                    settings.dense_min_similarity.

Relevance gate (dense search on)
    Items with sim < settings.dense_min_similarity are dropped, so an
    off-topic query returns nothing and the reasoning layer answers "no
    matching service found". Items without an embedding stay only if they
    have a full-text match. Survivors scoring below RELATIVE_MIN_SCORE of the
    top item's score are dropped as weak tail matches. If embedding the query fails, retrieval logs a
    warning and falls back to full-text ranking without a gate.

Boost constant rationale
    NODE_BOOST = 0.4
        A node-only match reaches 0.40. A meaningful text hit (ts_rank ≈ 0.5+
        for well-matched docs) comfortably beats that, confirming text is the
        primary signal.
    CAPABILITY_BOOST = 0.15
        Matching one capability adds 0.15; two adds 0.30. Combined with a
        node match (0.40 + 0.30 = 0.70), a strong facet combo can still be
        outranked by a very strong text match, but a weak text hit will
        correctly yield to a well-matched service.

Invariant compliance
    - is_published = TRUE / status = 'PUBLISHED' guards are mandatory in every
      query arm so the moderation quarantine is enforced unconditionally
      (AGENTS.md invariant 3).
    - score_breakdown exposes individual components so recommendations can be
      explained in the catalogue's own terms (AGENTS.md invariant 1).
    - Submissions are queried in a separate UNION arm; provenance is preserved
      via the `source` field ('service' | 'submission').
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

import sqlalchemy as sa

from app import embeddings
from app.config import settings
from app.sync_db import get_sync_engine

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Boost constants
# ---------------------------------------------------------------------------

NODE_BOOST: float = 0.4
"""Score added when the service node_code matches filters.node_code."""

CAPABILITY_BOOST: float = 0.15
"""Score added per capability_code in filters that the service possesses."""

_TS_RANK_FLOOR: float = 1e-10

# Hybrid weights, tuned together on data/eval_retrieval.json (docs/retrieval.md#evaluation).
# ts_rank saturates near 1.0 for any title sharing a word like "power" or
# "forecast", so with dense search on it counts half and meaning decides.
TEXT_WEIGHT: float = 0.5
"""Weight of ts_rank when dense search is on (text-only mode keeps 1.0)."""

DENSE_WEIGHT: float = 3.0
"""Weight of the rescaled dense similarity (0..1 above the gate)."""

RELATIVE_MIN_SCORE: float = 0.6
"""With dense search on, drop items scoring below this fraction of the top item's score."""

DENSE_POOL: int = 200
"""Rows scored for dense similarity per query — the whole published catalogue today.

shortcut: the pool is chosen by keyword order, so with more published services and
submissions than this, an item with no keyword match could be left out; add a
nearest-neighbour arm (ORDER BY embedding <=> query, which the HNSW index serves) then."""

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass
class RetrievalFilters:
    """Optional hints that boost (not exclude) ranked services."""

    node_code: str | None = None
    capability_codes: list[str] = field(default_factory=list)


@dataclass
class ScoreBreakdown:
    """Per-component scores that sum to RetrievalResult.score."""

    text: float
    node: float
    capability: float
    dense: float | None = None
    """Dense-similarity contribution; None when dense search is off or the item has no embedding."""


@dataclass
class RetrievalResult:
    service_id: int
    title: str
    owner: str | None
    node_code: str | None
    score: float
    score_breakdown: ScoreBreakdown
    source: str = "service"
    """'service' for curated catalogue items; 'submission' for user submissions."""
    submission_id: str | None = None
    """UUID of the submission (submissions only; None for services)."""


@dataclass
class PassageFigure:
    """A captioned figure in a passage's section; the caption as written, the images served by id."""

    label: str  # "Figure 12"
    caption: str
    image_ids: list[int]  # document_figure ids: one caption may cover several images
    licence: str  # as the document states it, "CC BY 4.0"
    licence_url: str


@dataclass
class Passage:
    """A chunk of an approved project document, returned under the published services its section is linked to."""

    chunk_id: int
    document_title: str
    kind: str
    source_url: str
    section: str | None  # heading path, e.g. "4 TEF EV > 4.1 ... > 4.1.3 Demonstration Scenario"
    anchor: str | None  # "§4.1.3" (deliverable) or "#inputs" (README heading)
    text: str
    service_ids: list[int]
    score: float
    figures: list[PassageFigure] = field(default_factory=list)  # captions that appear in this passage's text

    @property
    def link(self) -> str:
        """The source; with the heading anchor where the page has one (a README on GitHub), a § number has none."""
        return self.source_url + self.anchor if self.anchor and self.anchor.startswith("#") else self.source_url


# ---------------------------------------------------------------------------
# SQL template
# ---------------------------------------------------------------------------

# The query UNIONs published catalogue services with published user
# submissions. Both arms use the same tsvector FTS approach via their
# respective search_tsv GENERATED columns.
#
# Tiebreaker:
#   - Equal-scored items sort source ASC ('service' < 'submission'), keeping
#     curated services ahead of user submissions on draws.
#   - Within services, ascending service_id preserves the stable ordering
#     the existing tests rely on.
#   - Within submissions, ascending submission_id (UUID text) is deterministic.
#
# Quarantine enforcement:
#   - service arm: WHERE s.is_published = TRUE
#   - submission arm: WHERE sub.status = 'PUBLISHED'
#   Neither arm can be opted out by callers.

_RETRIEVE_SQL = sa.text("""
    WITH cap_boost AS (
        SELECT
            sc.service_id,
            CAST(COUNT(*) AS FLOAT) * :cap_boost_const AS cap_score
        FROM service_capability sc
        WHERE sc.capability_code = ANY(:capability_codes)
        GROUP BY sc.service_id
    ),
    service_rows AS (
        SELECT
            s.id                                                         AS service_id,
            s.title,
            s.owner,
            s.node_code,
            CASE
                WHEN :has_query
                THEN ts_rank(s.search_tsv, plainto_tsquery('english', :query))
                ELSE 0.0
            END                                                          AS text_score,
            CASE
                WHEN CAST(:node_code AS TEXT) IS NOT NULL AND s.node_code = :node_code
                THEN :node_boost_const
                ELSE 0.0
            END                                                          AS node_score,
            COALESCE(cb.cap_score, 0.0)                                  AS cap_score,
            'service'                                                AS source,
            NULL::TEXT                                               AS submission_id,
            1 - (s.embedding <=> CAST(:query_vector AS vector))      AS sim
        FROM service s
        LEFT JOIN cap_boost cb ON cb.service_id = s.id
        WHERE s.is_published = TRUE
    ),
    submission_rows AS (
        SELECT
            0                                                            AS service_id,
            sub.title,
            NULL::TEXT                                                   AS owner,
            sub.node_code,
            CASE
                WHEN :has_query
                THEN ts_rank(sub.search_tsv, plainto_tsquery('english', :query))
                ELSE 0.0
            END                                                          AS text_score,
            CASE
                WHEN CAST(:node_code AS TEXT) IS NOT NULL AND sub.node_code = :node_code
                THEN :node_boost_const
                ELSE 0.0
            END                                                          AS node_score,
            0.0                                                          AS cap_score,
            'submission'                                             AS source,
            sub.id::TEXT                                             AS submission_id,
            1 - (sub.embedding <=> CAST(:query_vector AS vector))    AS sim
        FROM submission sub
        WHERE sub.status = 'PUBLISHED'
    )
    SELECT *
    FROM (
        SELECT * FROM service_rows
        UNION ALL
        SELECT * FROM submission_rows
    ) combined
    ORDER BY
        (text_score + node_score + cap_score) DESC,
        source ASC,
        service_id ASC,
        submission_id ASC NULLS LAST
    LIMIT :limit
""")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def retrieve(
    query: str | None,
    filters: RetrievalFilters,
    limit: int = 10,
) -> list[RetrievalResult]:
    """Return ranked published content matching *query* and *filters*.

    Includes both curated catalogue services (is_published=TRUE) and
    user-submitted ideas (status='PUBLISHED'). Both arms are quarantine-guarded:
    no PENDING_REVIEW or REJECTED submission can appear.

    Every published item is a candidate (soft model). Facets boost score
    rather than exclude. Unknown filter values boost nothing silently. With
    dense search on, items below settings.dense_min_similarity are dropped,
    so the result may be empty.

    Args:
        query: Free-text string in natural language. None or empty string
               returns all published content ranked by facet boost then
               stable tiebreaker (source ASC, service_id ASC, submission_id ASC).
        filters: Optional node_code and capability_codes hints.
        limit: Cap on result count. Ranking is applied before the cap.

    Returns:
        Ordered list of RetrievalResult. score_breakdown components (dense
        counted as 0 when None) sum to score.
        result.source indicates 'service' or 'submission'.
        result.submission_id is set for submissions, None for services.
    """
    query_text = (query or "").strip()
    has_query = bool(query_text)
    use_dense = has_query and embeddings.enabled()
    cap_codes = list(filters.capability_codes) if filters.capability_codes else []

    query_vector: list[float] | None = None
    if use_dense:
        try:
            query_vector = embeddings.embed_query(query_text)
        except Exception:
            logger.warning(
                "Embedding service unavailable; falling back to full-text ranking",
                exc_info=True,
                extra={"event": "embedding_failed", "stage": "retrieval"},
            )

    params = {
        "query_vector": query_vector,
        "has_query": has_query,
        "query": query_text,
        "node_code": filters.node_code,
        "node_boost_const": NODE_BOOST,
        "capability_codes": cap_codes,
        "cap_boost_const": CAPABILITY_BOOST,
        "limit": DENSE_POOL if use_dense else limit,
    }

    with get_sync_engine().connect() as conn:
        rows = conn.execute(_RETRIEVE_SQL, params).fetchall()

    min_sim = settings.dense_min_similarity
    results: list[RetrievalResult] = []
    for row in rows:
        # ts_rank's floor when no query word matches is 1e-20, not 0.
        text = float(row.text_score) if row.text_score > _TS_RANK_FLOOR else 0.0
        if query_vector is not None:
            text *= TEXT_WEIGHT
        dense: float | None = None
        if query_vector is not None:
            if row.sim is None:
                if text == 0.0:
                    continue  # no embedding and no text match: no evidence of relevance
            else:
                sim = float(row.sim)
                if sim < min_sim:
                    continue
                dense = DENSE_WEIGHT * (sim - min_sim) / (1 - min_sim)
        breakdown = ScoreBreakdown(
            text=text,
            node=float(row.node_score),
            capability=float(row.cap_score),
            dense=dense,
        )
        results.append(
            RetrievalResult(
                service_id=row.service_id,
                title=row.title,
                owner=row.owner,
                node_code=row.node_code,
                score=round(breakdown.text + breakdown.node + breakdown.capability + (breakdown.dense or 0.0), 6),
                score_breakdown=breakdown,
                source=row.source,
                submission_id=row.submission_id,
            )
        )
    if query_vector is not None and results:
        results.sort(key=lambda r: r.score, reverse=True)  # stable: SQL tiebreaker order survives
        floor = RELATIVE_MIN_SCORE * results[0].score
        results = [r for r in results if r.score >= floor]
    return results[:limit]


# ---------------------------------------------------------------------------
# Passages: project documents as evidence under services
# ---------------------------------------------------------------------------

PASSAGE_LIMIT: int = 5
"""Passages per search_documents call."""

# Only chunks of approved documents (is_published) whose section is linked to a published service: a
# passage is evidence for a service, never a result of its own (AGENTS.md, Retrieval; invariant 3).
# A link without an anchor covers the whole document; "§4.1" covers §4.1 and §4.1.x; "inputs" covers #inputs.
_PASSAGES_SQL = sa.text("""
    WITH linked AS (
        SELECT c.id AS chunk_id, array_agg(DISTINCT ds.service_id ORDER BY ds.service_id) AS service_ids
        FROM document_chunk c
        JOIN document d          ON d.id = c.document_id
        JOIN document_service ds ON ds.document_id = d.id
        JOIN service s           ON s.id = ds.service_id
        WHERE d.is_published = TRUE
          AND s.is_published = TRUE
          AND (ds.anchor IS NULL
               OR ltrim(c.anchor, '#') = ds.anchor
               OR starts_with(ltrim(c.anchor, '#'), ds.anchor || '.'))
          AND (CAST(:service_ids AS BIGINT[]) IS NULL OR ds.service_id = ANY(CAST(:service_ids AS BIGINT[])))
        GROUP BY c.id
    ),
    scored AS (
        SELECT c.id AS chunk_id, d.title AS document_title, d.kind, d.source_url, c.heading_path, c.anchor,
               c.text, l.service_ids,
               ts_rank(c.search_tsv, plainto_tsquery('english', :query))  AS text_score,
               1 - (c.embedding <=> CAST(:query_vector AS vector))         AS sim
        FROM linked l
        JOIN document_chunk c ON c.id = l.chunk_id
        JOIN document d       ON d.id = c.document_id
    )
    SELECT *,
           :text_weight * text_score
             + COALESCE(:dense_weight * (sim - :min_sim) / (1 - :min_sim), 0.0) AS score
    FROM scored
    WHERE CASE WHEN sim IS NULL THEN text_score > :ts_floor ELSE sim >= :min_sim END
    ORDER BY score DESC, chunk_id
    LIMIT :limit
""")


# A figure belongs to a passage when it is in the passage's section and its caption is in the passage's text.
_FIGURES_SQL = sa.text("""
    SELECT c.id AS chunk_id, f.id, f.label, f.caption, f.licence, f.licence_url
    FROM document_chunk c
    JOIN document_figure f ON f.document_id = c.document_id
                          AND f.anchor IS NOT DISTINCT FROM c.anchor
                          AND strpos(c.text, f.caption) > 0
                          AND f.licence IS NOT NULL
    WHERE c.id = ANY(:ids)
    ORDER BY c.id, f.ordinal
""")

# Served only while a passage around it could be: approved document, section linked to a published service;
# and only under a licence the document states.
_FIGURE_IMAGE_SQL = sa.text("""
    SELECT f.media_type, f.image
    FROM document_figure f
    JOIN document d ON d.id = f.document_id AND d.is_published = TRUE
    WHERE f.id = :id
      AND f.licence IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM document_service ds JOIN service s ON s.id = ds.service_id AND s.is_published = TRUE
        WHERE ds.document_id = d.id
          AND (ds.anchor IS NULL
               OR ltrim(f.anchor, '#') = ds.anchor
               OR starts_with(ltrim(f.anchor, '#'), ds.anchor || '.')))
""")


# Passages of one service's linked sections that hold a figure with a licence, in document order.
_SERVICE_FIGURE_PASSAGES_SQL = sa.text("""
    SELECT c.id AS chunk_id, d.title AS document_title, d.kind, d.source_url, c.heading_path, c.anchor, c.text
    FROM document_chunk c
    JOIN document d ON d.id = c.document_id AND d.is_published = TRUE
    WHERE EXISTS (
            SELECT 1 FROM document_service ds JOIN service s ON s.id = ds.service_id AND s.is_published = TRUE
            WHERE ds.document_id = d.id AND ds.service_id = :service_id
              AND (ds.anchor IS NULL
                   OR ltrim(c.anchor, '#') = ds.anchor
                   OR starts_with(ltrim(c.anchor, '#'), ds.anchor || '.')))
      AND EXISTS (
            SELECT 1 FROM document_figure f
            WHERE f.document_id = c.document_id AND f.anchor IS NOT DISTINCT FROM c.anchor
              AND strpos(c.text, f.caption) > 0 AND f.licence IS NOT NULL)
    ORDER BY d.title, c.ordinal
    LIMIT :limit
""")


def service_figures(service_id: int, limit: int = 10) -> list[Passage]:
    """The passages with figures in the approved documents linked to *service_id*, each with its figures.

    Same visibility as retrieve_passages (approved document, section linked to
    the published service, figure with a licence); no ranking: document order.
    """
    with get_sync_engine().connect() as conn:
        rows = conn.execute(_SERVICE_FIGURE_PASSAGES_SQL, {"service_id": service_id, "limit": limit}).fetchall()
    passages = [
        Passage(
            r.chunk_id, r.document_title, r.kind, r.source_url, r.heading_path, r.anchor, r.text, [service_id], 0.0
        )
        for r in rows
    ]
    _attach_figures(passages)
    return passages


def _attach_figures(passages: list[Passage]) -> None:
    """Add to each passage the figures of its section whose caption is in its text."""
    if not passages:
        return
    by_chunk = {p.chunk_id: p for p in passages}
    with get_sync_engine().connect() as conn:
        for r in conn.execute(_FIGURES_SQL, {"ids": list(by_chunk)}):
            figures = by_chunk[r.chunk_id].figures
            if figures and (figures[-1].label, figures[-1].caption) == (r.label, r.caption):
                figures[-1].image_ids.append(r.id)
            else:
                figures.append(PassageFigure(r.label, r.caption, [r.id], r.licence, r.licence_url))


def figure_image(image_id: int) -> tuple[str, bytes] | None:
    """(media type, bytes) of a figure image, or None when it doesn't exist or isn't visible."""
    with get_sync_engine().connect() as conn:
        row = conn.execute(_FIGURE_IMAGE_SQL, {"id": image_id}).first()
    return (row.media_type, bytes(row.image)) if row else None


def retrieve_passages(
    query: str, service_ids: Sequence[int] | None = None, limit: int = PASSAGE_LIMIT
) -> list[Passage]:
    """Passages from approved documents matching *query*, each with the published services it is evidence for.

    Same scoring as retrieve(): full-text rank, plus the dense similarity
    above the relevance gate when embeddings are on (without them, a
    passage needs a full-text match). *service_ids* keeps passages linked to
    one of those services. Unapproved documents, and chunks no link covers, never
    appear.
    """
    if not query or not query.strip():
        return []
    query_vector: list[float] | None = None
    if embeddings.enabled():
        try:
            query_vector = embeddings.embed_query(query.strip())
        except Exception:
            logger.warning(
                "Embedding service unavailable; passages ranked by full text only",
                exc_info=True,
                extra={"event": "embedding_failed", "stage": "passages"},
            )
    params = {
        "query": query.strip(),
        "query_vector": query_vector,
        "service_ids": list(service_ids) if service_ids is not None else None,
        "text_weight": TEXT_WEIGHT if query_vector is not None else 1.0,
        "dense_weight": DENSE_WEIGHT,
        "min_sim": settings.dense_min_similarity,
        "ts_floor": _TS_RANK_FLOOR,
        "limit": limit,
    }
    with get_sync_engine().connect() as conn:
        rows = conn.execute(_PASSAGES_SQL, params).fetchall()
    passages = [
        Passage(
            chunk_id=r.chunk_id,
            document_title=r.document_title,
            kind=r.kind,
            source_url=r.source_url,
            section=r.heading_path,
            anchor=r.anchor,
            text=r.text,
            service_ids=list(r.service_ids),
            score=round(float(r.score), 6),
        )
        for r in rows
    ]
    if passages and query_vector is not None:
        floor = RELATIVE_MIN_SCORE * passages[0].score
        passages = [p for p in passages if p.score >= floor]
    _attach_figures(passages)
    return passages
