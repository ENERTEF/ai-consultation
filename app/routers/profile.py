"""Profile CRUD endpoints — authenticated users only.

GET    /api/profile   — return caller's stored profile (404 if not yet created)
PUT    /api/profile   — upsert caller's profile
DELETE /api/profile   — delete caller's profile

All endpoints require a valid auth subject (Keycloak in production, X-Debug-Sub
header in stub mode). Guest users (no auth) receive 401.

Personal data is stored in the user_profile table keyed by Keycloak subject.
"""

from __future__ import annotations

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import ratelimit
from app.auth import AuthenticatedUser, require_auth
from app.ratelimit import rate_limit
from app.sync_db import get_sync_engine

router = APIRouter(tags=["profile"])

_USER_PROFILE = sa.table(
    "user_profile",
    sa.column("sub", sa.Text),
    sa.column("user_type", sa.Text),
    sa.column("node_hint", sa.Text),
    sa.column("capability_hints", sa.ARRAY(sa.Text)),
    sa.column("domain_tags", sa.ARRAY(sa.Text)),
    sa.column("skills", sa.ARRAY(sa.Text)),
    sa.column("strategic_goals", sa.Text),
    sa.column("created_at"),
    sa.column("updated_at"),
    sa.column("consent_version", sa.Text),
)


class ProfileResponse(BaseModel):
    sub: str
    user_type: str | None
    node_hint: str | None
    capability_hints: list[str]
    domain_tags: list[str]
    skills: list[str]
    strategic_goals: str | None
    consent_version: str


class ProfileUpsertRequest(BaseModel):
    user_type: str | None = None
    node_hint: str | None = None
    capability_hints: list[str] = []
    domain_tags: list[str] = []
    skills: list[str] = []
    strategic_goals: str | None = None
    consent_version: str


def _row_to_response(row: sa.engine.Row) -> ProfileResponse:
    return ProfileResponse(
        sub=row.sub,
        user_type=row.user_type,
        node_hint=row.node_hint,
        capability_hints=row.capability_hints or [],
        domain_tags=row.domain_tags or [],
        skills=row.skills or [],
        strategic_goals=row.strategic_goals,
        consent_version=row.consent_version,
    )


@router.get("/profile", response_model=ProfileResponse)
def get_profile(user: Annotated[AuthenticatedUser, Depends(require_auth)]) -> ProfileResponse:
    with get_sync_engine().connect() as conn:
        row = conn.execute(sa.select(_USER_PROFILE).where(_USER_PROFILE.c.sub == user.sub)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _row_to_response(row)


@router.put("/profile", response_model=ProfileResponse, dependencies=[Depends(rate_limit(ratelimit.PROFILE_WRITES))])
def upsert_profile(
    body: ProfileUpsertRequest,
    user: Annotated[AuthenticatedUser, Depends(require_auth)],
) -> ProfileResponse:
    values = {
        "sub": user.sub,
        "user_type": body.user_type,
        "node_hint": body.node_hint,
        "capability_hints": body.capability_hints,
        "domain_tags": body.domain_tags,
        "skills": body.skills,
        "strategic_goals": body.strategic_goals,
        "consent_version": body.consent_version,
    }
    stmt = sa.text("""
        INSERT INTO user_profile
            (sub, user_type, node_hint, capability_hints, domain_tags,
             skills, strategic_goals, consent_version, updated_at)
        VALUES
            (:sub, :user_type, :node_hint, :capability_hints, :domain_tags,
             :skills, :strategic_goals, :consent_version, now())
        ON CONFLICT (sub) DO UPDATE SET
            user_type        = EXCLUDED.user_type,
            node_hint        = EXCLUDED.node_hint,
            capability_hints = EXCLUDED.capability_hints,
            domain_tags      = EXCLUDED.domain_tags,
            skills           = EXCLUDED.skills,
            strategic_goals  = EXCLUDED.strategic_goals,
            consent_version  = EXCLUDED.consent_version,
            updated_at       = now()
        RETURNING sub, user_type, node_hint, capability_hints, domain_tags,
                  skills, strategic_goals, created_at, updated_at, consent_version
    """)
    with get_sync_engine().begin() as conn:
        row = conn.execute(stmt, values).fetchone()
    if row is None:
        raise HTTPException(status_code=500, detail="Database did not return the written row")
    return _row_to_response(row)


@router.delete("/profile", status_code=204, dependencies=[Depends(rate_limit(ratelimit.PROFILE_WRITES))])
def delete_profile(user: Annotated[AuthenticatedUser, Depends(require_auth)]) -> None:
    with get_sync_engine().begin() as conn:
        conn.execute(sa.delete(_USER_PROFILE).where(_USER_PROFILE.c.sub == user.sub))
