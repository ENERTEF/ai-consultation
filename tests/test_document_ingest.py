"""Document ingest: chunking and extraction (no DB), and a whole run against PostgreSQL."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.document_ingest import (
    MAX_CHUNK_CHARS,
    Chunk,
    IngestError,
    _covers,
    _links,
    approve,
    html_text,
    markdown_chunks,
    notebook_markdown,
    run,
)
from app.ingest import run as ingest_run

DATABASE_URL = os.getenv("DATABASE_URL")
SEED_FILE = Path(__file__).parent / "fixtures" / "services.json"
SHA = "a" * 40
README = "github.com/ENERTEF/wave/README.md"

# ---------------------------------------------------------------------------
# Chunking and extraction
# ---------------------------------------------------------------------------


def test_markdown_chunks_follow_headings() -> None:
    text = (
        "intro line\n# Wave service\n## Inputs\nbuoy data\n```\n# not a heading\n```\n"
        "## Results\nMAE 3 %\n## Results\nagain\n"
    )
    chunks = markdown_chunks(text)
    assert [(c.heading_path, c.anchor) for c in chunks] == [
        (None, None),  # "# Wave service" alone is no chunk; its subsections carry it
        ("Wave service > Inputs", "#inputs"),
        ("Wave service > Results", "#results"),
        ("Wave service > Results", "#results-1"),
    ]
    assert "# not a heading" in chunks[1].text  # a code fence is not split
    assert chunks[2].text == "## Results\nMAE 3 %"  # verbatim, heading line included


def test_long_sections_are_split_under_the_limit() -> None:
    text = "# Big\n" + "\n\n".join("word " * 100 for _ in range(30)) + "\n" + "x" * (MAX_CHUNK_CHARS * 2)
    chunks = markdown_chunks(text)
    assert len(chunks) > 3
    assert all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks)
    assert all(c.heading_path == "Big" for c in chunks)


def test_notebook_keeps_markdown_and_text_outputs_only() -> None:
    nb = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Validation\n", "External data."]},
            {
                "cell_type": "code",
                "source": ["secret_code()"],
                "outputs": [
                    {"output_type": "stream", "text": ["MAE: 0.12\n"]},
                    {"output_type": "display_data", "data": {"image/png": "iVBOR", "text/plain": ["<Figure>"]}},
                ],
            },
        ]
    }
    text = notebook_markdown(json.dumps(nb).encode())
    assert "External data." in text
    assert "MAE: 0.12" in text
    assert "secret_code" not in text
    assert "iVBOR" not in text


def test_html_text() -> None:
    assert html_text("<p>One <b>two</b></p><p>Three<br>four</p>") == "One two\n\nThree\nfour"


def test_section_links_cover_their_subsections() -> None:
    assert _links({"services": "94#§5.1;163; 62#§6.1"}) == [(62, "§6.1"), (94, "§5.1"), (163, None)]
    with pytest.raises(IngestError, match="ID or ID#section"):
        _links({"services": "§6.1"})
    assert _covers("§6.1", Chunk("6 TEF DSO > 6.1 AI State Estimation", "§6.1.2", "x"))
    assert not _covers("§6.1", Chunk("6 TEF DSO > 6.10 Other", "§6.10", "x"))  # a prefix of digits is not a subsection
    assert _covers("inputs", Chunk("Wave > Inputs", "#inputs", "x"))
    assert _covers(None, Chunk(None, None, "x"))


# ---------------------------------------------------------------------------
# A whole run (PostgreSQL)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db_engine() -> Iterator[sa.Engine]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping document ingest integration tests")
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(alembic_cfg, "head")
    ingest_run(SEED_FILE)
    engine = sa.create_engine(DATABASE_URL)
    yield engine
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM document"))
        conn.execute(sa.text("DELETE FROM service_capability"))
        conn.execute(sa.text("DELETE FROM service"))
    engine.dispose()
    command.downgrade(alembic_cfg, "base")


def _corpus(root: Path, extra_rows: str = "") -> Path:
    files = {
        README: "# Wave forecasting\nContact: someone@example.eu\n## Validation\nSee the notebook.\n",
        "github.com/ENERTEF/wave/eval.ipynb": json.dumps(
            {"cells": [{"cell_type": "markdown", "source": ["# External validation\nMAE 0.12"]}]}
        ),
        "zenodo.org/1/record.json": json.dumps(
            {"revision": 4, "metadata": {"title": "Buoy data", "description": "<p>Hourly buoy readings.</p>"}}
        ),
        "deliverables/D5.3.docx": "not read yet",
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    (root / "sources.csv").write_text(
        "path,source_url,kind,services,found_in\n"
        f"{README},https://github.com/ENERTEF/wave/blob/{SHA}/README.md,readme,9012,\n"
        f"github.com/ENERTEF/wave/eval.ipynb,https://github.com/ENERTEF/wave/blob/{SHA}/eval.ipynb,repo_file,9012,{README}\n"
        f"zenodo.org/1/record.json,https://zenodo.org/records/1,zenodo_record,9012,{README}\n"
        "deliverables/D5.3.docx,https://example.eu/D5.3,deliverable,9011,\n" + extra_rows
    )
    return root


def _documents(engine: sa.Engine) -> dict[str, tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text("""
                SELECT d.path, d.is_published, d.source_revision,
                       (SELECT COUNT(*) FROM document_chunk c WHERE c.document_id = d.id) AS chunks,
                       (SELECT array_agg(ds.origin || ':' || ds.service_id) FROM document_service ds
                        WHERE ds.document_id = d.id) AS links,
                       (SELECT array_agg(f.path) FROM document_found_in fi JOIN document f ON f.id = fi.found_in_id
                        WHERE fi.document_id = d.id) AS found_in
                FROM document d
            """)
        ).fetchall()
    return {r.path: (r.is_published, r.source_revision, r.chunks, r.links, r.found_in) for r in rows}


def test_ingest_writes_unpublished_then_publishes(db_engine: sa.Engine, tmp_path: Path) -> None:
    corpus = _corpus(tmp_path, "github.com/ENERTEF/wave/x.md,https://example.eu/x,repo_file,424242,\n")
    (corpus / "github.com/ENERTEF/wave/x.md").write_text("# X")

    diff = run(corpus, db_engine)

    assert len(diff["new"]) == 3
    assert diff["skipped"] == []
    assert sorted(diff["failed"]) == [
        "deliverables/D5.3.docx: File is not a zip file",  # read as DOCX now; this one is plain text
        "github.com/ENERTEF/wave/x.md: unknown service id(s) [424242]",
    ]
    assert diff["personal data?"] == [f"{README}: 1 e-mail address(es)"]
    docs = _documents(db_engine)
    assert docs[README] == (False, SHA, 2, ["service_page:9012"], None)
    assert docs["github.com/ENERTEF/wave/eval.ipynb"] == (False, SHA, 1, ["readme_link:9012"], [README])
    assert docs["zenodo.org/1/record.json"][:2] == (False, "4")

    assert run(corpus, db_engine)["new"] == []  # nothing changed: nothing rewritten
    published, stale = approve(corpus, db_engine)
    assert len(published) == 3
    assert stale == []
    assert all(d[0] for d in _documents(db_engine).values())

    # a changed file goes back to review; a removed row unpublishes its document
    (corpus / README).write_text("# Wave forecasting v2\nNew results.\n")
    lines = (corpus / "sources.csv").read_text().splitlines()
    (corpus / "sources.csv").write_text("\n".join(line for line in lines if "zenodo" not in line) + "\n")
    diff = run(corpus, db_engine)
    assert [c.split()[0] for c in diff["changed"]] == [README]
    assert diff["removed"] == ["zenodo.org/1/record.json"]
    docs = _documents(db_engine)
    assert docs[README][0] is False
    assert docs["zenodo.org/1/record.json"][0] is False
    assert docs["github.com/ENERTEF/wave/eval.ipynb"][0] is True

    (corpus / README).write_text("# Edited after the review\nMore.\n")
    published, stale = approve(corpus, db_engine)
    assert stale == [README]  # not what was reviewed: stays unpublished
    assert published == []

    run(corpus, db_engine)  # the edit is reviewed, then its manifest row changes before publishing
    sources = corpus / "sources.csv"
    sources.write_text(sources.read_text().replace(f"blob/{SHA}/README.md", "blob/main/README.md"))
    assert approve(corpus, db_engine) == ([], [README])
