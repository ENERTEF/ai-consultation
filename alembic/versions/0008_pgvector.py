"""Embeddings as pgvector vector(768) with HNSW indexes.

The dense similarity moves from Python into SQL (cosine distance, ``<=>``).
Same vectors, same similarity on L2-normalised embeddings; the type and the
extension are what document chunks will need. Requires the pgvector
extension in the server image (``pgvector/pgvector:pg16``) and a role that
may create it (the compose files' database owner can).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("service", "submission")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector(768) USING embedding::vector(768)")
        op.execute(f"CREATE INDEX {table}_embedding_hnsw ON {table} USING hnsw (embedding vector_cosine_ops)")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"DROP INDEX {table}_embedding_hnsw")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE REAL[] USING embedding::real[]")
