"""Read-only catalogue lookups: full service records, READMEs and a catalogue overview.

Used to fill result cards and by the agent's tools. Published services only
(retrieval's rule, invariant 3); everything returned is database content, so
titles, owners and links never come from model text.
"""

from __future__ import annotations

import sqlalchemy as sa

from app.sync_db import get_sync_engine

_SERVICE_SQL = sa.text("""
    SELECT s.id, s.title, s.owner, s.node_code, s.description, s.source_url,
           s.business_need, s.kpis, s.data_provided, s.repository_url, s.readme_url,
           COALESCE(array_agg(sc.capability_code ORDER BY sc.capability_code)
                    FILTER (WHERE sc.capability_code IS NOT NULL), '{}') AS capability_codes
    FROM service s
    LEFT JOIN service_capability sc ON sc.service_id = s.id
    WHERE s.is_published AND s.id = ANY(:ids)
    GROUP BY s.id
""")


def get_services(ids: list[int]) -> dict[int, dict]:
    """Full published service records keyed by id; unknown or unpublished ids are absent."""
    if not ids:
        return {}
    with get_sync_engine().connect() as conn:
        return {row.id: dict(row._mapping) for row in conn.execute(_SERVICE_SQL, {"ids": list(ids)})}


def get_readme(sid: int) -> dict | None:
    """The published service's README (title, readme, readme_url), or None when it has none."""
    with get_sync_engine().connect() as conn:
        row = conn.execute(
            sa.text("SELECT title, readme, readme_url FROM service WHERE is_published AND id = :id"),
            {"id": sid},
        ).fetchone()
    return dict(row._mapping) if row is not None and row.readme else None


def overview() -> dict:
    """What the catalogue holds: service count, nodes and capability types with service counts."""
    with get_sync_engine().connect() as conn:
        services = conn.execute(sa.text("SELECT count(*) FROM service WHERE is_published")).scalar_one()
        nodes = conn.execute(
            sa.text("""
                SELECT n.code, n.label, n.kind, count(s.id) AS services
                FROM tef_node n LEFT JOIN service s ON s.node_code = n.code AND s.is_published
                GROUP BY n.code, n.label, n.kind ORDER BY n.kind, n.code
            """)
        ).fetchall()
        capabilities = conn.execute(
            sa.text("""
                SELECT c.code, c.label, count(s.id) AS services
                FROM capability c
                LEFT JOIN service_capability sc ON sc.capability_code = c.code
                LEFT JOIN service s ON s.id = sc.service_id AND s.is_published
                GROUP BY c.code, c.label ORDER BY c.code
            """)
        ).fetchall()
    return {
        "services": services,
        "nodes": [dict(r._mapping) for r in nodes],
        "capabilities": [dict(r._mapping) for r in capabilities],
    }
