"""Licence of a figure, as its document states it ("CC BY 4.0" and the licence link).

The reader takes both from the document's copyright message, never from
a model or a default (AGENTS.md invariant 2). A figure without a licence
is not shown or served; rows written before this migration have none and
come back with the next load, for review.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE document_figure ADD COLUMN licence TEXT, ADD COLUMN licence_url TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE document_figure DROP COLUMN licence, DROP COLUMN licence_url")
