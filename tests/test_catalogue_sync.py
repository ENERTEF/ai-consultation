"""Catalogue sync: saved enertef.eu service pages -> services.json rows (no DB, no network).

The fixture mimics the Drupal markup of a real service page with made-up content.
"""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

from app.catalogue_sync import CAPABILITY_LABELS, SyncError, build_catalogue, dump, parse_service_page
from app.profiling import KNOWN_CAPABILITY_CODES

URL = "https://enertef.eu/service/details/7"


def _page(
    *,
    sid: int = 7,
    description: str = "<p>First paragraph.</p>\n<p>Second   paragraph.</p>",
    tef: list[str] | None = None,
    end_user: str | None = "ACME",
    caps: list[str] | None = None,
) -> str:
    tef = ["TEF H2"] if tef is None else tef
    caps = ["Predictive &amp; Prescriptive Analytics", "User Interface &amp; Visualization"] if caps is None else caps

    def field(name: str, items: list[str]) -> str:
        inner = "".join(f'<div class="field__item">{i}</div>' for i in items)
        return f'<div class="field field--name-{name}"><div class="field__label">L</div>{inner}</div>'

    end_user_html = field("field-service-end-user", [end_user]) if end_user else ""
    return f"""<html><body><article data-history-node-id="{sid}">
      <h1><span class="field field--name-title">Example Forecasting &amp; Planning</span></h1>
      {field("field-service-description", [description]) if description else ""}
      <div class="service-accordion-field field--name-field-service-kpis">
        <details name="service-{sid}"><summary><span>KPIs</span></summary>
        <div class="field__item">MAE<br>RMSE</div></details>
      </div>
      {field("field-service-tef", tef)}
      {end_user_html}
      <div class="field field--name-field-service-core-capabilities"><div class="field__label">Core</div>
        <div class="field__items">{"".join(f'<div class="field__item">{c}</div>' for c in caps)}</div>
      </div>
      <div class="clearfix field field--name-body field__item"><p>Coming Soon!</p></div>
    </article></body></html>"""


def test_parse_copies_fields_verbatim() -> None:
    assert parse_service_page(_page(), URL) == {
        "id": 7,
        "title": "Example Forecasting & Planning",
        "owner": "ACME",
        "node_code": "H2",
        "description": "First paragraph.\n\nSecond paragraph.",
        "source_url": URL,
        "capability_codes": ["PREDICTIVE_PRESCRIPTIVE", "UI_VISUALIZATION"],
        "kpis": ["MAE\nRMSE"],
        "data_provided": [],
    }


def test_parse_without_owner_or_capabilities() -> None:
    row = parse_service_page(_page(end_user=None, caps=[]), URL)
    assert "owner" not in row
    assert row["capability_codes"] == []


@pytest.mark.parametrize(
    ("page", "url", "message"),
    [
        (_page(), "https://enertef.eu/service/ai-forecasting", "source_url"),
        (_page(sid=8), URL, "page is for service [8], manifest says 7"),
        (_page().replace("data-history-node-id", "data-x"), URL, "page is for service [], manifest says 7"),
        (_page(tef=["TEF Moon"]), URL, "unknown node label 'TEF Moon'"),
        (_page(tef=["H2"]), URL, "unknown node label 'H2'"),
        (_page(tef=["TEF H2", "TEF DSO"]), URL, "has 2 values"),
        (_page(tef=[]), URL, "'field-service-tef' is missing"),
        (_page(caps=["Telepathy"]), URL, "unknown capability labels ['Telepathy']"),
        (_page(description=""), URL, "'field-service-description' is missing"),
    ],
)
def test_parse_fails_closed(page: str, url: str, message: str) -> None:
    with pytest.raises(SyncError, match=message.replace("[", r"\[").replace("]", r"\]")):
        parse_service_page(page, url)


def _corpus(tmp_path: Path, rows: list[list[str]], files: dict[str, str]) -> Path:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    with (tmp_path / "sources.csv").open("w", newline="") as fh:
        csv.writer(fh).writerows([["path", "source_url", "kind", "services"], *rows])
    return tmp_path


def test_build_catalogue_reads_manifest(tmp_path: Path) -> None:
    corpus = _corpus(
        tmp_path,
        [
            ["enertef.eu/service-7.html", URL, "service_page", ""],
            ["enertef.eu/service-9.html", "https://enertef.eu/service/details/9", "service_page", ""],
            ["deliverables/D1.pdf", "https://example.eu/D1.pdf", "deliverable", "7"],
        ],
        {
            "enertef.eu/service-7.html": _page(),
            "enertef.eu/service-9.html": _page(sid=9, tef=["TEF DSO"]),
            "deliverables/D1.pdf": "not parsed here",
        },
    )
    assert [s["id"] for s in build_catalogue(corpus)] == [9, 7]


def test_build_catalogue_reports_every_problem(tmp_path: Path) -> None:
    corpus = _corpus(
        tmp_path,
        [
            ["enertef.eu/service-7.html", URL, "service_page", ""],
            ["enertef.eu/missing.html", "https://enertef.eu/service/details/9", "service_page", ""],
            ["enertef.eu/dup.html", URL, "service_page", ""],
        ],
        {
            "enertef.eu/service-7.html": _page(),
            "enertef.eu/dup.html": _page(),
            "enertef.eu/stray.html": _page(),
        },
    )
    with pytest.raises(SyncError) as exc_info:
        build_catalogue(corpus)
    message = str(exc_info.value)
    assert "enertef.eu/stray.html: file not listed in sources.csv" in message
    assert "enertef.eu/missing.html: listed in sources.csv but missing" in message


def test_build_catalogue_rejects_duplicate_ids(tmp_path: Path) -> None:
    corpus = _corpus(
        tmp_path,
        [["a.html", URL, "service_page", ""], ["b.html", URL, "service_page", ""]],
        {"a.html": _page(), "b.html": _page()},
    )
    with pytest.raises(SyncError, match="duplicate id"):
        build_catalogue(corpus)


def test_build_catalogue_requires_manifest_columns(tmp_path: Path) -> None:
    (tmp_path / "sources.csv").write_text("path,url\n")
    with pytest.raises(SyncError, match="columns must be"):
        build_catalogue(tmp_path)


def test_dump_matches_seed_layout() -> None:
    seed = Path(__file__).parent / "fixtures" / "services.json"
    rows = json.loads(seed.read_text())
    assert json.loads(dump(rows)) == rows
    assert '"capability_codes": ["' in dump(rows)


def test_capability_labels_match_vocabulary_migration() -> None:
    path = next((Path(__file__).parent.parent / "alembic" / "versions").glob("0002_*.py"))
    spec = importlib.util.spec_from_file_location("vocab_migration", path)
    assert spec
    assert spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    assert set(CAPABILITY_LABELS.values()) == KNOWN_CAPABILITY_CODES
    for code, label in migration.CAPABILITIES:
        assert CAPABILITY_LABELS[label] == code
