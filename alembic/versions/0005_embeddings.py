"""Dense-search embeddings on services and submissions.

Plain REAL[] (L2-normalised vectors) rather than pgvector: the corpus is ~64
items and similarity is computed in Python per query. NULL means "not
embedded" — retrieval then requires a full-text match for that row.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-19
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE service ADD COLUMN embedding REAL[]")
    op.execute("ALTER TABLE submission ADD COLUMN embedding REAL[]")


def downgrade() -> None:
    op.execute("ALTER TABLE submission DROP COLUMN embedding")
    op.execute("ALTER TABLE service DROP COLUMN embedding")
