"""Submission table for user-contributed ideas/projects.

submitter_sub is NOT NULL in release 1 (authenticated-only submission).
The status CHECK allows all lifecycle states from data-model.md for
forward-compatibility; release 1 only uses PENDING_REVIEW, PUBLISHED,
REJECTED.

search_tsv is a GENERATED ALWAYS AS STORED tsvector column (same pattern
as service.search_tsv), enabling full-text search over published submissions
in the retrieval layer.

Revision ID: 0004
Revises: 0003
Create Date: 2026-06-16
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE submission (
            id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            title          TEXT NOT NULL,
            body           TEXT NOT NULL,
            submitter_sub  TEXT NOT NULL,
            node_code      TEXT REFERENCES tef_node(code),
            status         TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            moderated_at   TIMESTAMPTZ,
            moderated_by   TEXT,
            reject_reason  TEXT,
            search_tsv     TSVECTOR
                GENERATED ALWAYS AS (
                    setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                    setweight(to_tsvector('english', coalesce(body, '')), 'B')
                ) STORED,

            CONSTRAINT submission_status_chk CHECK (
                status IN (
                    'DRAFT', 'PENDING_REVIEW', 'APPROVED',
                    'PUBLISHED', 'REJECTED', 'ARCHIVED'
                )
            )
        )
    """)

    op.execute("CREATE INDEX submission_status_idx ON submission (status)")
    op.execute("CREATE INDEX submission_search_idx ON submission USING GIN (search_tsv)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS submission_search_idx")
    op.execute("DROP INDEX IF EXISTS submission_status_idx")
    op.execute("DROP TABLE IF EXISTS submission")
