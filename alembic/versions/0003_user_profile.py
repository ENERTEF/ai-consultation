"""Durable user profile table for authenticated (Keycloak) users.

Adds node_hint and capability_hints beyond the base data-model.md spec
to allow the chat endpoint to seed initial UserContext from stored profile.

Revision ID: 0003
Revises: 0002
Create Date: 2026-06-16
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_profile",
        sa.Column("sub", sa.Text, primary_key=True),
        sa.Column("user_type", sa.Text, nullable=True),
        sa.Column(
            "node_hint",
            sa.Text,
            sa.ForeignKey("tef_node.code"),
            nullable=True,
        ),
        sa.Column(
            "capability_hints",
            sa.ARRAY(sa.Text),
            nullable=True,
            server_default="{}",
        ),
        sa.Column(
            "domain_tags",
            sa.ARRAY(sa.Text),
            nullable=True,
            server_default="{}",
        ),
        sa.Column(
            "skills",
            sa.ARRAY(sa.Text),
            nullable=True,
            server_default="{}",
        ),
        sa.Column("strategic_goals", sa.Text, nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("consent_version", sa.Text, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_profile")
