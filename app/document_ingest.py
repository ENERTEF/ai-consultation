"""Document ingest: load project documents from the corpus folder as evidence for services.

Usage:
    python -m app.document_ingest CORPUS_DIR             # write new and changed documents, unpublished
    python -m app.document_ingest CORPUS_DIR --approve   # approve what the last run wrote: published in the app

Reads every non-service-page row of the corpus manifest (``sources.csv``) and
writes each file as a ``document`` with its chunks and service links. Text
is stored as extracted, never rewritten by a model (AGENTS.md invariant 2).
Links come from the manifest only: a README's services are the pages that
link its repository (origin ``service_page``), a file reached through a
README inherits that README's row (``readme_link``), and any other row is
written by a person (``manifest``).

Documents enter unpublished (invariant 3). A run prints the review diff
(new, changed, unchanged, removed, skipped, failed, and a warning for
documents that contain e-mail addresses; a file with nothing beyond a heading
is skipped); ``--approve`` then publishes, in the app's database, the
documents it wrote whose file and manifest row are still the ones reviewed. A changed file or
changed links make a published document unpublished again until the next
review; a row removed from the manifest unpublishes its document.

Formats today: Markdown and plain text (READMEs, repository files), Jupyter
notebooks (Markdown cells and text outputs; no code, no images), Zenodo
records (title and description) and arXiv abstracts. PDF, DOCX, HTML and
other formats are reported as skipped until the Docling step lands. A file
that fails (missing, unreadable, unknown service id) is reported and left
out; the others are still written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

import sqlalchemy as sa

from app import docx_reader, embeddings
from app.catalogue_sync import README, SERVICE_PAGE, SyncError, _read_manifest
from app.sync_db import get_sync_engine

logger = logging.getLogger(__name__)

MAX_CHUNK_CHARS = 2000  # well under the embed server's context, with the prefix
_TEXT_EXTS = {".md", ".markdown", ".rst", ".txt", ""}
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_LINK_RE = re.compile(r"^(\d+)(?:#(\S+))?$")  # "84" or "84#§3.1"
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_COMMIT_RE = re.compile(r"/blob/([0-9a-f]{40})/")
_ATOM = "{http://www.w3.org/2005/Atom}"


class IngestError(Exception):
    """One document could not be ingested; the others are unaffected."""


class Skipped(Exception):
    """A format this step does not read yet."""


@dataclass
class Chunk:
    heading_path: str | None
    anchor: str | None
    text: str


@dataclass
class Doc:
    path: str
    kind: str
    title: str
    source_url: str
    source_revision: str | None
    sha256: str
    chunks: list[Chunk]
    links: list[tuple[int, str | None]]  # (service id, section or None for the whole document)
    origin: str
    found_in: list[str] = field(default_factory=list)
    figures: list[docx_reader.Figure] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Extraction and chunking
# ---------------------------------------------------------------------------


def slug(heading: str, seen: dict[str, int]) -> str:
    """GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens, repeats numbered."""
    base = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
    n = seen.get(base, 0)
    seen[base] = n + 1
    return f"#{base}" if n == 0 else f"#{base}-{n}"


def _split(text: str) -> list[str]:
    """Pieces of at most MAX_CHUNK_CHARS, cut at blank lines, else at line ends, else hard."""
    pieces: list[str] = []
    current = ""
    for part in re.split(r"(\n\s*\n)", text):
        block = part
        while len(block) > MAX_CHUNK_CHARS:  # one block too long on its own (a table, a long code block)
            cut = block.rfind("\n", 0, MAX_CHUNK_CHARS)
            cut = cut if cut > 0 else MAX_CHUNK_CHARS
            if current.strip():
                pieces.append(current)
            pieces.append(block[:cut])
            current, block = "", block[cut:]
        if len(current) + len(block) > MAX_CHUNK_CHARS and current.strip():
            pieces.append(current)
            current = ""
        current += block
    if current.strip():
        pieces.append(current)
    return [p.strip() for p in pieces if p.strip()]


def markdown_chunks(text: str) -> list[Chunk]:
    """Sections along ATX headings (not inside code fences), each with its heading path and anchor."""
    sections: list[tuple[list[str], str | None, list[str]]] = [([], None, [])]
    stack: list[tuple[int, str]] = []
    seen: dict[str, int] = {}
    fenced = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
        m = None if fenced else _HEADING_RE.match(line)
        if m:
            level, title = len(m[1]), m[2].strip()
            stack = [(lvl, t) for lvl, t in stack if lvl < level] + [(level, title)]
            sections.append(([t for _, t in stack], slug(title, seen), [line]))
        else:
            sections[-1][2].append(line)
    chunks = []
    for path, anchor, lines in sections:
        for piece in _split("\n".join(lines)):
            if "\n" not in piece and _HEADING_RE.match(piece):
                continue  # a heading alone: its subsections carry it in their heading path
            chunks.append(Chunk(" > ".join(path) or None, anchor, piece))
    return chunks


def notebook_markdown(raw: bytes) -> str:
    """A notebook as Markdown: its Markdown cells and the text of its outputs; no code, no images."""
    parts: list[str] = []
    for cell in json.loads(raw).get("cells", []):
        if cell.get("cell_type") == "markdown":
            parts.append("".join(cell.get("source", [])))
        for out in cell.get("outputs", []):
            text = out.get("text") if out.get("output_type") == "stream" else (out.get("data") or {}).get("text/plain")
            if text:
                parts.append("```\n" + "".join(text).rstrip() + "\n```")
    return "\n\n".join(p for p in parts if p.strip())


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"p", "br", "li", "div", "h1", "h2", "h3", "h4", "tr"}:
            self.parts.append("\n\n" if tag != "br" else "\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()


def _first_heading(chunks: list[Chunk]) -> str | None:
    return next((c.heading_path.split(" > ")[0] for c in chunks if c.heading_path), None)


def docx_chunks(raw: bytes) -> tuple[str | None, list[Chunk], list[docx_reader.Figure]]:
    """(title, chunks, figures) of a DOCX: one chunk per numbered section (split when long), cited as \"§3.1.2\"."""
    title, sections, figures = docx_reader.read(raw)
    chunks = []
    for section in sections:
        if not section.paragraphs:
            continue  # a heading alone: its subsections carry it in their heading path
        text = "\n\n".join([section.path[-1], *section.paragraphs])
        anchor = f"§{section.number}" if section.number else None
        chunks.extend(Chunk(" > ".join(section.path), anchor, piece) for piece in _split(text))
    return title, chunks, figures


def extract(file: Path, row: dict[str, str]) -> tuple[str, str | None, list[Chunk], list[docx_reader.Figure]]:
    """(title, source revision, chunks) of one manifest row's file. Raises Skipped for formats not read yet."""
    raw = file.read_bytes()
    ext = file.suffix.lower()
    kind = row["kind"]
    commit = m[1] if (m := _COMMIT_RE.search(row["source_url"])) else None
    if ext == ".docx":
        title, chunks, figures = docx_chunks(raw)
        return title or file.name, None, chunks, figures
    if ext not in _TEXT_EXTS | {".ipynb", ".json", ".xml"}:
        raise Skipped(f"{ext} not read yet")
    if kind == "zenodo_record":
        record = json.loads(raw)
        meta = record.get("metadata", {})
        title = meta.get("title") or record.get("title") or file.parent.name
        body = f"# {title}\n\n{html_text(meta.get('description', ''))}"
        return title, str(record.get("revision", "")) or None, markdown_chunks(body), []
    if kind == "arxiv_abstract":
        # ElementTree resolves no external entities, and expat >= 2.4.1 stops entity expansion attacks
        entry = ET.fromstring(raw).find(f"{_ATOM}entry")  # noqa: S314
        if entry is None:
            raise IngestError("no arXiv entry in the file")
        title = " ".join((entry.findtext(f"{_ATOM}title") or "").split())
        authors = ", ".join(a.findtext(f"{_ATOM}name") or "" for a in entry.findall(f"{_ATOM}author"))
        abstract = " ".join((entry.findtext(f"{_ATOM}summary") or "").split())
        version = (entry.findtext(f"{_ATOM}id") or "").rsplit("v", 1)[-1] or None
        return title, version, markdown_chunks(f"# {title}\n\n{authors}\n\n{abstract}"), []
    if ext == ".ipynb":
        chunks = markdown_chunks(notebook_markdown(raw))
        return _first_heading(chunks) or file.name, commit, chunks, []
    if ext in _TEXT_EXTS:
        text = raw.decode("utf-8", errors="replace")
        chunks = markdown_chunks(text) if ext in {".md", ".markdown"} else [Chunk(None, None, p) for p in _split(text)]
        return (_first_heading(chunks) or file.name), commit, chunks, []
    raise Skipped(f"{ext} as {kind} is not read yet")


# ---------------------------------------------------------------------------
# Building documents from the manifest
# ---------------------------------------------------------------------------


def _origin(row: dict[str, str]) -> str:
    if row["kind"] == README:
        return "service_page"
    return "readme_link" if (row.get("found_in") or "").strip() else "manifest"


def _links(row: dict[str, str]) -> list[tuple[int, str | None]]:
    """The row's service links: "84" for the whole document, "84#§3.1" for a section and its subsections."""
    links = set()
    for item in (row.get("services") or "").split(";"):
        if not item.strip():
            continue
        if not (m := _LINK_RE.match(item.strip())):
            raise IngestError(f"service link {item.strip()!r} is not ID or ID#section")
        links.add((int(m[1]), m[2]))
    return sorted(links, key=lambda link: (link[0], link[1] or ""))


def _link_keys(links: list[tuple[int, str | None]]) -> list[str]:
    return sorted(f"{sid}#{section}" if section else str(sid) for sid, section in links)


def _covers(section: str | None, chunk: Chunk) -> bool:
    """A link without a section covers every chunk; "§3.1" covers §3.1 and §3.1.x; "inputs" covers #inputs."""
    if section is None:
        return True
    anchor = (chunk.anchor or "").lstrip("#")
    return anchor == section or anchor.startswith(section + ".")


def _check(root: Path, row: dict[str, str], known_ids: set[int]) -> tuple[Path, list[tuple[int, str | None]]]:
    """The row's file and service links; IngestError if the file is missing or a link is invalid."""
    file = (root / row["path"]).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        raise IngestError("file missing")
    if not row["source_url"].startswith("https://"):
        raise IngestError("source_url must be an https link")
    links = _links(row)
    if unknown := sorted({sid for sid, _ in links} - known_ids):
        raise IngestError(f"unknown service id(s) {unknown}")
    return file, links


def _check_sections(links: list[tuple[int, str | None]], chunks: list[Chunk]) -> None:
    """Every section a link names must exist, or the link would attach nothing."""
    if missing := [f"{sid}#{sec}" for sid, sec in links if sec and not any(_covers(sec, c) for c in chunks)]:
        raise IngestError(f"no such section for link(s) {missing}")


def build(corpus: Path, rows: list[dict[str, str]], known_ids: set[int]) -> tuple[list[Doc], list[str], list[str]]:
    """Documents for every non-service-page row: (documents, skipped notes, failures)."""
    docs: list[Doc] = []
    skipped: list[str] = []
    failed: list[str] = []
    root = corpus.resolve()
    for row in rows:
        if row["kind"] == SERVICE_PAGE:
            continue
        path = row["path"]
        try:
            file, links = _check(root, row, known_ids)
            title, revision, chunks, figures = extract(file, row)
            _check_sections(links, chunks)
        except Skipped as exc:
            skipped.append(f"{path}: {exc}")
            continue
        except (IngestError, ValueError, ET.ParseError, KeyError, zipfile.BadZipFile) as exc:
            failed.append(f"{path}: {exc}")
            continue
        if not chunks:
            skipped.append(f"{path}: nothing beyond a heading")
            continue
        docs.append(
            Doc(
                path=path,
                kind=row["kind"],
                title=title,
                source_url=row["source_url"],
                source_revision=revision,
                sha256=hashlib.sha256(file.read_bytes()).hexdigest(),
                chunks=chunks,
                figures=figures,
                links=links,
                origin=_origin(row),
                found_in=sorted(p for p in (row.get("found_in") or "").split(";") if p.strip()),
            )
        )
    return docs, skipped, failed


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _state(conn: sa.Connection) -> dict[str, tuple]:
    """{path: (sha256, source_url, services, found_in paths)} of the documents in the database."""
    rows = conn.execute(
        sa.text("""
            SELECT d.path, d.content_sha256, d.source_url,
                   COALESCE((SELECT array_agg(ds.service_id || COALESCE('#' || ds.anchor, ''))
                             FROM document_service ds WHERE ds.document_id = d.id), '{}') AS services,
                   COALESCE((SELECT array_agg(f.path ORDER BY f.path) FROM document_found_in fi
                             JOIN document f ON f.id = fi.found_in_id WHERE fi.document_id = d.id), '{}') AS found_in
            FROM document d
        """)
    ).fetchall()
    return {r.path: (r.content_sha256, r.source_url, sorted(r.services), list(r.found_in)) for r in rows}


def _embed(docs: list[Doc], service_titles: dict[int, str]) -> dict[tuple[str, int], list[float]] | None:
    """Embeddings per (path, chunk index), each prefixed (for embedding only) with where the chunk sits."""
    if not embeddings.enabled() or not docs:
        return None
    pairs, keys = [], []
    for doc in docs:
        for i, chunk in enumerate(doc.chunks):
            services = "; ".join(service_titles[sid] for sid, section in doc.links if _covers(section, chunk))
            context = " > ".join(p for p in (doc.title, chunk.heading_path) if p)
            pairs.append((f"{context} ({services})" if services else context, chunk.text))
            keys.append((doc.path, i))
    try:
        return dict(zip(keys, embeddings.embed_documents(pairs), strict=True))
    except Exception:
        logger.warning(
            "Embedding service failed; chunks written without embeddings",
            exc_info=True,
            extra={"event": "embedding_failed", "stage": "document_ingest"},
        )
        return None


def run(corpus: Path, engine: sa.Engine | None = None) -> dict[str, list[str]]:
    """Write new and changed documents unpublished; unpublish removed ones. Returns the review diff."""
    engine = engine or get_sync_engine()
    rows = _read_manifest(corpus)
    with engine.connect() as conn:
        service_titles = dict(conn.execute(sa.text("SELECT id, title FROM service")).fetchall())
        before = _state(conn)
        stored_images = dict(
            conn.execute(
                sa.text(
                    "SELECT d.path, count(f.licence) FROM document d "
                    "JOIN document_figure f ON f.document_id = d.id GROUP BY d.path"
                )
            ).fetchall()
        )
    docs, skipped, failed = build(corpus, rows, set(service_titles))

    diff: dict[str, list[str]] = {"new": [], "changed": [], "unchanged": [], "removed": []}
    todo = []
    for doc in docs:
        images = sum(len(f.images) for f in doc.figures)
        state = (doc.sha256, doc.source_url, _link_keys(doc.links), doc.found_in)
        if before.get(doc.path) == state and stored_images.get(doc.path, 0) == images:  # a newer reader
            diff["unchanged"].append(doc.path)
        else:
            todo.append(doc)
            figures = f", {len(doc.figures)} figure(s)" if doc.figures else ""
            diff["changed" if doc.path in before else "new"].append(
                f"{doc.path}  services {_link_keys(doc.links) or '-'} ({doc.origin}), {len(doc.chunks)} chunk(s)"
                + figures
            )
    vectors = _embed(todo, service_titles)

    with engine.begin() as conn:
        for doc in todo:
            doc_id = conn.execute(
                sa.text("""
                    INSERT INTO document (path, kind, title, source_url, source_revision, content_sha256)
                    VALUES (:path, :kind, :title, :source_url, :rev, :sha)
                    ON CONFLICT (path) DO UPDATE SET
                        kind = EXCLUDED.kind, title = EXCLUDED.title, source_url = EXCLUDED.source_url,
                        source_revision = EXCLUDED.source_revision, content_sha256 = EXCLUDED.content_sha256,
                        is_published = FALSE, updated_at = now()
                    RETURNING id
                """),
                {
                    "path": doc.path,
                    "kind": doc.kind,
                    "title": doc.title,
                    "source_url": doc.source_url,
                    "rev": doc.source_revision,
                    "sha": doc.sha256,
                },
            ).scalar_one()
            for table in ("document_chunk", "document_service", "document_found_in", "document_figure"):
                conn.execute(sa.text(f"DELETE FROM {table} WHERE document_id = :d"), {"d": doc_id})  # noqa: S608
            conn.execute(
                sa.text(
                    "INSERT INTO document_chunk (document_id, ordinal, heading_path, anchor, text, embedding) "
                    "VALUES (:d, :n, :h, :a, :t, CAST(:e AS vector))"
                ),
                [
                    {
                        "d": doc_id,
                        "n": i,
                        "h": c.heading_path,
                        "a": c.anchor,
                        "t": c.text,
                        "e": vectors.get((doc.path, i)) if vectors else None,
                    }
                    for i, c in enumerate(doc.chunks)
                ],
            )
            if doc.links:
                conn.execute(
                    sa.text(
                        "INSERT INTO document_service (document_id, service_id, anchor, origin) "
                        "VALUES (:d, :s, :a, :o)"
                    ),
                    [{"d": doc_id, "s": sid, "a": section, "o": doc.origin} for sid, section in doc.links],
                )
            images = [(fig, kind, data) for fig in doc.figures for kind, data in fig.images]
            if images:
                conn.execute(
                    sa.text(
                        "INSERT INTO document_figure "
                        "(document_id, ordinal, anchor, label, caption, media_type, image, image_sha256, "
                        "licence, licence_url) VALUES (:d, :n, :a, :l, :c, :m, :i, :h, :lic, :lic_url)"
                    ),
                    [
                        {
                            "d": doc_id,
                            "n": n,
                            "a": f"§{fig.section}" if fig.section else None,
                            "l": fig.label,
                            "c": fig.caption,
                            "m": kind,
                            "i": data,
                            "h": hashlib.sha256(data).hexdigest(),
                            "lic": fig.licence,
                            "lic_url": fig.licence_url,
                        }
                        for n, (fig, kind, data) in enumerate(images)
                    ],
                )
        for doc in todo:  # after every document exists, so a README written in this run can be referenced
            for found in doc.found_in:
                inserted = conn.execute(
                    sa.text("""
                        INSERT INTO document_found_in (document_id, found_in_id)
                        SELECT d.id, f.id FROM document d, document f WHERE d.path = :p AND f.path = :f
                    """),
                    {"p": doc.path, "f": found},
                ).rowcount
                if not inserted:
                    failed.append(f"{doc.path}: found_in {found} is not an ingested document; edge left out")
        listed = {d.path for d in docs}
        for path in sorted(set(before) - listed):
            if conn.execute(
                sa.text("UPDATE document SET is_published = FALSE WHERE path = :p AND is_published"), {"p": path}
            ).rowcount:
                diff["removed"].append(path)

    diff["skipped"] = skipped
    diff["failed"] = failed
    diff["personal data?"] = [
        f"{d.path}: {n} e-mail address(es)"
        for d in todo
        if (n := len({e for c in d.chunks for e in _EMAIL_RE.findall(c.text)}))
    ]
    diff["embedded"] = [f"{len(vectors or {})} chunk(s)"] if todo else []
    return diff


def _row_state(root: Path, row: dict[str, str]) -> tuple | None:
    """(sha256, source_url, services, found_in) as the file and its manifest row state them now; None if unreadable."""
    file = (root / row["path"]).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        return None
    try:
        services = _link_keys(_links(row))
    except IngestError:
        return None
    found_in = sorted(p for p in (row.get("found_in") or "").split(";") if p.strip())
    return hashlib.sha256(file.read_bytes()).hexdigest(), row["source_url"], services, found_in


def approve(corpus: Path, engine: sa.Engine | None = None) -> tuple[list[str], list[str]]:
    """Publish unpublished documents whose file and manifest row match the last run; return (published, stale).

    Publishing sets ``is_published`` in the database: what retrieval and the agent may read. Nothing leaves it.

    A document whose file, source link, services or found_in changed after the run stays unpublished:
    that is not what was reviewed.
    """
    engine = engine or get_sync_engine()
    root = corpus.resolve()
    rows = {r["path"]: r for r in _read_manifest(corpus) if r["kind"] != SERVICE_PAGE}
    published, stale = [], []
    with engine.begin() as conn:
        written = _state(conn)
        unpublished = conn.execute(sa.text("SELECT path FROM document WHERE NOT is_published")).scalars().all()
        for path in unpublished:
            if path not in rows:
                continue
            if _row_state(root, rows[path]) != written[path]:
                stale.append(path)
                continue
            conn.execute(sa.text("UPDATE document SET is_published = TRUE WHERE path = :p"), {"p": path})
            published.append(path)
    return sorted(published), sorted(stale)


def print_approve(published: list[str], stale: list[str]) -> None:
    print(f"Approved {len(published)} document(s); the app can now use them.")
    for path in stale:
        print(f"  not approved, file or manifest row changed since the run: {path} (run the ingest again)")


def print_diff(diff: dict[str, list[str]]) -> None:
    print("Documents (written unpublished; review, then run again with --approve):")
    for label, items in diff.items():
        if label == "unchanged":
            print(f"  unchanged: {len(items)}")
            continue
        for item in items:
            print(f"  {label}: {item}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("corpus", type=Path, help="folder with sources.csv and the saved files")
    ap.add_argument("--approve", action="store_true", help="approve the documents the last run wrote")
    args = ap.parse_args()
    try:
        if args.approve:
            print_approve(*approve(args.corpus))
            return
        diff = run(args.corpus)
    except SyncError as exc:
        sys.exit(str(exc))
    print_diff(diff)


if __name__ == "__main__":
    main()
