"""Catalogue fetch: save every enertef.eu service page, and the README of the GitHub
repository each page links to, into the corpus folder.

Usage:
    python -m app.catalogue_fetch CORPUS_DIR
    python -m app.catalogue_sync CORPUS_DIR      # then regenerate data/services.json

Walks the public catalogue listing (``/services-catalogue?page=N``), saves each
service page as ``enertef.eu/service-<id>.html`` and writes its
``sources.csv`` row (kind ``service_page``). The id comes from the page itself.

Polite and fail-closed: robots.txt is honoured, requests are spaced out, and
every page is downloaded before anything is written. Any failed request, a
page without an id, or an empty listing aborts the run with the corpus folder
untouched, so a network hiccup can never drop services from the catalogue.
The ``enertef.eu/`` folder belongs to this script: service pages no longer
listed on the site are removed from it, and from the manifest. Rows of other
kinds in ``sources.csv`` are kept as they are.

READMEs: for each repository in the ENERTEF GitHub organisation (the
project partners' repositories) the pages link to, the default branch's
commit is read from the git protocol (``info/refs``, as ``git ls-remote``
does; no API, no token) and the README is downloaded at that commit from
raw.githubusercontent.com into ``github.com/<owner>/<repo>/``, with a
``sources.csv`` row (kind ``readme``) whose source_url is pinned to the
commit and whose services are the pages that link the repository. A
repository that is gone, private, empty or without a README is reported and
its previously saved README removed: it is gone for a reason, so no stale
copy is kept. Any other failed request aborts the run before anything is
written. The ``github.com/`` folder belongs to this script: it holds exactly
the READMEs this run downloaded; ``app.catalogue_sync`` attaches them to
their services.

Links in the READMEs are followed one hop (``app.readme_links``): document
files in the same repository, read at the README's commit, and an allow-list
of sites (Zenodo, arXiv abstracts, CORDIS, enertef.eu). Each saved file gets
a ``sources.csv`` row whose ``found_in`` names the README(s) that link it.
The site folders (``zenodo.org/``, ``arxiv.org/``, ``cordis.europa.eu/``,
``enertef.eu/pages/``) belong to this script like ``github.com/``. Nothing
reads these files yet; they are for the document ingest.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.robotparser import RobotFileParser

import httpx

from app.catalogue_sync import (
    GITHUB_ORG,
    MANIFEST,
    MANIFEST_COLUMNS,
    PAGE_ID_RE,
    README,
    SERVICE_PAGE,
    SyncError,
    parse_service_page,
)
from app.ingest import SOURCE_URL
from app.readme_links import LINKED_DIRS, FetchError, Linked, fetch_linked

BASE_URL = "https://enertef.eu"
LISTING = "/services-catalogue"
SUBDIR = "enertef.eu"
USER_AGENT = "enertef-catalogue-sync/1.0"
DELAY_SECONDS = 1.0
MAX_LISTING_PAGES = 50  # safety stop; the catalogue has 7 pages of 10 today

_SERVICE_LINK_RE = re.compile(r'class="service-title"><a href="(/service/[^"?#]+)"')

GITHUB = "https://github.com"
RAW = "https://raw.githubusercontent.com"
README_DIR = "github.com"
README_NAMES = ("README.md", "readme.md", "Readme.md", "README.rst", "README.txt", "README")
_REPO_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")
_HEAD_RE = re.compile(rb"([0-9a-f]{40}) HEAD\x00")
_GONE = {401, 404}  # GitHub answers 401 for a missing or private repository over git HTTP


def _get(client: httpx.Client, path: str, delay: float) -> str:
    time.sleep(delay)
    try:
        response = client.get(path)
    except httpx.HTTPError as exc:
        raise FetchError(f"{path}: {exc}") from exc
    if response.status_code != 200:  # noqa: PLR2004
        raise FetchError(f"{path}: HTTP {response.status_code}")
    return response.text


def _robots(client: httpx.Client) -> RobotFileParser:
    robots = RobotFileParser()
    response = client.get("/robots.txt")
    robots.parse(response.text.splitlines() if response.status_code == 200 else [])  # noqa: PLR2004
    return robots


def fetch_pages(client: httpx.Client, delay: float = DELAY_SECONDS) -> dict[int, str]:
    """Return {service id: page html} for every service in the catalogue listing."""
    robots = _robots(client)

    def get(path: str) -> str:
        if not robots.can_fetch(USER_AGENT, f"{BASE_URL}{path}"):
            raise FetchError(f"{path}: disallowed by robots.txt")
        return _get(client, path, delay)

    links: list[str] = []
    for page in range(MAX_LISTING_PAGES):
        found = [link for link in _SERVICE_LINK_RE.findall(get(f"{LISTING}?page={page}")) if link not in links]
        if not found:
            break
        links += found
    else:
        raise FetchError(f"listing still had services after {MAX_LISTING_PAGES} pages; raise the limit")
    if not links:
        raise FetchError(f"{LISTING}: no services found; has the page layout changed?")

    pages: dict[int, str] = {}
    for link in links:
        html = get(link)
        ids = {int(i) for i in PAGE_ID_RE.findall(html)}
        if len(ids) != 1:
            raise FetchError(f"{link}: expected one service id on the page, found {sorted(ids)}")
        sid = ids.pop()
        if sid in pages:
            raise FetchError(f"{link}: service {sid} listed twice")
        pages[sid] = html
    return pages


@dataclass(frozen=True)
class Readme:
    name: str  # file name in the repository root
    commit: str
    content: bytes


def repositories(pages: dict[int, str]) -> tuple[dict[str, list[int]], list[str]]:
    """{owner/repo: ids of the services whose page links it}, plus notes on links that were skipped."""
    repos: dict[str, list[int]] = {}
    notes: list[str] = []
    for sid, html in sorted(pages.items()):
        try:
            url = parse_service_page(html, SOURCE_URL.format(id=sid)).get("repository_url")
        except SyncError:
            continue  # catalogue_sync reports the page itself
        if not url:
            continue
        m = _REPO_RE.fullmatch(url.strip())
        if not m or {m[1], m[2]} & {".", ".."}:
            notes.append(f"service {sid}: {url} is not a GitHub repository link; skipped")
            continue
        if m[1].lower() != GITHUB_ORG.lower():
            notes.append(f"service {sid}: {url} is outside the {GITHUB_ORG} organisation; README not fetched")
            continue
        repos.setdefault(f"{m[1]}/{m[2]}", []).append(sid)
    return repos, notes


def _get_bytes(client: httpx.Client, url: str, delay: float) -> bytes | None:
    """The body, or None when GitHub says the repository or file doesn't exist; FetchError otherwise."""
    time.sleep(delay)
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise FetchError(f"{url}: {exc}") from exc
    if response.status_code in _GONE:
        return None
    if response.status_code != 200:  # noqa: PLR2004
        raise FetchError(f"{url}: HTTP {response.status_code}")
    return response.content


def fetch_readmes(
    client: httpx.Client, repos: dict[str, list[int]], delay: float = DELAY_SECONDS
) -> tuple[dict[str, Readme], list[str]]:
    """Download each repository's README at its default branch's current commit."""
    readmes: dict[str, Readme] = {}
    notes: list[str] = []
    for repo in sorted(repos):
        refs = _get_bytes(client, f"{GITHUB}/{repo}.git/info/refs?service=git-upload-pack", delay)
        head = _HEAD_RE.search(refs) if refs is not None else None
        if head is None:
            notes.append(f"{repo}: repository not found, private or empty; no README saved")
            continue
        commit = head[1].decode()
        for name in README_NAMES:
            content = _get_bytes(client, f"{RAW}/{repo}/{commit}/{name}", delay)
            if content is not None:
                readmes[repo] = Readme(name, commit, content)
                break
        else:
            notes.append(f"{repo}: no README at {commit[:12]}; no README saved")
    return readmes, notes


def _read_rows(corpus: Path) -> list[dict[str, str]]:
    manifest = corpus / MANIFEST
    if not manifest.exists():
        return []
    with manifest.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames not in (MANIFEST_COLUMNS, MANIFEST_COLUMNS[:-1]):  # before found_in was added
            raise FetchError(f"{manifest} columns must be {MANIFEST_COLUMNS}, got {reader.fieldnames}")
        return list(reader)


def _write_rows(corpus: Path, rows: list[dict[str, str]]) -> None:
    with (corpus / MANIFEST).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=MANIFEST_COLUMNS, restval="")
        writer.writeheader()
        writer.writerows(rows)


def write_corpus(corpus: Path, pages: dict[int, str]) -> tuple[list[int], list[int]]:
    """Write the pages and their manifest rows; return (ids added, ids removed) versus the previous run."""
    kept = [r for r in _read_rows(corpus) if r["kind"] != SERVICE_PAGE]

    folder = corpus / SUBDIR
    folder.mkdir(parents=True, exist_ok=True)
    before = {int(m[1]) for p in folder.glob("service-*.html") if (m := re.fullmatch(r"service-(\d+)\.html", p.name))}
    for stale in before - pages.keys():
        (folder / f"service-{stale}.html").unlink()
    for sid, html in pages.items():
        (folder / f"service-{sid}.html").write_text(html, encoding="utf-8")

    services = [
        {"path": f"{SUBDIR}/service-{sid}.html", "source_url": SOURCE_URL.format(id=sid), "kind": SERVICE_PAGE}
        for sid in sorted(pages, reverse=True)
    ]
    _write_rows(corpus, [*services, *kept])
    return sorted(pages.keys() - before), sorted(before - pages.keys())


def write_readmes(
    corpus: Path, readmes: dict[str, Readme], repos: dict[str, list[int]], linked: Sequence[Linked] = ()
) -> tuple[int, list[str]]:
    """Replace the saved READMEs, the files they link to, and their manifest rows with this run's.

    Return (READMEs saved, repositories whose README was dropped). Only files
    downloaded in this run are kept: a repository that is no longer linked,
    or whose README or linked file is gone, loses its previous file and row.
    """
    owned = (README_DIR, *LINKED_DIRS)
    rows = _read_rows(corpus)
    previous = {r["path"] for r in rows if r["kind"] == README}
    kept = [r for r in rows if not r["path"].startswith(tuple(f"{d}/" for d in owned))]

    new_rows: list[dict[str, str]] = []
    for repo, readme in sorted(readmes.items()):
        path = f"{README_DIR}/{repo}/{readme.name}"
        (corpus / path).parent.mkdir(parents=True, exist_ok=True)
        (corpus / path).write_bytes(readme.content)
        url = f"{GITHUB}/{repo}/blob/{readme.commit}/{readme.name}"
        services = ";".join(str(i) for i in sorted(repos[repo]))
        new_rows.append({"path": path, "source_url": url, "kind": README, "services": services})
    for item in sorted(linked, key=lambda x: x.path):
        (corpus / item.path).parent.mkdir(parents=True, exist_ok=True)
        (corpus / item.path).write_bytes(item.content)
        new_rows.append(
            {
                "path": item.path,
                "source_url": item.source_url,
                "kind": item.kind,
                "services": ";".join(str(i) for i in sorted(item.services)),
                "found_in": ";".join(sorted(item.found_in)),
            }
        )

    listed = {r["path"] for r in new_rows}
    for folder in (corpus / d for d in owned):
        for file in sorted(folder.rglob("*")) if folder.exists() else []:
            if file.is_file() and file.relative_to(corpus).as_posix() not in listed:
                file.unlink()
        for directory in sorted(folder.rglob("*"), reverse=True) if folder.exists() else []:
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()

    _write_rows(corpus, [*kept, *new_rows])
    dropped = sorted({"/".join(p.split("/")[1:3]) for p in previous} - set(readmes))
    return len(readmes), dropped


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("corpus", type=Path, help="corpus folder (created if missing)")
    ap.add_argument("--delay", type=float, default=DELAY_SECONDS, help="seconds between requests")
    args = ap.parse_args()

    headers = {"User-Agent": USER_AGENT}
    with (
        httpx.Client(base_url=BASE_URL, headers=headers, follow_redirects=True, timeout=30) as client,
        httpx.Client(headers=headers, follow_redirects=True, timeout=30) as github,
    ):
        try:
            pages = fetch_pages(client, args.delay)
            repos, notes = repositories(pages)
            readmes, more = fetch_readmes(github, repos, args.delay)
            linked, link_notes = fetch_linked(github, readmes, repos, args.delay)
            added, removed = write_corpus(args.corpus, pages)
            saved, dropped = write_readmes(args.corpus, readmes, repos, linked)
        except FetchError as exc:
            sys.exit(f"Catalogue fetch failed, corpus unchanged: {exc}")
    print(f"Saved {len(pages)} service page(s) to {args.corpus / SUBDIR}; new {added}, gone {removed}.")
    print(f"Saved {saved} README(s) of {len(repos)} repositories to {args.corpus / README_DIR}; dropped {dropped}.")
    print(f"Saved {len(linked)} file(s) the READMEs link to.")
    for note in [*notes, *more, *link_notes]:
        print(f"  note: {note}")


if __name__ == "__main__":
    main()
