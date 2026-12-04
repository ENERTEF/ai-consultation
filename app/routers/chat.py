"""Chat API router: one stateless turn per request.

Endpoints:
    POST /api/chat   — receive a user message, return recommendations

Access model:
    Anonymous users get the retrieved list only: hybrid search, no LLM call,
    no cookie, nothing stored. Signed-in users (any valid token, no role
    needed) also get LLM context extraction, seeded from their stored
    profile, and LLM-written explanations. ANONYMOUS_LLM=true (demo) gives
    anonymous users the LLM path too, without a profile. The server keeps no
    per-user state between requests.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from app import catalogue, ratelimit, retrieval
from app.agent import AgentError, run_agent
from app.auth import AuthenticatedUser, get_current_user
from app.config import settings
from app.llm import LLMProvider, get_provider
from app.profiling import extract_context, merge_extraction
from app.ratelimit import rate_limit
from app.reasoning import Evidence, Recommendation, RecommendationResult, UserContext, recommend
from app.retrieval import ScoreBreakdown
from app.sync_db import get_sync_engine

logger = logging.getLogger(__name__)

router = APIRouter(tags=["chat"])

# ---------------------------------------------------------------------------
# Dependency: LLM provider (injectable for tests)
# ---------------------------------------------------------------------------


def get_llm_provider() -> LLMProvider:
    return get_provider()


# ---------------------------------------------------------------------------
# Request / response shapes
# ---------------------------------------------------------------------------


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=2000)


class ChatRequest(BaseModel):
    # At least one non-space character (an empty message would still cost an LLM call),
    # at most 2,000 like a history turn: the whole message goes to the LLM on every agent step.
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    # Recent turns kept by the client, so follow-ups ("the second one") work without
    # server state. Used by the agent only; never stored or logged.
    history: list[ChatTurn] = Field(default=[], max_length=6)
    # Services the user selected: the agent answers about these only. Ids are checked against the
    # published catalogue; the pipeline and the guest list ignore them.
    focus: list[int] = Field(default=[], max_length=5)


class ScoreBreakdownItem(BaseModel):
    """Additive components of `score`: why an item ranked where it did, not a calibrated confidence."""

    text: float  # full-text (keyword) match
    node: float  # boost for matching the user's energy node
    capability: float  # boost per matching capability
    dense: float | None  # semantic similarity above the relevance gate; None when dense search is off


class FigureItem(BaseModel):
    """A figure of the cited passage's section: its caption as written and its images."""

    label: str  # "Figure 12"
    caption: str
    images: list[str]  # /api/figures/{id}; one caption may cover several images
    licence: str  # as the document states it, "CC BY 4.0"; credit the document (EvidenceItem) when showing it
    licence_url: str


class EvidenceItem(BaseModel):
    """A passage of a project document the answer cites for this service; all fields from the database."""

    document: str  # the document's title, e.g. a deliverable's "D5.2 - Demonstration of AI services ..."
    section: str | None  # heading path of the passage
    anchor: str | None  # "§4.1.3" (deliverable section number) or "#inputs" (README heading, part of link)
    link: str  # the document's source link
    figures: list[FigureItem] = []  # figures the answer cites from this passage


class ServiceItem(BaseModel):
    service_id: int
    title: str
    owner: str | None
    node_code: str | None
    score: float
    score_breakdown: ScoreBreakdownItem
    why: str | None  # None for anonymous users (list only)
    source: str  # 'service' | 'submission'
    submission_id: str | None  # set for submissions (their service_id is 0)
    # Catalogue page fields (services only; empty for submissions)
    source_url: str | None = None  # the service's enertef.eu page
    repository_url: str | None = None
    readme_url: str | None = None  # the repository README, pinned to the commit it was read at
    business_need: str | None = None
    kpis: list[str] = []
    data_provided: list[str] = []
    evidence: list[EvidenceItem] = []  # agent mode: cited passages from project documents


class ContextSummary(BaseModel):
    node_code: str | None
    capability_codes: list[str]


class ChatResponse(BaseModel):
    reply: str
    recommendations: list[ServiceItem]
    context: ContextSummary
    used_llm: bool
    clarifying_question: str | None = None  # set when the need was too vague; recommendations are then empty


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _profile_context(user: AuthenticatedUser) -> UserContext:
    """The signed-in user's stored profile hints, or an empty context (best effort)."""
    try:
        with get_sync_engine().connect() as conn:
            row = conn.execute(
                sa.text("SELECT node_hint, capability_hints FROM user_profile WHERE sub = :sub"),
                {"sub": user.sub},
            ).fetchone()
    except Exception:
        return UserContext()
    if row is None:
        return UserContext()
    return UserContext(node_code=row.node_hint, capability_codes=list(row.capability_hints or []))


def _card_fields(record: dict | None) -> dict:
    if record is None:
        return {}
    keys = ("source_url", "repository_url", "readme_url", "business_need", "kpis", "data_provided")
    return {k: record[k] for k in keys if record.get(k) is not None}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _selected_services(ids: list[int]) -> RecommendationResult | None:
    """When the agent fails on a focused turn: the selected services' cards and an honest note."""
    records = catalogue.get_services(ids)
    if not records:
        return None
    return RecommendationResult(
        recommendations=[
            Recommendation(
                service_id=sid,
                title=r["title"],
                owner=r["owner"],
                node_code=r["node_code"],
                score=0.0,
                score_breakdown=ScoreBreakdown(text=0.0, node=0.0, capability=0.0),
                why=None,
            )
            for sid, r in records.items()
        ],
        summary="I couldn't answer that just now. Here are the services you selected: ask again, "
        "or clear the selection to search the whole catalogue.",
        used_llm=False,
    )


def _evidence_item(e: Evidence) -> EvidenceItem:
    figures = [
        FigureItem(
            label=f.label,
            caption=f.caption,
            images=[f"/api/figures/{i}" for i in f.image_ids],
            licence=f.licence,
            licence_url=f.licence_url,
        )
        for f in e.figures
    ]
    return EvidenceItem(document=e.document, section=e.section, anchor=e.anchor, link=e.link, figures=figures)


@router.get(
    "/figures/{image_id}", response_class=Response, responses={200: {"content": {"image/png": {}, "image/jpeg": {}}}}
)
def figure(image_id: int) -> Response:
    """A figure image of an approved document, from a section linked to a published service; 404 otherwise."""
    found = retrieval.figure_image(image_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Figure not found")
    media_type, image = found
    return Response(content=image, media_type=media_type, headers={"Cache-Control": "max-age=300"})


# Plain def: the DB and LLM calls below block, so FastAPI must run this in its threadpool.
@router.post("/chat", response_model=ChatResponse, dependencies=[Depends(rate_limit(ratelimit.CHAT))])
def chat(
    body: ChatRequest,
    provider: Annotated[LLMProvider, Depends(get_llm_provider)],
    user: Annotated[AuthenticatedUser | None, Depends(get_current_user)],
) -> ChatResponse:
    """One chat turn. Anonymous: retrieved list only. Signed in: LLM context extraction and explanations."""
    if user is None and not settings.anonymous_llm:
        context = UserContext()
        result = recommend(body.message, context, limit=5, explain=False)
    else:
        profile = _profile_context(user) if user else UserContext()
        result = None
        if settings.reasoning_mode == "agent":
            try:
                turns = [(t.role, t.content) for t in body.history]
                result, context = run_agent(body.message, profile, provider, history=turns, focus=body.focus)
            except AgentError:
                logger.warning(
                    "Agent failed; answering with the pipeline", exc_info=True, extra={"event": "agent_fallback"}
                )
        if result is None and settings.reasoning_mode == "agent" and body.focus:
            result, context = _selected_services(body.focus), profile  # not an unscoped search
        if result is None:
            extracted = extract_context(body.message, provider)  # fail-closed: unknown codes are dropped
            node, caps = merge_extraction(profile.node_code, profile.capability_codes, extracted)  # message wins
            context = UserContext(node_code=node, capability_codes=caps)
            result = recommend(body.message, context, limit=5, provider=provider)

    details = catalogue.get_services([r.service_id for r in result.recommendations if r.source == "service"])

    return ChatResponse(
        reply=result.summary,
        recommendations=[
            ServiceItem(
                service_id=r.service_id,
                title=r.title,
                owner=r.owner,
                node_code=r.node_code,
                score=round(r.score, 4),
                score_breakdown=ScoreBreakdownItem(
                    text=round(r.score_breakdown.text, 4),
                    node=round(r.score_breakdown.node, 4),
                    capability=round(r.score_breakdown.capability, 4),
                    dense=None if r.score_breakdown.dense is None else round(r.score_breakdown.dense, 4),
                ),
                why=r.why,
                source=r.source,
                submission_id=r.submission_id,
                evidence=[_evidence_item(e) for e in r.evidence],
                **_card_fields(details.get(r.service_id) if r.source == "service" else None),
            )
            for r in result.recommendations
        ],
        context=ContextSummary(node_code=context.node_code, capability_codes=context.capability_codes),
        used_llm=result.used_llm,
        clarifying_question=result.clarifying_question,
    )
