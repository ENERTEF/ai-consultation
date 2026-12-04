"""Following README links one hop (app.readme_links), against a fake web (httpx.MockTransport, no network)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import httpx
import pytest

from app.catalogue_fetch import Readme, write_corpus, write_readmes
from app.catalogue_sync import build_catalogue
from app.readme_links import FetchError, Target, classify, fetch_linked, links
from tests.test_catalogue_sync import _page

SHA = "a" * 40
REPO = "ENERTEF/wind"
W = "github.com/ENERTEF/wind"


def _target(link: str) -> tuple[str, str, bool] | str | None:
    t = classify(link, REPO, SHA, "README.md")
    return (t.kind, t.path, t.general) if isinstance(t, Target) else t


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        ("docs/Technical%20Description.md", ("repo_file", f"{W}/docs/Technical Description.md", False)),
        ("./report.pdf#results", ("repo_file", f"{W}/report.pdf", False)),
        ("https://github.com/ENERTEF/wind/blob/main/eval.ipynb", ("repo_file", f"{W}/eval.ipynb", False)),
        ("https://raw.githubusercontent.com/enertef/WIND/dev/a.md", ("repo_file", f"{W}/a.md", False)),
        ("README.md", None),  # the README itself
        ("model.py", None),  # code
        ("../other/x.md", None),  # leaves the repository
        ("https://github.com/ENERTEF/wind/tree/main/docs", None),  # a directory
        ("#usage", None),
        ("mailto:a@example.eu", None),
        ("https://zenodo.org/records/7033914", ("zenodo_record", "zenodo.org/7033914/record.json", False)),
        ("https://doi.org/10.5281/zenodo.7033914", ("zenodo_record", "zenodo.org/7033914/record.json", False)),
        ("https://arxiv.org/pdf/2101.00001v2.pdf", ("arxiv_abstract", "arxiv.org/2101.00001.xml", False)),
        ("https://cordis.europa.eu/project/id/1", ("cordis_page", "cordis.europa.eu/project/id/1.html", True)),
        ("https://cordis.europa.eu/docs/d1.pdf", ("cordis_page", "cordis.europa.eu/docs/d1.pdf", False)),
        ("https://www.enertef.eu/about", ("web_page", "enertef.eu/pages/about.html", True)),
        ("https://enertef.eu/service/details/9", "enertef.eu service page, already in the catalogue; not fetched"),
        ("https://github.com/sensorlab/x", "is in another repository; not fetched"),
        ("https://huggingface.co/m", "linked, not fetched (huggingface.co is not on the allow-list)"),
    ],
)  # fmt: skip
def test_classify(link: str, expected: object) -> None:
    target = _target(link)
    if isinstance(expected, str):  # a note for the run report
        assert isinstance(target, str)
        assert target.startswith(link)
        assert target.endswith(expected)
    else:
        assert target == expected


def test_links_skip_images_and_code() -> None:
    text = (
        "[![ci](https://img.shields.io/x.svg)](https://ci.example.eu) ![plot](plot.png)\n"
        'See [the report](docs/r.md "title") and <https://zenodo.org/records/1>.\n'
        '<a href="notes.txt">notes</a>, https://arxiv.org/abs/2101.00001.\n'
        "[ref]: https://cordis.europa.eu/project/id/1\n"
        "```\nhttps://zenodo.org/records/2\n```\n"
    )
    assert links(text) == [
        "https://ci.example.eu",
        "docs/r.md",
        "https://cordis.europa.eu/project/id/1",
        "notes.txt",
        "https://zenodo.org/records/1",
        "https://arxiv.org/abs/2101.00001",
    ]


ZENODO = {
    "files": [
        {
            "key": "paper.pdf",
            "size": 10,
            "links": {"self": "https://zenodo.org/api/records/1/files/paper.pdf/content"},
        },
        {"key": "data.zip", "size": 10, "links": {"self": "https://zenodo.org/api/records/1/files/data.zip/content"}},
    ]
}
WEB = {
    f"https://raw.githubusercontent.com/ENERTEF/wind/{SHA}/docs/eval.md": "# Eval",
    "https://zenodo.org/api/records/1": json.dumps(ZENODO),
    "https://zenodo.org/api/records/1/files/paper.pdf/content": "%PDF",
    "https://export.arxiv.org/api/query?id_list=2101.00001": "<feed><entry><id>http://arxiv.org/abs/2101.00001v1</id>",
    "https://export.arxiv.org/api/query?id_list=2101.99999": "<feed></feed>",
    "https://enertef.eu/robots.txt": "User-agent: *\nDisallow: /admin/\n",
    "https://enertef.eu/about": "<html>About</html>",
}


def _web(fail: str | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if fail and fail in url:
            return httpx.Response(503)
        return httpx.Response(200, text=WEB[url]) if url in WEB else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _readme(text: str) -> Readme:
    return Readme("README.md", SHA, text.encode())


READMES = {
    "ENERTEF/wind": _readme(
        "[eval](docs/eval.md) [gone](docs/gone.md) https://zenodo.org/records/1 https://enertef.eu/about"
    ),
    "ENERTEF/heat": _readme(
        "https://doi.org/10.5281/zenodo.1 https://arxiv.org/abs/2101.00001v3 https://enertef.eu/about"
    ),
    "ENERTEF/grid": _readme("https://arxiv.org/abs/2101.99999 [site](https://enertef.eu/about)"),
}
REPOS = {"ENERTEF/wind": [7, 9], "ENERTEF/heat": [12], "ENERTEF/grid": [13]}


def test_linked_files_are_saved_once_with_their_services(tmp_path: Path) -> None:
    linked, notes = fetch_linked(_web(), READMES, REPOS, delay=0)
    by_path = {f.path: f for f in linked}
    assert {p: (f.kind, sorted(f.services), sorted(f.found_in)) for p, f in by_path.items()} == {
        "github.com/ENERTEF/wind/docs/eval.md": ("repo_file", [7, 9], ["github.com/ENERTEF/wind/README.md"]),
        "zenodo.org/1/record.json": (
            "zenodo_record",
            [7, 9, 12],  # two READMEs, one record
            ["github.com/ENERTEF/heat/README.md", "github.com/ENERTEF/wind/README.md"],
        ),
        "zenodo.org/1/paper.pdf": (
            "zenodo_file",
            [7, 9, 12],
            ["github.com/ENERTEF/heat/README.md", "github.com/ENERTEF/wind/README.md"],
        ),
        "arxiv.org/2101.00001.xml": ("arxiv_abstract", [12], ["github.com/ENERTEF/heat/README.md"]),
        "enertef.eu/pages/about.html": ("web_page", [], [f"github.com/ENERTEF/{r}/README.md" for r in ("grid", "heat", "wind")]),  # noqa: E501
    }  # fmt: skip
    assert by_path["github.com/ENERTEF/wind/docs/eval.md"].source_url == (
        f"https://github.com/ENERTEF/wind/blob/{SHA}/docs/eval.md"
    )
    assert by_path["arxiv.org/2101.00001.xml"].source_url == "https://arxiv.org/abs/2101.00001"
    assert f"https://github.com/ENERTEF/wind/blob/{SHA}/docs/gone.md: gone; not saved" in notes
    assert "https://arxiv.org/abs/2101.99999: no such arXiv paper; not saved" in notes
    assert "https://enertef.eu/about: linked from 3 repositories, probably boilerplate" in notes

    # a previous run saved a record that is no longer linked; a hand-added deliverable stays
    (tmp_path / "zenodo.org/5").mkdir(parents=True)
    (tmp_path / "zenodo.org/5/record.json").write_text("{}")
    (tmp_path / "deliverables").mkdir()
    (tmp_path / "deliverables/D1.pdf").write_text("pdf")
    (tmp_path / "sources.csv").write_text(
        "path,source_url,kind,services\n"
        "zenodo.org/5/record.json,https://zenodo.org/records/5,zenodo_record,7\n"
        "deliverables/D1.pdf,https://example.eu/D1.pdf,deliverable,7\n"
    )
    pages = {sid: _page(sid=sid) for sid in (7, 9, 12, 13)}
    write_corpus(tmp_path, pages)
    write_readmes(tmp_path, READMES, REPOS, linked)

    with (tmp_path / "sources.csv").open(newline="") as fh:
        rows = {r["path"]: r for r in csv.DictReader(fh)}
    assert "zenodo.org/5/record.json" not in rows
    assert not (tmp_path / "zenodo.org/5").exists()
    assert rows["deliverables/D1.pdf"]["kind"] == "deliverable"
    assert rows["zenodo.org/1/paper.pdf"]["services"] == "7;9;12"
    assert (
        rows["zenodo.org/1/paper.pdf"]["found_in"]
        == "github.com/ENERTEF/heat/README.md;github.com/ENERTEF/wind/README.md"
    )
    assert (tmp_path / "github.com/ENERTEF/wind/docs/eval.md").read_text() == "# Eval"
    assert sorted(s["id"] for s in build_catalogue(tmp_path)) == [7, 9, 12, 13]  # sync accepts the new rows


def test_link_fetch_fails_closed_on_server_errors() -> None:
    with pytest.raises(FetchError, match="HTTP 503"):
        fetch_linked(_web(fail="zenodo.org"), READMES, REPOS, delay=0)
