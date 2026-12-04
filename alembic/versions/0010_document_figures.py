"""Figures of project documents: captioned images, stored with their document.

One row per image; a caption that covers several images has several rows
with the same label and caption. The caption is stored as written, never a
model description (AGENTS.md invariant 2). A figure has no approval of its
own: it is visible exactly when its document is approved and its section is
linked to a published service, like the passages around it (invariant 3).
Images live in the database, so they are approved, removed and backed up
together with their document.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE document_figure (
            id           BIGSERIAL PRIMARY KEY,
            document_id  UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
            ordinal      INT  NOT NULL,
            anchor       TEXT,
            label        TEXT NOT NULL,
            caption      TEXT NOT NULL,
            media_type   TEXT NOT NULL CHECK (media_type IN ('image/png', 'image/jpeg')),
            image        BYTEA NOT NULL,
            image_sha256 TEXT NOT NULL,
            UNIQUE (document_id, ordinal)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE document_figure")
