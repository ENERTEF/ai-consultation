"""Catalogue sync: regenerate data/services.json from saved enertef.eu service pages.

Usage:
    python -m app.catalogue_sync CORPUS_DIR                 # writes data/services.json
    python -m app.catalogue_sync CORPUS_DIR --out other.json

CORPUS_DIR holds the saved pages and a manifest, ``sources.csv``, with the
columns ``path,source_url,kind,services,found_in``. Every row of kind ``service_page``
is parsed. Rows of kind ``readme`` (saved by ``app.catalogue_fetch``) add the
README text, verbatim, and its commit-pinned URL to the services they list
(``readme``, ``readme_url``); other kinds are left for the document ingest. Getting the pages
into the folder is a separate step; this module never touches the network.

Fields are copied exactly as the page shows them (provenance invariant): no
LLM, no rewording. The run is fail-closed: a page that cannot be parsed, a
manifest row without its file, a file without a manifest row, an unknown
node or capability label, or a page whose id differs from its source_url
stops the run and nothing is written. The result is then checked with the
same rules as ``app.ingest`` and reviewed as a diff before it is committed.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from app.ingest import DEFAULT_SEED, GITHUB_ORG, README_URL_RE, SOURCE_URL, _validate
from app.profiling import KNOWN_CAPABILITY_CODES, KNOWN_NODE_CODES

MANIFEST = "sources.csv"
MANIFEST_COLUMNS = ["path", "source_url", "kind", "services", "found_in"]
SERVICE_PAGE = "service_page"
README = "readme"

# Labels exactly as enertef.eu shows them; must match alembic/versions/0002_seed_vocab.py.
CAPABILITY_LABELS = {
    "Monitoring & Anomaly Detection": "MONITORING_ANOMALY",
    "Predictive & Prescriptive Analytics": "PREDICTIVE_PRESCRIPTIVE",
    "Optimization & Decision Support": "OPTIMIZATION_DECISION",
    "Automation & Control Systems": "AUTOMATION_CONTROL",
    "Data Integration & Interoperability": "DATA_INTEGRATION",
    "Regulatory Compliance & Auditing": "REGULATORY_COMPLIANCE",
    "UI & Visualization": "UI_VISUALIZATION",
    "User Interface & Visualization": "UI_VISUALIZATION",  # the spelling on service pages (filter list: "UI & …")
}
NODE_PREFIX = "TEF "  # the page shows "TEF H2" for node code H2

_SOURCE_URL_RE = re.compile(re.escape(SOURCE_URL).replace(r"\{id\}", r"([1-9][0-9]*)") + "$")
# Drupal marks the page's article with its node id, which is the service id.
PAGE_ID_RE = re.compile(r'data-history-node-id="([0-9]+)"')
_BLOCK_TAGS = {"p", "li", "br"}


class SyncError(Exception):
    """The corpus cannot be turned into a catalogue; nothing was written."""


class _FieldParser(HTMLParser):
    """Collect the text of every Drupal field item: {field name: [item text, ...]}.

    Drupal renders each field as an element with class ``field--name-<name>``
    holding ``field__item`` elements; the title is a single span without items.
    """

    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, list[str]] = {}
        self.links: dict[str, list[str]] = {}  # href of every <a> inside a field item
        self._stack: list[tuple[str, str | None, bool]] = []  # (tag, field opened here, item opened here)
        self._field: str | None = None
        self._item: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS and self._item is not None:
            self._item.append("\n")
        if tag == "a" and self._item is not None and self._field and (href := dict(attrs).get("href")):
            self.links.setdefault(self._field, []).append(href)
        if tag not in {"div", "span"}:
            return
        classes = (dict(attrs).get("class") or "").split()
        field = next((c.removeprefix("field--name-") for c in classes if c.startswith("field--name-")), None)
        opened_field = field if field and self._field is None else None
        if opened_field:
            self._field = opened_field
        opens_item = self._field is not None and self._item is None and ("field__item" in classes or field == "title")
        if opens_item:
            self._item = []
        self._stack.append((tag, opened_field, opens_item))

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "li"} and self._item is not None:
            self._item.append("\n")
        if tag not in {"div", "span"} or not self._stack:
            return
        _, opened_field, opened_item = self._stack.pop()
        if opened_item and self._item is not None and self._field is not None:
            self.fields.setdefault(self._field, []).append(_clean("".join(self._item)))
            self._item = None
        if opened_field:
            self._field = None

    def handle_data(self, data: str) -> None:
        if self._item is not None:
            self._item.append(data)


def _clean(text: str) -> str:
    """Collapse whitespace inside lines and keep paragraph breaks as one blank line."""
    lines = (" ".join(line.split()) for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _one(fields: dict[str, list[str]], name: str, *, required: bool = True) -> str | None:
    items = [i for i in fields.get(name, []) if i]
    if len(items) > 1:
        raise SyncError(f"field {name!r} has {len(items)} values, expected one")
    if not items and required:
        raise SyncError(f"field {name!r} is missing")
    return items[0] if items else None


def parse_service_page(html: str, source_url: str) -> dict:
    """Turn one saved enertef.eu service page into a services.json row."""
    match = _SOURCE_URL_RE.match(source_url)
    if not match:
        raise SyncError(f"source_url {source_url!r} is not {SOURCE_URL!r}")
    sid = int(match.group(1))
    page_ids = {int(i) for i in PAGE_ID_RE.findall(html)}
    if page_ids != {sid}:
        raise SyncError(f"page is for service {sorted(page_ids)}, manifest says {sid}")

    parser = _FieldParser()
    parser.feed(html)
    parser.close()
    fields = parser.fields
    links = parser.links.get("field-link", [])
    if len(links) > 1:
        raise SyncError(f"field 'field-link' has {len(links)} links, expected one")

    node_label = _one(fields, "field-service-tef") or ""
    node = node_label.removeprefix(NODE_PREFIX)
    if not node_label.startswith(NODE_PREFIX) or node not in KNOWN_NODE_CODES:
        raise SyncError(f"unknown node label {node_label!r}")
    labels = fields.get("field-service-core-capabilities", [])
    if unknown := [label for label in labels if label not in CAPABILITY_LABELS]:
        raise SyncError(f"unknown capability labels {unknown}")

    row = {
        "id": sid,
        "title": _one(fields, "title"),
        "owner": _one(fields, "field-service-end-user", required=False),
        "node_code": node,
        "description": _one(fields, "field-service-description"),
        "source_url": source_url,
        "capability_codes": [CAPABILITY_LABELS[label] for label in labels],
        # Extra page fields, verbatim; optional (some pages leave them out).
        "business_need": "\n\n".join(i for i in fields.get("field-service-business-need", []) if i) or None,
        "kpis": [i for i in fields.get("field-service-kpis", []) if i],
        "data_provided": [i for i in fields.get("field-data-requirements-types-of", []) if i],
        "repository_url": links[0] if links else None,
    }
    return {k: v for k, v in row.items() if v is not None}


def _read_manifest(corpus: Path) -> list[dict[str, str]]:
    path = corpus / MANIFEST
    if not path.is_file():
        raise SyncError(f"{path} not found")
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames not in (MANIFEST_COLUMNS, MANIFEST_COLUMNS[:-1]):  # before found_in was added
            raise SyncError(f"{path} columns must be {MANIFEST_COLUMNS}, got {reader.fieldnames}")
        return list(reader)


def _attach_readmes(corpus: Path, rows: list[dict[str, str]], on_disk: set[str], services: list[dict]) -> list[str]:
    """Add each README's text and pinned URL to the services its row lists; return the problems found."""
    errors: list[str] = []
    by_id = {s["id"]: s for s in services}
    for row in rows:
        if row["path"] not in on_disk:
            errors.append(f"{row['path']}: listed in {MANIFEST} but missing")
            continue
        if not README_URL_RE.fullmatch(row["source_url"]):
            errors.append(f"{row['path']}: source_url must be a commit-pinned {GITHUB_ORG} README link")
            continue
        text = (corpus / row["path"]).read_text(encoding="utf-8", errors="replace")
        for sid in row["services"].split(";"):
            service = by_id.get(int(sid)) if sid.strip().isdigit() else None
            if service is None:
                errors.append(f"{row['path']}: service {sid!r} is not in the catalogue")
            elif text.strip():
                service.update(readme=text, readme_url=row["source_url"])
    return errors


def build_catalogue(corpus: Path) -> list[dict]:
    """Parse every service page listed in the manifest; raise SyncError listing every problem."""
    rows = _read_manifest(corpus)
    errors: list[str] = []

    listed = {r["path"] for r in rows}
    on_disk = {p.relative_to(corpus).as_posix() for p in corpus.rglob("*") if p.is_file()} - {MANIFEST}
    errors += [f"{p}: file not listed in {MANIFEST}" for p in sorted(on_disk - listed)]

    services: list[dict] = []
    for row in rows:
        if row["kind"] != SERVICE_PAGE:
            continue
        file = corpus / row["path"]
        if row["path"] not in on_disk:
            errors.append(f"{row['path']}: listed in {MANIFEST} but missing")
            continue
        try:
            services.append(parse_service_page(file.read_text(encoding="utf-8"), row["source_url"]))
        except SyncError as exc:
            errors.append(f"{row['path']}: {exc}")

    errors += _attach_readmes(corpus, [r for r in rows if r["kind"] == README], on_disk, services)
    if not errors:
        try:
            _validate(services, set(KNOWN_NODE_CODES), set(KNOWN_CAPABILITY_CODES))
        except SystemExit as exc:
            errors.append(str(exc))
    if errors:
        raise SyncError("\n".join(["Catalogue sync failed, nothing written:", *errors]))
    return sorted(services, key=lambda s: s["id"], reverse=True)


def dump(services: list[dict]) -> str:
    """services.json layout: two-space indent, capability codes on one line (keeps diffs small)."""
    text = json.dumps(services, indent=2, ensure_ascii=False)
    one_line = re.sub(
        r'"capability_codes": (\[[^\]]*\])', lambda m: f'"capability_codes": {json.dumps(json.loads(m[1]))}', text
    )
    return one_line + "\n"


def summary(old: list[dict], new: list[dict]) -> str:
    before = {s["id"]: s for s in old}
    after = {s["id"]: s for s in new}
    added = sorted(after.keys() - before.keys())
    removed = sorted(before.keys() - after.keys())
    changed = sorted(i for i in after.keys() & before.keys() if after[i] != before[i])
    return f"{len(new)} service(s); added {added}, removed {removed}, changed {changed}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("corpus", type=Path, help="folder with sources.csv and the saved pages")
    ap.add_argument("--out", type=Path, default=DEFAULT_SEED)
    args = ap.parse_args()

    try:
        services = build_catalogue(args.corpus)
    except SyncError as exc:
        raise SystemExit(str(exc)) from None
    old = json.loads(args.out.read_text(encoding="utf-8")) if args.out.exists() else []
    args.out.write_text(dump(services), encoding="utf-8")
    print(f"Wrote {args.out}: {summary(old, services)}")


if __name__ == "__main__":
    main()
