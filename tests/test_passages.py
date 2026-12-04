"""Passage retrieval (PostgreSQL): only approved documents, only sections linked to a published service."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.ingest import run as ingest_run
from app.retrieval import figure_image, retrieve_passages, service_figures

DATABASE_URL = os.getenv("DATABASE_URL")
SEED_FILE = Path(__file__).parent / "fixtures" / "services.json"


def _document(  # noqa: PLR0913, PLR0917
    conn: sa.Connection,
    path: str,
    published: bool,
    links: list[tuple[int, str | None]],
    chunks: list,
    figures: tuple = (),
) -> None:
    doc_id = conn.execute(
        sa.text("""
            INSERT INTO document (path, kind, title, source_url, content_sha256, is_published)
            VALUES (:p, 'deliverable', :p, :u, 'x', :pub) RETURNING id
        """),
        {"p": path, "u": f"https://example.eu/{path}", "pub": published},
    ).scalar_one()
    for sid, anchor in links:
        conn.execute(
            sa.text(
                "INSERT INTO document_service (document_id, service_id, anchor, origin) "
                "VALUES (:d, :s, :a, 'manifest')"
            ),
            {"d": doc_id, "s": sid, "a": anchor},
        )
    for n, (anchor, text) in enumerate(chunks):
        conn.execute(
            sa.text(
                "INSERT INTO document_chunk (document_id, ordinal, heading_path, anchor, text) "
                "VALUES (:d, :n, :a, :a, :t)"
            ),
            {"d": doc_id, "n": n, "a": anchor, "t": text},
        )
    for n, (anchor, caption, licence) in enumerate(figures):
        conn.execute(
            sa.text(
                "INSERT INTO document_figure (document_id, ordinal, anchor, label, caption, media_type, image, "
                "image_sha256, licence, licence_url) VALUES (:d, :n, :a, 'Figure 1', :c, 'image/png', :i, 'x', "
                ":lic, 'https://creativecommons.org/licenses/by/4.0/')"
            ),
            {"d": doc_id, "n": n, "a": anchor, "c": caption, "i": f"png {path} {n}".encode(), "lic": licence},
        )


@pytest.fixture(scope="module")
def corpus() -> Iterator[None]:
    if not DATABASE_URL:
        pytest.skip("DATABASE_URL not set — skipping passage retrieval tests")
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(alembic_cfg, "head")
    ingest_run(SEED_FILE)
    engine = sa.create_engine(DATABASE_URL)
    text = "Buoy wave height validation against the external dataset.\n\nFigure 1 - Buoy map"
    figures = (
        ("§4.1.2", "Figure 1 - Buoy map", "CC BY 4.0"),
        ("§5.1", "Figure 1 - Buoy map", "CC BY 4.0"),
        ("§4.1.2", "Figure 1 - Other", "CC BY 4.0"),
        ("§4.1.2", "Figure 1 - Buoy map", None),  # written before licences were read: not shown until reloaded
    )
    with engine.begin() as conn:
        _document(conn, "approved.md", True, [(9012, None)], [("#validation", text)])
        _document(
            conn,
            "unapproved.md",
            False,
            [(9012, None)],
            [("#validation", text)],
            (("#validation", "Figure 1 - Buoy map", "CC BY 4.0"),),
        )
        _document(conn, "unlinked.md", True, [], [(None, text)])
        _document(
            conn,
            "D5.9.docx",
            True,
            [(9011, "§4.1")],
            [("§4.1.2", text), ("§4.10", text), ("§5.1", text)],
            figures,
        )
    yield
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM document"))
        conn.execute(sa.text("DELETE FROM service_capability"))
        conn.execute(sa.text("DELETE FROM service"))
    engine.dispose()
    command.downgrade(alembic_cfg, "base")


def test_only_approved_linked_sections_are_returned(corpus: None) -> None:
    found = {(p.document_title, p.anchor): p.service_ids for p in retrieve_passages("wave height validation")}
    assert found == {
        ("approved.md", "#validation"): [9012],
        ("D5.9.docx", "§4.1.2"): [9011],  # §4.10 and §5.1 are not under the §4.1 link
    }


def test_service_filter_and_link(corpus: None) -> None:
    passages = retrieve_passages("wave height validation", service_ids=[9012])
    assert [(p.document_title, p.link) for p in passages] == [
        ("approved.md", "https://example.eu/approved.md#validation")  # a README heading anchor is part of the link
    ]
    assert retrieve_passages("wave height validation", service_ids=[9011])[0].link == "https://example.eu/D5.9.docx"
    assert retrieve_passages("") == []


def test_figures_come_with_their_passage_and_are_served_only_when_visible(corpus: None) -> None:
    [passage] = retrieve_passages("wave height validation", service_ids=[9011])
    # in the passage's section and its caption in the passage's text; "Figure 1 - Other" is not in the text
    assert [(f.caption, len(f.image_ids), f.licence) for f in passage.figures] == [
        ("Figure 1 - Buoy map", 1, "CC BY 4.0")
    ]
    assert figure_image(passage.figures[0].image_ids[0]) == ("image/png", b"png D5.9.docx 0")
    with sa.create_engine(DATABASE_URL).connect() as conn:  # type: ignore[arg-type]
        ids = dict(
            conn.execute(
                sa.text(
                    "SELECT d.path || f.anchor, f.id FROM document_figure f JOIN document d ON d.id = f.document_id"
                )
            ).fetchall()
        )
    assert figure_image(ids["D5.9.docx§5.1"]) is None  # §5.1 is not linked to a service
    assert figure_image(ids["unapproved.md#validation"]) is None  # its document is not approved
    assert figure_image(max(ids.values())) is None  # no licence
    assert figure_image(10**9) is None


def test_service_figures_only_from_linked_sections_of_approved_documents(corpus: None) -> None:
    [passage] = service_figures(9011)  # §5.1 is not under the §4.1 link; the unlicensed row is not shown
    assert (passage.anchor, [f.caption for f in passage.figures]) == ("§4.1.2", ["Figure 1 - Buoy map"])
    assert service_figures(9012) == []  # its only figure is in an unapproved document
