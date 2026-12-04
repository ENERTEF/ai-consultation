"""Follow a README's links one hop: files in the same repository, and an allow-list of sites.

Used by ``app.catalogue_fetch`` after the READMEs are downloaded. Links found
in what this fetches are never followed, so no cycle can form.

- **Same repository** (relative links, ``github.com/<repo>/blob/...``,
  ``raw.githubusercontent.com/<repo>/...``): document files only, read at
  the README's commit whatever branch the link names.
- **Zenodo**: the record's metadata and description (``record.json``) and its
  document files; no datasets or archives.
- **arXiv**: title, authors and abstract only (the arXiv API's Atom entry),
  never the paper.
- **CORDIS**: the linked page or file. Project pages describe the whole
  project, so they are saved as general pages, linked to no service.
- **enertef.eu**: a service page is already in the catalogue and is not
  fetched again; other pages are general pages, linked to no service.

Links to any other site are reported as "linked, not fetched". Every target
is normalised and fetched once; a target several READMEs link to is linked to
all of their services, and one linked from three or more repositories is
reported as probably boilerplate. A target that is gone (401, 403, 404, 410)
is reported and not saved; any other failure aborts the run, as for the pages.
"""

from __future__ import annotations

import json
import posixpath
import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

DOC_EXTS = {".md", ".rst", ".txt", ".pdf", ".docx", ".pptx", ".html", ".htm", ".ipynb"}
MAX_BYTES = 20 * 1024 * 1024
BOILERPLATE_REPOS = 3
ARXIV_DELAY = 3.0  # arXiv asks API clients to wait 3 s between requests
USER_AGENT = "enertef-catalogue-sync/1.0"

REPO_FILE = "repo_file"
ZENODO_RECORD = "zenodo_record"
ZENODO_FILE = "zenodo_file"
ARXIV_ABSTRACT = "arxiv_abstract"
CORDIS_PAGE = "cordis_page"
WEB_PAGE = "web_page"
LINKED_KINDS = {REPO_FILE, ZENODO_RECORD, ZENODO_FILE, ARXIV_ABSTRACT, CORDIS_PAGE, WEB_PAGE}
# Corpus folders this step owns besides github.com/ (where repository files sit next to their README)
LINKED_DIRS = ("zenodo.org", "arxiv.org", "cordis.europa.eu", "enertef.eu/pages")

_GONE = {401, 403, 404, 410}
_MD_LINK_RE = re.compile(r'(?<!!)\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)')
_REF_LINK_RE = re.compile(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)", re.M)
_HREF_RE = re.compile(r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\']+)["\']', re.I)
_BARE_RE = re.compile(r'(?<![(\["\'=])\bhttps?://[^\s)\]>"\'`]+')
_ZENODO_PATH_RE = re.compile(r"/records?/(\d+)")
_ZENODO_DOI_RE = re.compile(r"/10\.5281/zenodo\.(\d+)", re.I)
_ARXIV_RE = re.compile(r"/(?:abs|pdf)/(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?(?:\.pdf)?/?$")
_CORDIS_PROJECT_RE = re.compile(r"^/project/id/\d+/?$")


class FetchError(Exception):
    """The catalogue could not be fetched completely; nothing was written."""


@dataclass(frozen=True)
class Target:
    key: str  # normalised, for de-duplication
    kind: str
    url: str  # what to download
    path: str  # where it goes in the corpus folder
    source_url: str
    general: bool = False  # about the project, not one service: linked to no service


@dataclass
class Linked:
    """A file saved from a README link, with its manifest row fields."""

    path: str
    source_url: str
    kind: str
    content: bytes
    services: set[int] = field(default_factory=set)
    found_in: set[str] = field(default_factory=set)


def links(text: str) -> list[str]:
    """Link targets in a README (Markdown, reference, HTML and bare links), in order, without images or code."""
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    found = [*_MD_LINK_RE.findall(text), *_REF_LINK_RE.findall(text), *_HREF_RE.findall(text)]
    found += [u.rstrip(".,;:") for u in _BARE_RE.findall(text)]
    return list(dict.fromkeys(u.strip() for u in found if u.strip()))


def _safe_path(path: str) -> str | None:
    """A relative POSIX path that stays inside its folder, or None."""
    clean = posixpath.normpath(path.lstrip("/"))
    return None if clean in {"", "."} or clean.startswith("../") or clean == ".." else clean


def _repo_file(repo: str, commit: str, readme: str, rel: str) -> Target | None:
    rel = _safe_path(unquote(rel)) or ""
    if not rel or rel == readme or posixpath.splitext(rel)[1].lower() not in DOC_EXTS:
        return None  # the README itself, a directory, code, data or images
    quoted = quote(rel)
    return Target(
        key=f"repo:{repo.lower()}/{rel}",
        kind=REPO_FILE,
        url=f"https://raw.githubusercontent.com/{repo}/{commit}/{quoted}",
        path=f"github.com/{repo}/{rel}",
        source_url=f"https://github.com/{repo}/blob/{commit}/{quoted}",
    )


def classify(link: str, repo: str, commit: str, readme: str) -> Target | str | None:  # noqa: PLR0911
    """A Target to fetch, a note for a link that is not followed, or None for links ignored quietly."""
    parts = urlsplit(link)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path
    if parts.scheme in {"mailto", "tel"} or (not parts.scheme and not host and not path):
        return None  # mail, phone or an anchor in the README
    if not parts.scheme and not host:
        return _repo_file(repo, commit, readme, path)
    if parts.scheme not in {"http", "https"}:
        return None
    segments = [s for s in path.split("/") if s]
    same_repo = [s.lower() for s in segments[:2]] == [s.lower() for s in repo.split("/")]
    if host == "github.com" and same_repo:
        return _repo_file(repo, commit, readme, "/".join(segments[4:])) if segments[2:3] == ["blob"] else None
    if host == "raw.githubusercontent.com" and same_repo:
        return _repo_file(repo, commit, readme, "/".join(segments[3:]))
    if (host == "zenodo.org" and (m := _ZENODO_PATH_RE.match(path))) or (
        host in {"doi.org", "dx.doi.org"} and (m := _ZENODO_DOI_RE.match(path))
    ):
        rid = m[1]
        return Target(
            f"zenodo:{rid}",
            ZENODO_RECORD,
            f"https://zenodo.org/api/records/{rid}",
            f"zenodo.org/{rid}/record.json",
            f"https://zenodo.org/records/{rid}",
        )
    if host in {"arxiv.org", "export.arxiv.org"} and (m := _ARXIV_RE.search(path)):
        aid = m[1]
        return Target(
            f"arxiv:{aid}",
            ARXIV_ABSTRACT,
            f"https://export.arxiv.org/api/query?id_list={aid}",
            f"arxiv.org/{aid.replace('/', '_')}.xml",
            f"https://arxiv.org/abs/{aid}",
        )
    if host in {"cordis.europa.eu", "enertef.eu"}:
        if host == "enertef.eu" and path.startswith("/service/"):
            return f"{link} is an enertef.eu service page, already in the catalogue; not fetched"
        rel = _safe_path(unquote(path)) or "index"
        if not posixpath.splitext(rel)[1]:
            rel += ".html"
        url = f"https://{host}{path or '/'}" + (f"?{parts.query}" if parts.query else "")
        folder = "cordis.europa.eu" if host == "cordis.europa.eu" else "enertef.eu/pages"
        general = host == "enertef.eu" or bool(_CORDIS_PROJECT_RE.match(path))
        kind = CORDIS_PAGE if host == "cordis.europa.eu" else WEB_PAGE
        return Target(f"web:{url}", kind, url, f"{folder}/{rel}", url, general=general)
    if host in {"github.com", "raw.githubusercontent.com"}:
        return f"{link} is in another repository; not fetched"
    return f"{link}: linked, not fetched ({host or 'no host'} is not on the allow-list)"


class _Fetcher:
    def __init__(self, client: httpx.Client, delay: float) -> None:
        self.client, self.delay = client, delay
        self.robots: dict[str, RobotFileParser] = {}

    def get(self, url: str, *, delay: float | None = None, robots: bool = False) -> bytes | None:
        """The body, or None when the target is gone; raises FetchError on any other failure."""
        if robots and not self._allowed(url):
            raise FetchError(f"{url}: disallowed by robots.txt")
        time.sleep(self.delay if delay is None else max(delay, self.delay))
        try:
            response = self.client.get(url)
        except httpx.HTTPError as exc:
            raise FetchError(f"{url}: {exc}") from exc
        if response.status_code in _GONE:
            return None
        if response.status_code != 200:  # noqa: PLR2004
            raise FetchError(f"{url}: HTTP {response.status_code}")
        return response.content

    def _allowed(self, url: str) -> bool:
        host = urlsplit(url).netloc
        if host not in self.robots:
            parser = RobotFileParser()
            try:
                response = self.client.get(f"https://{host}/robots.txt")
            except httpx.HTTPError as exc:
                raise FetchError(f"{host}/robots.txt: {exc}") from exc
            parser.parse(response.text.splitlines() if response.status_code == 200 else [])  # noqa: PLR2004
            self.robots[host] = parser
        return self.robots[host].can_fetch(USER_AGENT, url)


def _fetch(target: Target, fetcher: _Fetcher) -> tuple[list[tuple[str, str, str, bytes]], list[str]]:
    """Download one target: ([(path, source_url, kind, content)], notes)."""
    robots = target.kind in {CORDIS_PAGE, WEB_PAGE}
    delay = ARXIV_DELAY if target.kind == ARXIV_ABSTRACT else None
    content = fetcher.get(target.url, delay=delay, robots=robots)
    if content is None:
        return [], [f"{target.source_url}: gone; not saved"]
    if len(content) > MAX_BYTES:
        return [], [f"{target.source_url}: over {MAX_BYTES // 2**20} MB; not saved"]
    if target.kind == ARXIV_ABSTRACT and b"<id>http://arxiv.org/abs/" not in content:
        return [], [f"{target.source_url}: no such arXiv paper; not saved"]
    saved = [(target.path, target.source_url, target.kind, content)]
    if target.kind != ZENODO_RECORD:
        return saved, []

    notes: list[str] = []
    record = json.loads(content)
    folder = posixpath.dirname(target.path)
    for item in record.get("files") or []:
        name = posixpath.basename(str(item.get("key") or ""))
        url = (item.get("links") or {}).get("self")
        document = posixpath.splitext(name)[1].lower() in DOC_EXTS
        if not name or not document or not url or urlsplit(str(url)).hostname != "zenodo.org":
            continue  # datasets, archives, code, or a link off Zenodo
        if int(item.get("size") or 0) > MAX_BYTES:
            notes.append(f"{target.source_url}: {name} is over {MAX_BYTES // 2**20} MB; not saved")
            continue
        data = fetcher.get(url)
        if data is not None:
            saved.append((f"{folder}/{name}", f"{target.source_url}/files/{quote(name)}", ZENODO_FILE, data))
    return saved, notes


def fetch_linked(
    client: httpx.Client, readmes: dict, repos: dict[str, list[int]], delay: float
) -> tuple[list[Linked], list[str]]:
    """Follow every saved README's links one hop; return the files to save and notes for the run report.

    readmes: {owner/repo: Readme} as downloaded by fetch_readmes (name, commit, content).
    """
    targets: dict[str, tuple[Target, set[int], set[str], set[str]]] = {}
    notes: list[str] = []
    for repo, readme in sorted(readmes.items()):
        readme_path = f"github.com/{repo}/{readme.name}"
        for link in links(readme.content.decode("utf-8", errors="replace")):
            target = classify(link, repo, readme.commit, readme.name)
            if isinstance(target, str):
                notes.append(f"{readme_path}: {target}")
            elif target is not None:
                entry = targets.setdefault(target.key, (target, set(), set(), set()))
                entry[1].update(repos.get(repo, []))
                entry[2].add(readme_path)
                entry[3].add(repo)

    fetcher = _Fetcher(client, delay)
    saved: dict[str, Linked] = {}
    for target, services, found_in, from_repos in targets.values():
        if len(from_repos) >= BOILERPLATE_REPOS:
            notes.append(f"{target.source_url}: linked from {len(from_repos)} repositories, probably boilerplate")
        files, more = _fetch(target, fetcher)
        notes += more
        for path, source_url, kind, content in files:
            linked = saved.setdefault(path, Linked(path, source_url, kind, content))
            linked.services |= set() if target.general else services
            linked.found_in |= found_in
    return list(saved.values()), notes
