"""README of the service's GitHub repository.

The README of the repository a service's enertef.eu page links to, verbatim,
when the repository is in the ENERTEF GitHub organisation (the project
partners' repositories), with its URL pinned to the commit it was read at.
Read whole by the agent's get_readme tool; not searched, not used for ranking.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-02
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE service
            ADD COLUMN readme     TEXT,
            ADD COLUMN readme_url TEXT
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE service
            DROP COLUMN readme_url,
            DROP COLUMN readme
    """)
