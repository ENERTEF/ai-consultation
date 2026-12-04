"""Submission endpoints — authenticated users only.

POST /api/submissions      — create a submission (enters PENDING_REVIEW)
GET  /api/submissions/mine — caller's own submissions (all statuses)

Every submission carries the caller's Keycloak subject as submitter_sub.
Guests receive 401. The status field is set by the system (always
PENDING_REVIEW on creation); callers cannot choose it.

node_code, if provided, is validated fail-closed against the controlled
vocabulary before insertion. An unknown code returns 422.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import ratelimit
from app.auth import AuthenticatedUser, require_auth
from app.profiling import KNOWN_NODE_CODES
from app.ratelimit import rate_limit
from app.sync_db import get_sync_engine

router = APIRouter(tags=["submissions"])

_SELECT_COLS = """
    id, title, body, node_code, status, submitter_sub,
    created_at, moderated_at, moderated_by, reject_reason
"""


class SubmissionCreate(BaseModel):
    title: str
    body: str
    node_code: str | None = None


class SubmissionResponse(BaseModel):
    id: str
    title: str
    body: str
    node_code: str | None
    status: str
    submitter_sub: str
    created_at: datetime
    moderated_at: datetime | None
    moderated_by: str | None
    reject_reason: str | None


def row_to_response(row: sa.engine.Row) -> SubmissionResponse:
    return SubmissionResponse(
        id=str(row.id),
        title=row.title,
        body=row.body,
        node_code=row.node_code,
        status=row.status,
        submitter_sub=row.submitter_sub,
        created_at=row.created_at,
        moderated_at=row.moderated_at,
        moderated_by=row.moderated_by,
        reject_reason=row.reject_reason,
    )


@router.post(
    "/submissions",
    response_model=SubmissionResponse,
    status_code=201,
    dependencies=[Depends(rate_limit(ratelimit.SUBMISSIONS))],
)
def create_submission(
    body: SubmissionCreate,
    user: Annotated[AuthenticatedUser, Depends(require_auth)],
) -> SubmissionResponse:
    """Create a submission in PENDING_REVIEW. submitter_sub = caller's sub."""
    if body.node_code is not None and body.node_code not in KNOWN_NODE_CODES:
        raise HTTPException(
            status_code=422,
            detail=(f"Unknown node_code {body.node_code!r}. Must be one of: {', '.join(sorted(KNOWN_NODE_CODES))}"),
        )
    stmt = sa.text(f"""
        INSERT INTO submission
            (id, title, body, submitter_sub, node_code, status, created_at)
        VALUES
            (gen_random_uuid(), :title, :body, :sub, :node_code,
             'PENDING_REVIEW', now())
        RETURNING {_SELECT_COLS}
    """)  # noqa: S608 only the constant _SELECT_COLS is interpolated
    with get_sync_engine().begin() as conn:
        row = conn.execute(
            stmt,
            {
                "title": body.title,
                "body": body.body,
                "sub": user.sub,
                "node_code": body.node_code,
            },
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=500, detail="Database did not return the written row")
    return row_to_response(row)


@router.get("/submissions/mine", response_model=list[SubmissionResponse])
def get_my_submissions(
    user: Annotated[AuthenticatedUser, Depends(require_auth)],
) -> list[SubmissionResponse]:
    """Return all submissions created by the authenticated caller, newest first."""
    stmt = sa.text(f"""
        SELECT {_SELECT_COLS}
        FROM submission
        WHERE submitter_sub = :sub
        ORDER BY created_at DESC
    """)  # noqa: S608 only the constant _SELECT_COLS is interpolated
    with get_sync_engine().connect() as conn:
        rows = conn.execute(stmt, {"sub": user.sub}).fetchall()
    return [row_to_response(r) for r in rows]
