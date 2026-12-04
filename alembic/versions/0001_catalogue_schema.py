"""Catalogue schema: tef_node, capability, service, service_capability

Revision ID: 0001
Revises:
Create Date: 2026-06-15
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tef_node",
        sa.Column("code", sa.Text, primary_key=True),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
    )

    op.create_table(
        "capability",
        sa.Column("code", sa.Text, primary_key=True),
        sa.Column("label", sa.Text, nullable=False),
    )

    # Service table: search_tsv is a GENERATED ALWAYS AS STORED column and
    # must be added via raw DDL — SQLAlchemy's create_table does not emit
    # GENERATED ALWAYS AS syntax on its own for this dialect version.
    op.execute("""
        CREATE TABLE service (
            id              BIGINT PRIMARY KEY,
            title           TEXT NOT NULL,
            owner           TEXT,
            node_code       TEXT REFERENCES tef_node(code),
            description     TEXT NOT NULL,
            source_url      TEXT,
            is_published    BOOLEAN NOT NULL DEFAULT TRUE,
            ingested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            search_tsv      TSVECTOR
                GENERATED ALWAYS AS (
                    setweight(to_tsvector('english', coalesce(title,'')), 'A') ||
                    setweight(to_tsvector('english', coalesce(description,'')), 'B')
                ) STORED
        )
    """)

    op.create_index("service_search_idx", "service", ["search_tsv"], postgresql_using="gin")
    op.create_index("service_node_idx", "service", ["node_code"])

    op.create_table(
        "service_capability",
        sa.Column(
            "service_id",
            sa.BigInteger,
            sa.ForeignKey("service.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "capability_code",
            sa.Text,
            sa.ForeignKey("capability.code"),
            primary_key=True,
        ),
    )


def downgrade() -> None:
    op.drop_table("service_capability")
    op.drop_index("service_search_idx", table_name="service")
    op.drop_index("service_node_idx", table_name="service")
    op.drop_table("service")
    op.drop_table("capability")
    op.drop_table("tef_node")
