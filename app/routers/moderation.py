"""Moderation endpoints — moderator only (Keycloak realm role MODERATOR_ROLE).

GET  /api/moderation/queue          — list PENDING_REVIEW submissions
POST /api/moderation/{id}/approve   — PENDING_REVIEW → PUBLISHED
POST /api/moderation/{id}/reject    — PENDING_REVIEW → REJECTED

Approving or rejecting a submission that is not in PENDING_REVIEW returns 409.
Attempting to moderate a non-existent submission returns 404.

Access control is enforced by require_moderator (builds on require_auth).
An empty MODERATOR_ROLE setting means nobody can moderate — fail closed.
"""

from __future__ import annotations

import logging
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import embeddings
from app.auth import AuthenticatedUser, require_moderator
from app.routers.submissions import _SELECT_COLS, SubmissionResponse, row_to_response
from app.sync_db import get_sync_engine

logger = logging.getLogger(__name__)

router = APIRouter(tags=["moderation"])


class RejectRequest(BaseModel):
    reject_reason: str | None = None


@router.get("/moderation/queue", response_model=list[SubmissionResponse])
def get_queue(
    _user: Annotated[AuthenticatedUser, Depends(require_moderator)],
) -> list[SubmissionResponse]:
    """Return all PENDING_REVIEW submissions, oldest first."""
    stmt = sa.text(f"""
        SELECT {_SELECT_COLS}
        FROM submission
        WHERE status = 'PENDING_REVIEW'
        ORDER BY created_at ASC
    """)  # noqa: S608 only the constant _SELECT_COLS is interpolated
    with get_sync_engine().connect() as conn:
        rows = conn.execute(stmt).fetchall()
    return [row_to_response(r) for r in rows]


@router.post("/moderation/{submission_id}/approve", response_model=SubmissionResponse)
def approve_submission(
    submission_id: str,
    user: Annotated[AuthenticatedUser, Depends(require_moderator)],
) -> SubmissionResponse:
    """Move a PENDING_REVIEW submission to PUBLISHED. Records moderator + timestamp."""
    response = _transition(submission_id, "PUBLISHED", user.sub, reject_reason=None)
    _embed_submission(submission_id)
    return response


def _embed_submission(submission_id: str) -> None:
    """Best effort: without an embedding, retrieval needs a full-text match for the submission."""
    if not embeddings.enabled():
        return
    try:
        with get_sync_engine().begin() as conn:
            row = conn.execute(
                sa.text("SELECT title, body FROM submission WHERE id = :id"), {"id": submission_id}
            ).one()
            vector = embeddings.embed_documents([(row.title, row.body)])[0]
            conn.execute(
                sa.text("UPDATE submission SET embedding = :v WHERE id = :id"), {"v": vector, "id": submission_id}
            )
    except Exception:
        logger.warning(
            "Could not embed published submission %s",
            submission_id,
            exc_info=True,
            extra={"event": "embedding_failed", "stage": "moderation", "submission_id": submission_id},
        )


@router.post("/moderation/{submission_id}/reject", response_model=SubmissionResponse)
def reject_submission(
    submission_id: str,
    body: RejectRequest,
    user: Annotated[AuthenticatedUser, Depends(require_moderator)],
) -> SubmissionResponse:
    """Move a PENDING_REVIEW submission to REJECTED. Records moderator + timestamp."""
    return _transition(submission_id, "REJECTED", user.sub, reject_reason=body.reject_reason)


def _transition(
    submission_id: str,
    new_status: str,
    moderator_sub: str,
    reject_reason: str | None,
) -> SubmissionResponse:
    with get_sync_engine().begin() as conn:
        current = conn.execute(
            sa.text("SELECT id, status FROM submission WHERE id = :id"),
            {"id": submission_id},
        ).fetchone()
        if current is None:
            raise HTTPException(status_code=404, detail="Submission not found")
        if current.status != "PENDING_REVIEW":
            raise HTTPException(
                status_code=409,
                detail=(f"Submission is in status {current.status!r} and cannot be moderated again"),
            )
        updated = conn.execute(
            sa.text(f"""
                UPDATE submission
                SET status       = :new_status,
                    moderated_at = now(),
                    moderated_by = :moderator,
                    reject_reason = :reject_reason
                WHERE id = :id
                RETURNING {_SELECT_COLS}
            """),  # noqa: S608 only the constant _SELECT_COLS is interpolated
            {
                "new_status": new_status,
                "moderator": moderator_sub,
                "reject_reason": reject_reason,
                "id": submission_id,
            },
        ).fetchone()
    if updated is None:
        raise HTTPException(status_code=500, detail="Database did not return the written row")
    return row_to_response(updated)
