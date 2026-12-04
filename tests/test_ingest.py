"""Integration tests for catalogue ingestion.

Requires DATABASE_URL. Skipped otherwise (CI runs against postgres:16).
Each test class gets a fresh schema via module-scoped setup/teardown.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.ingest import _validate
from app.ingest import run as ingest_run

DATABASE_URL = os.getenv("DATABASE_URL")
SEED_FILE = Path(__file__).parent / "fixtures" / "services.json"


@pytest.fixture(scope="module")
def db_engine() -> Iterator[sa.Engine]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping ingest integration tests")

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


def _clear_services(conn: sa.Connection) -> None:
    conn.execute(sa.text("DELETE FROM service_capability"))
    conn.execute(sa.text("DELETE FROM service"))
    conn.commit()


# ---------------------------------------------------------------------------
# Seed-file guard tests (no DB required — pure JSON validation)
# ---------------------------------------------------------------------------


def _seed_rows() -> list[dict]:
    return json.loads(SEED_FILE.read_text())


def test_starter_seed_nodes_valid() -> None:
    """Every node_code in data/services.json must be a real seeded node code."""
    valid = {"DSO", "EV", "RES", "TSO", "BUILD", "H2", "IND", "DHN"}
    rows = _seed_rows()
    bad = [(r["id"], r["node_code"]) for r in rows if r.get("node_code") not in valid]
    assert bad == [], f"Unknown node codes in seed file: {bad}"


def test_starter_seed_capabilities_valid() -> None:
    """Every capability_code in data/services.json must be a real seeded code."""
    valid = {
        "MONITORING_ANOMALY",
        "PREDICTIVE_PRESCRIPTIVE",
        "OPTIMIZATION_DECISION",
        "AUTOMATION_CONTROL",
        "DATA_INTEGRATION",
        "REGULATORY_COMPLIANCE",
        "UI_VISUALIZATION",
    }
    rows = _seed_rows()
    bad = [(r["id"], cap) for r in rows for cap in r.get("capability_codes", []) if cap not in valid]
    assert bad == [], f"Unknown capability codes in seed file: {bad}"


# ---------------------------------------------------------------------------
# Row validation (no DB required)
# ---------------------------------------------------------------------------

NODES = {"DSO", "H2"}
CAPS = {"MONITORING_ANOMALY", "PREDICTIVE_PRESCRIPTIVE"}


def _row(**overrides: object) -> dict:
    row = {
        "id": 7,
        "title": "A service",
        "owner": "ACME",
        "node_code": "DSO",
        "description": "What it does.",
        "source_url": "https://enertef.eu/service/details/7",
        "capability_codes": ["MONITORING_ANOMALY"],
    }
    row.update(overrides)
    return {k: v for k, v in row.items() if v is not ...}


def test_validate_accepts_valid_row_and_the_seed_file() -> None:
    readme = {"readme": "# Text", "readme_url": f"https://github.com/ENERTEF/repo/blob/{'a' * 40}/README.md"}
    _validate([_row(**readme), _row(id=8, source_url="https://enertef.eu/service/details/8")], NODES, CAPS)
    all_nodes = {r["node_code"] for r in _seed_rows()}
    all_caps = {c for r in _seed_rows() for c in r["capability_codes"]}
    _validate(_seed_rows(), all_nodes, all_caps)


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([_row(capabilty_codes=["MONITORING_ANOMALY"])], "unknown fields ['capabilty_codes']"),
        ([_row(source_url=...)], "missing required fields ['source_url']"),
        ([_row(source_url=None)], "source_url must be 'https://enertef.eu/service/details/7'"),
        ([_row(source_url="https://enertef.eu/service/details/8")], "source_url must be"),
        ([_row(id="7")], "id must be a positive integer"),
        ([_row(title="  ")], "title must be non-empty text"),
        ([_row(description="")], "description must be non-empty text"),
        ([_row(owner="")], "owner must be non-empty text or absent"),
        ([_row(node_code=["DSO"])], "unknown node_code"),
        ([_row(capability_codes="MONITORING_ANOMALY")], "capability_codes must be a list"),
        ([_row(capability_codes=["MONITORING_ANOMALY"] * 2)], "duplicate capability_codes"),
        ([_row(), _row(title="Again")], "Row 1 (id=7): duplicate id"),
        (["not an object"], "must be a JSON object"),
        ([_row(readme="# Text")], "readme and readme_url go together"),
        (
            [_row(readme="# Text", readme_url="https://github.com/someone/repo/blob/main/README.md")],
            "readme_url must be a commit-pinned ENERTEF README link",
        ),
    ],
)
def test_validate_rejects(rows: list, message: str) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _validate(rows, NODES, CAPS)
    assert message in str(exc_info.value)


# ---------------------------------------------------------------------------
# DB integration tests
# ---------------------------------------------------------------------------


def test_ingest_loads_starter(db_engine: sa.Engine) -> None:
    with db_engine.connect() as conn:
        _clear_services(conn)

    seed_rows = _seed_rows()
    expected_links = sum(len(r.get("capability_codes", [])) for r in seed_rows)

    services, links, _, _ = ingest_run(SEED_FILE)

    assert services == len(seed_rows)
    assert links == expected_links

    with db_engine.connect() as conn:
        db_services = conn.execute(sa.text("SELECT COUNT(*) FROM service")).scalar()
        db_links = conn.execute(sa.text("SELECT COUNT(*) FROM service_capability")).scalar()

    assert db_services == len(seed_rows)
    assert db_links == expected_links


def test_ingest_is_idempotent(db_engine: sa.Engine) -> None:
    """Running the loader twice must produce the same counts — no duplicates."""
    with db_engine.connect() as conn:
        _clear_services(conn)

    ingest_run(SEED_FILE)
    ingest_run(SEED_FILE)

    with db_engine.connect() as conn:
        db_services = conn.execute(sa.text("SELECT COUNT(*) FROM service")).scalar()
        db_links = conn.execute(sa.text("SELECT COUNT(*) FROM service_capability")).scalar()

    seed_rows = _seed_rows()
    expected_links = sum(len(r.get("capability_codes", [])) for r in seed_rows)
    assert db_services == len(seed_rows)
    assert db_links == expected_links


def test_ingest_fails_closed_unknown_node(db_engine: sa.Engine) -> None:
    """A single bad node_code must abort the load; nothing may be written."""
    with db_engine.connect() as conn:
        _clear_services(conn)

    bad_data = [
        {
            "id": 9001,
            "title": "Bad Node Service",
            "owner": "TEST",
            "node_code": "NONEXISTENT_NODE",
            "description": "This row has an invalid node_code.",
            "source_url": "https://enertef.eu/service/details/9001",
            "capability_codes": ["MONITORING_ANOMALY"],
        }
    ]
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as fh:
        json.dump(bad_data, fh)
        bad_path = Path(fh.name)

    with pytest.raises(SystemExit) as exc_info:
        ingest_run(bad_path)

    assert "NONEXISTENT_NODE" in str(exc_info.value)

    with db_engine.connect() as conn:
        count = conn.execute(sa.text("SELECT COUNT(*) FROM service")).scalar()
    assert count == 0, "Load must have written nothing on validation failure"

    bad_path.unlink()


def test_ingest_fails_closed_unknown_capability(db_engine: sa.Engine) -> None:
    """A single bad capability_code must abort the load; nothing may be written."""
    with db_engine.connect() as conn:
        _clear_services(conn)

    bad_data = [
        {
            "id": 9002,
            "title": "Bad Cap Service",
            "owner": "TEST",
            "node_code": "DSO",
            "description": "This row has an invalid capability_code.",
            "source_url": "https://enertef.eu/service/details/9002",
            "capability_codes": ["NONEXISTENT_CAP"],
        }
    ]
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as fh:
        json.dump(bad_data, fh)
        bad_path = Path(fh.name)

    with pytest.raises(SystemExit) as exc_info:
        ingest_run(bad_path)

    assert "NONEXISTENT_CAP" in str(exc_info.value)

    with db_engine.connect() as conn:
        count = conn.execute(sa.text("SELECT COUNT(*) FROM service")).scalar()
    assert count == 0, "Load must have written nothing on validation failure"

    bad_path.unlink()


def test_ingest_unpublishes_removed_and_republishes_returning(db_engine: sa.Engine) -> None:
    """A service dropped from the seed is unpublished, not deleted; re-adding it publishes it again."""
    rows = _seed_rows()
    removed_id = rows[0]["id"]
    ingest_run(SEED_FILE)

    with tempfile.TemporaryDirectory() as tmp:
        partial = Path(tmp) / "partial.json"
        partial.write_text(json.dumps(rows[1:]))
        _, _, unpublished, _ = ingest_run(partial)

    assert unpublished == [removed_id]
    with db_engine.connect() as conn:
        published = conn.execute(
            sa.text("SELECT is_published FROM service WHERE id = :id"), {"id": removed_id}
        ).scalar()
    assert published is False

    _, _, unpublished, _ = ingest_run(SEED_FILE)
    assert unpublished == []
    with db_engine.connect() as conn:
        published = conn.execute(
            sa.text("SELECT is_published FROM service WHERE id = :id"), {"id": removed_id}
        ).scalar()
    assert published is True


def test_ingest_refuses_empty_seed(db_engine: sa.Engine) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        empty = Path(tmp) / "empty.json"
        empty.write_text("[]")
        with pytest.raises(SystemExit, match="empty"):
            ingest_run(empty)


def test_ingest_stores_embeddings_when_enabled(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import embeddings
    from app.config import settings

    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1")
    monkeypatch.setattr(embeddings, "embed_documents", lambda docs: [[1.0] + [0.0] * 767 for _ in docs])
    try:
        *_, embedded = ingest_run(SEED_FILE)
        assert embedded == len(_seed_rows())
        with db_engine.connect() as conn:
            missing = conn.execute(sa.text("SELECT COUNT(*) FROM service WHERE embedding IS NULL")).scalar()
        assert missing == 0
    finally:
        monkeypatch.setattr(settings, "embedding_base_url", "")
        ingest_run(SEED_FILE)


def test_ingest_survives_embedding_failure(db_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """A down embedding service must not block the catalogue load; vectors are cleared, not left stale."""
    from app import embeddings
    from app.config import settings

    def broken(docs: list) -> list:
        raise ConnectionError("embed service down")

    monkeypatch.setattr(settings, "embedding_base_url", "http://embed.test/v1")
    monkeypatch.setattr(embeddings, "embed_documents", broken)

    services, _, _, embedded = ingest_run(SEED_FILE)

    assert services == len(_seed_rows())
    assert embedded == 0
    with db_engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM service WHERE embedding IS NOT NULL")).scalar() == 0


def test_search_tsv_populated_after_ingest(db_engine: sa.Engine) -> None:
    """After ingestion, search_tsv must be non-null (DB-generated column works)."""
    with db_engine.connect() as conn:
        _clear_services(conn)

    ingest_run(SEED_FILE)

    with db_engine.connect() as conn:
        rows = conn.execute(sa.text("SELECT id, search_tsv FROM service")).fetchall()

    assert len(rows) > 0
    null_tsv = [r[0] for r in rows if r[1] is None]
    assert null_tsv == [], f"Service ids with null search_tsv: {null_tsv}"
