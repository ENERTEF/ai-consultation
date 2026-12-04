"""Extra service fields copied from the enertef.eu service page.

Business Need, Key Performance Indicators, Data Provided and the GitHub
link, all optional and verbatim (catalogue provenance). Shown on result cards
and returned by the agent's get_service tool; not used for ranking.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE service
            ADD COLUMN business_need  TEXT,
            ADD COLUMN kpis           TEXT[] NOT NULL DEFAULT '{}',
            ADD COLUMN data_provided  TEXT[] NOT NULL DEFAULT '{}',
            ADD COLUMN repository_url TEXT
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE service
            DROP COLUMN repository_url,
            DROP COLUMN data_provided,
            DROP COLUMN kpis,
            DROP COLUMN business_need
    """)
