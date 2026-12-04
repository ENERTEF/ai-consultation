"""Seed controlled vocabularies: tef_node (8 rows) and capability (7 rows)

Revision ID: 0002
Revises: 0001
Create Date: 2026-06-15
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TEF_NODES = [
    # nodes (5) — source: enertef.eu/nodes-satellites
    ("DSO", "TEF DSO Node", "node"),
    ("TSO", "TEF TSO Node", "node"),
    ("EV", "TEF EV Node", "node"),
    ("RES", "TEF RES Node", "node"),
    ("BUILD", "TEF Building Node", "node"),
    # satellites (3)
    ("H2", "TEF Hydrogen Node", "satellite"),
    ("IND", "TEF Industry Node", "satellite"),
    ("DHN", "TEF District Heating & Cooling Node", "satellite"),
]

CAPABILITIES = [
    # labels match enertef.eu/services-catalogue filter list exactly
    ("MONITORING_ANOMALY", "Monitoring & Anomaly Detection"),
    ("PREDICTIVE_PRESCRIPTIVE", "Predictive & Prescriptive Analytics"),
    ("OPTIMIZATION_DECISION", "Optimization & Decision Support"),
    ("AUTOMATION_CONTROL", "Automation & Control Systems"),
    ("DATA_INTEGRATION", "Data Integration & Interoperability"),
    ("REGULATORY_COMPLIANCE", "Regulatory Compliance & Auditing"),
    ("UI_VISUALIZATION", "UI & Visualization"),
]


def upgrade() -> None:
    tef_node = sa.table(
        "tef_node",
        sa.column("code", sa.Text),
        sa.column("label", sa.Text),
        sa.column("kind", sa.Text),
    )
    op.bulk_insert(
        tef_node,
        [{"code": code, "label": label, "kind": kind} for code, label, kind in TEF_NODES],
    )

    capability = sa.table(
        "capability",
        sa.column("code", sa.Text),
        sa.column("label", sa.Text),
    )
    op.bulk_insert(
        capability,
        [{"code": code, "label": label} for code, label in CAPABILITIES],
    )


def downgrade() -> None:
    op.execute("DELETE FROM tef_node WHERE code IN ({})".format(", ".join(f"'{c}'" for c, _, __ in TEF_NODES)))
    op.execute("DELETE FROM capability WHERE code IN ({})".format(", ".join(f"'{c}'" for c, _ in CAPABILITIES)))
