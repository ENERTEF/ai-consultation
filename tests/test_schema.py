"""Integration tests: migrations apply cleanly and vocabularies are seeded.

Requires DATABASE_URL to be set. Skipped otherwise.
Run in CI against a real PostgreSQL instance.
"""

import os
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command

DATABASE_URL = os.getenv("DATABASE_URL")


@pytest.fixture(scope="module")
def db_engine() -> Iterator[sa.Engine]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping schema integration tests")

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL)

    command.upgrade(alembic_cfg, "head")

    engine = sa.create_engine(DATABASE_URL)
    yield engine

    # Clear FK-dependent catalogue data before the schema downgrade so that
    # 0002's vocab DELETE does not hit service_node_code_fkey.
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM service_capability"))
        conn.execute(sa.text("DELETE FROM service"))
    engine.dispose()

    command.downgrade(alembic_cfg, "base")


def test_tef_node_count(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        count = conn.execute(sa.text("SELECT COUNT(*) FROM tef_node")).scalar()
    assert count == 8


def test_tef_node_codes(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        codes = {r[0] for r in conn.execute(sa.text("SELECT code FROM tef_node"))}
    assert codes == {"DSO", "EV", "RES", "TSO", "BUILD", "IND", "H2", "DHN"}


def test_tef_node_kinds(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        rows = dict(conn.execute(sa.text("SELECT code, kind FROM tef_node")).fetchall())
    nodes = {code for code, kind in rows.items() if kind == "node"}
    satellites = {code for code, kind in rows.items() if kind == "satellite"}
    assert nodes == {"RES", "EV", "TSO", "DSO", "BUILD"}
    assert satellites == {"H2", "IND", "DHN"}


def test_capability_count(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        count = conn.execute(sa.text("SELECT COUNT(*) FROM capability")).scalar()
    assert count == 7


def test_capability_codes(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        codes = {r[0] for r in conn.execute(sa.text("SELECT code FROM capability"))}
    assert codes == {
        "MONITORING_ANOMALY",
        "PREDICTIVE_PRESCRIPTIVE",
        "OPTIMIZATION_DECISION",
        "AUTOMATION_CONTROL",
        "DATA_INTEGRATION",
        "REGULATORY_COMPLIANCE",
        "UI_VISUALIZATION",
    }


def test_capability_labels(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        labels = dict(conn.execute(sa.text("SELECT code, label FROM capability")).fetchall())
    assert labels["MONITORING_ANOMALY"] == "Monitoring & Anomaly Detection"
    assert labels["PREDICTIVE_PRESCRIPTIVE"] == "Predictive & Prescriptive Analytics"
    assert labels["OPTIMIZATION_DECISION"] == "Optimization & Decision Support"
    assert labels["AUTOMATION_CONTROL"] == "Automation & Control Systems"
    assert labels["DATA_INTEGRATION"] == "Data Integration & Interoperability"
    assert labels["REGULATORY_COMPLIANCE"] == "Regulatory Compliance & Auditing"
    assert labels["UI_VISUALIZATION"] == "UI & Visualization"


def test_service_table_exists(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        result = conn.execute(
            sa.text("SELECT 1 FROM information_schema.tables WHERE table_name = 'service'")
        ).fetchone()
    assert result is not None


def test_service_search_index_exists(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        result = conn.execute(
            sa.text("SELECT 1 FROM pg_indexes WHERE tablename = 'service' AND indexname = 'service_search_idx'")
        ).fetchone()
    assert result is not None


def test_search_tsv_is_generated(db_engine: sa.Engine) -> None:
    """Inserting a service row must auto-populate search_tsv without writing it."""
    with db_engine.connect() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO service (id, title, description) "
                "VALUES (1, 'Grid anomaly detector', 'Detects anomalies in grids')"
            )
        )
        conn.commit()
        tsv = conn.execute(sa.text("SELECT search_tsv FROM service WHERE id = 1")).scalar()
        conn.execute(sa.text("DELETE FROM service WHERE id = 1"))
        conn.commit()
    assert tsv is not None
    assert "anomal" in tsv  # stemmed token present


def test_service_capability_fk(db_engine: sa.Engine) -> None:
    """service_capability must reject an unknown capability code."""
    with db_engine.connect() as conn:
        conn.execute(sa.text("INSERT INTO service (id, title, description) VALUES (2, 'T', 'D')"))
        conn.commit()
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text("INSERT INTO service_capability VALUES (2, 'NONEXISTENT')"))
        conn.rollback()
        conn.execute(sa.text("DELETE FROM service WHERE id = 2"))
        conn.commit()


# ---------------------------------------------------------------------------
# Documents (migration 0009)
# ---------------------------------------------------------------------------

_DOC = (
    "INSERT INTO document (path, kind, title, source_url, content_sha256) "
    "VALUES (:path, 'deliverable', 'D5.3', 'https://example.eu/D5.3', 'sha') RETURNING id, is_published, "
    "dissemination_level"
)


def test_document_enters_unpublished_and_public_only(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        _, published, level = conn.execute(sa.text(_DOC), {"path": "deliverables/a.docx"}).one()
        assert (published, level) == (False, "PU")
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(
                sa.text(
                    "INSERT INTO document (path, kind, title, source_url, content_sha256, dissemination_level) "
                    "VALUES ('deliverables/b.docx', 'deliverable', 'D', 'https://example.eu/b', 'sha', 'SEN')"
                )
            )
        conn.rollback()


def test_document_links_and_chunks(db_engine: sa.Engine) -> None:
    """Service links need a known origin; deleting a document removes its links and chunks."""
    with db_engine.connect() as conn:
        conn.execute(sa.text("INSERT INTO service (id, title, description) VALUES (3, 'T', 'D')"))
        doc = conn.execute(sa.text(_DOC), {"path": "deliverables/c.docx"}).one().id
        readme = conn.execute(sa.text(_DOC), {"path": "github.com/ENERTEF/x/README.md"}).one().id
        conn.execute(
            sa.text(
                "INSERT INTO document_service (document_id, service_id, anchor, origin) VALUES (:d, 3, :a, 'manifest')"
            ),
            {"d": doc, "a": "#inputs"},
        )
        conn.execute(sa.text("INSERT INTO document_found_in VALUES (:d, :r)"), {"d": doc, "r": readme})
        conn.execute(
            sa.text(
                "INSERT INTO document_chunk (document_id, ordinal, text) VALUES (:d, 0, 'Wave buoys forecasting')"
            ),
            {"d": doc},
        )
        tsv = conn.execute(
            sa.text("SELECT search_tsv FROM document_chunk WHERE document_id = :d"), {"d": doc}
        ).scalar()
        assert "forecast" in tsv
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(
                sa.text("INSERT INTO document_service (document_id, service_id, origin) VALUES (:d, 3, 'llm')"),
                {"d": doc},
            )
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(sa.text("INSERT INTO document_found_in VALUES (:d, :d)"), {"d": doc})

        conn.execute(sa.text("DELETE FROM document WHERE id = :d"), {"d": doc})
        left = conn.execute(
            sa.text(
                "SELECT (SELECT COUNT(*) FROM document_service) + (SELECT COUNT(*) FROM document_chunk) "
                "+ (SELECT COUNT(*) FROM document_found_in)"
            )
        ).scalar()
        assert left == 0
        conn.rollback()
