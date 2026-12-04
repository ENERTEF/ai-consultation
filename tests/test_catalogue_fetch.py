"""Catalogue fetch against a fake enertef.eu (httpx.MockTransport, no network)."""

from __future__ import annotations

import csv
from pathlib import Path

import httpx
import pytest

from app.catalogue_fetch import (
    BASE_URL,
    FetchError,
    fetch_pages,
    fetch_readmes,
    repositories,
    write_corpus,
    write_readmes,
)
from app.catalogue_sync import SyncError, build_catalogue
from tests.test_catalogue_sync import _page


def _listing(slugs: list[str]) -> str:
    items = "".join(f'<span class="service-title"><a href="/service/{s}" hreflang="en">T</a></span>' for s in slugs)
    return f'<html><body><a href="/service/menu-link">menu</a>{items}</body></html>'


def _site(
    listing: list[list[str]],
    pages: dict[str, str],
    robots: str = "User-agent: *\nDisallow: /admin/\n",
    fail: str | None = None,
) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        path, page = request.url.path, request.url.params.get("page")
        if path == fail:
            return httpx.Response(503)
        if path == "/robots.txt":
            return httpx.Response(200, text=robots)
        if path == "/services-catalogue":
            n = int(page or 0)
            return httpx.Response(200, text=_listing(listing[n] if n < len(listing) else []))
        slug = path.removeprefix("/service/")
        return httpx.Response(200, text=pages[slug]) if slug in pages else httpx.Response(404)

    return httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(handler))


SITE = {"wind": _page(sid=7), "grid": _page(sid=9, tef=["TEF DSO"]), "heat": _page(sid=12, tef=["TEF DHN"])}


def test_fetch_walks_every_listing_page() -> None:
    pages = fetch_pages(_site([["wind", "grid"], ["heat"]], SITE), delay=0)
    assert sorted(pages) == [7, 9, 12]


@pytest.mark.parametrize(
    ("client", "message"),
    [
        (_site([["wind"]], SITE, fail="/service/wind"), "HTTP 503"),
        (_site([["wind", "gone"]], SITE), "/service/gone: HTTP 404"),
        (_site([[]], SITE), "no services found"),
        (_site([["wind"]], {"wind": "<html>no id</html>"}), "expected one service id"),
        (_site([["wind", "wind-alias"]], {**SITE, "wind-alias": _page(sid=7)}), "service 7 listed twice"),
        (_site([["wind"]], SITE, robots="User-agent: *\nDisallow: /service/\n"), "disallowed by robots.txt"),
    ],
)
def test_fetch_fails_closed(client: httpx.Client, message: str) -> None:
    with pytest.raises(FetchError, match=message):
        fetch_pages(client, delay=0)


def _manifest(corpus: Path) -> list[dict[str, str]]:
    with (corpus / "sources.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_write_corpus_then_sync(tmp_path: Path) -> None:
    (tmp_path / "deliverables").mkdir()
    (tmp_path / "deliverables" / "D1.pdf").write_text("pdf")
    (tmp_path / "enertef.eu").mkdir()
    (tmp_path / "enertef.eu" / "service-5.html").write_text(_page(sid=5))
    (tmp_path / "sources.csv").write_text(
        "path,source_url,kind,services\n"
        "enertef.eu/service-5.html,https://enertef.eu/service/details/5,service_page,\n"
        "deliverables/D1.pdf,https://example.eu/D1.pdf,deliverable,7\n"
    )

    pages = fetch_pages(_site([["wind", "grid"]], SITE), delay=0)
    added, removed = write_corpus(tmp_path, pages)

    assert (added, removed) == ([7, 9], [5])
    assert not (tmp_path / "enertef.eu" / "service-5.html").exists()
    rows = _manifest(tmp_path)
    assert [r["path"] for r in rows] == [
        "enertef.eu/service-9.html",
        "enertef.eu/service-7.html",
        "deliverables/D1.pdf",
    ]
    assert rows[0]["source_url"] == "https://enertef.eu/service/details/9"
    assert [s["id"] for s in build_catalogue(tmp_path)] == [9, 7]


def test_write_corpus_rejects_foreign_manifest(tmp_path: Path) -> None:
    (tmp_path / "sources.csv").write_text("path,url\n")
    with pytest.raises(FetchError, match="columns must be"):
        write_corpus(tmp_path, {7: _page(sid=7)})
    assert not (tmp_path / "enertef.eu").exists()


SHA = "a" * 40


def _linked(sid: int, repo: str) -> str:
    """A service page whose GitHub field links repo."""
    link = f'<div class="field field--name-field-link"><div class="field__item"><a href="{repo}">GH</a></div></div>'
    return _page(sid=sid).replace("</article>", f"{link}</article>")


def _github(repos: dict[str, dict[str, str]], fail: str | None = None) -> httpx.Client:
    """Fake github.com (git refs) and raw.githubusercontent.com: {owner/repo: {file name: text}}."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if fail and fail in url:
            return httpx.Response(503)
        if request.url.host == "github.com":
            repo = request.url.path.strip("/").removesuffix(".git/info/refs")
            if repo not in repos:
                return httpx.Response(401)
            return httpx.Response(200, content=f"0000015a{SHA} HEAD\x00multi_ack\n".encode())
        owner, name, commit, file = request.url.path.strip("/").split("/", 3)
        text = repos.get(f"{owner}/{name}", {}).get(file)
        return httpx.Response(200, text=text) if commit == SHA and text is not None else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_readmes_follow_the_service_pages(tmp_path: Path) -> None:
    pages = {
        7: _linked(7, "https://github.com/ENERTEF/wind"),
        9: _linked(9, "https://github.com/ENERTEF/wind/"),  # two services, one repository
        12: _linked(12, "https://github.com/ENERTEF/heat.git"),
        13: _linked(13, "https://gitlab.com/ENERTEF/x"),
        14: _linked(14, "https://github.com/ENERTEF/gone"),
        15: _linked(15, "https://github.com/someone/fork"),
    }
    repos, notes = repositories(pages)
    assert repos == {"ENERTEF/wind": [7, 9], "ENERTEF/heat": [12], "ENERTEF/gone": [14]}
    assert notes == [
        "service 13: https://gitlab.com/ENERTEF/x is not a GitHub repository link; skipped",
        "service 15: https://github.com/someone/fork is outside the ENERTEF organisation; README not fetched",
    ]

    # a previous run saved ENERTEF/gone (its README is gone now) and ENERTEF/old (no longer linked)
    for repo in ("ENERTEF/gone", "ENERTEF/old"):
        (tmp_path / "github.com" / repo).mkdir(parents=True)
        (tmp_path / "github.com" / repo / "README.md").write_text("old")
    (tmp_path / "sources.csv").write_text(
        "path,source_url,kind,services\n"
        "github.com/ENERTEF/gone/README.md,https://github.com/ENERTEF/gone/blob/b/README.md,readme,3\n"
        "github.com/ENERTEF/old/README.md,https://github.com/ENERTEF/old/blob/b/README.md,readme,5\n"
    )

    site = _github({"ENERTEF/wind": {"README.md": "# Wind"}, "ENERTEF/heat": {"README.rst": "Heat"}})
    readmes, more = fetch_readmes(site, repos, delay=0)
    assert more == ["ENERTEF/gone: repository not found, private or empty; no README saved"]
    write_corpus(tmp_path, pages)
    saved, dropped = write_readmes(tmp_path, readmes, repos)

    assert (saved, dropped) == (2, ["ENERTEF/gone", "ENERTEF/old"])
    rows = {r["path"]: r for r in _manifest(tmp_path) if r["kind"] == "readme"}
    assert rows == {
        "github.com/ENERTEF/heat/README.rst": {
            "path": "github.com/ENERTEF/heat/README.rst",
            "source_url": f"https://github.com/ENERTEF/heat/blob/{SHA}/README.rst",
            "kind": "readme",
            "services": "12",
            "found_in": "",
        },
        "github.com/ENERTEF/wind/README.md": {
            "path": "github.com/ENERTEF/wind/README.md",
            "source_url": f"https://github.com/ENERTEF/wind/blob/{SHA}/README.md",
            "kind": "readme",
            "services": "7;9",
            "found_in": "",
        },
    }
    assert (tmp_path / "github.com/ENERTEF/wind/README.md").read_text() == "# Wind"
    assert not (tmp_path / "github.com/ENERTEF/gone").exists()  # gone for a reason: no stale copy
    assert not (tmp_path / "github.com/ENERTEF/old").exists()
    catalogue = {s["id"]: s for s in build_catalogue(tmp_path)}
    assert sorted(catalogue) == [7, 9, 12, 13, 14, 15]
    assert catalogue[9]["readme"] == "# Wind"
    assert catalogue[9]["readme_url"] == f"https://github.com/ENERTEF/wind/blob/{SHA}/README.md"
    assert catalogue[12]["readme"] == "Heat"
    assert "readme" not in catalogue[14]


def test_sync_rejects_a_readme_from_outside_the_organisation(tmp_path: Path) -> None:
    write_corpus(tmp_path, {7: _page(sid=7)})
    (tmp_path / "github.com/someone/fork").mkdir(parents=True)
    (tmp_path / "github.com/someone/fork/README.md").write_text("# Fork")
    with (tmp_path / "sources.csv").open("a") as fh:
        url = f"https://github.com/someone/fork/blob/{SHA}/README.md"
        fh.write(f"github.com/someone/fork/README.md,{url},readme,7\n")
    with pytest.raises(SyncError, match="commit-pinned ENERTEF README link"):
        build_catalogue(tmp_path)


def test_readme_fetch_fails_closed_on_server_errors() -> None:
    with pytest.raises(FetchError, match="HTTP 503"):
        fetch_readmes(_github({"ENERTEF/wind": {"README.md": "x"}}, fail="raw."), {"ENERTEF/wind": [7]}, delay=0)
