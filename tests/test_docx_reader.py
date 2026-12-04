"""DOCX reader: sections, numbering checked against the table of contents, front matter, tables, links, figures."""

from __future__ import annotations

import zipfile
from io import BytesIO

import pytest

from app.document_ingest import docx_chunks
from app.docx_reader import DocxError, read

_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
)
_MEDIA = {"rId1": ("media/one.png", b"one"), "rId2": ("media/two.jpeg", b"two"), "rId3": ("media/chart.emf", b"emf")}
_STYLES = {"H1": "heading 1", "H2": "EnerTEF Heading 2", "Front": "Heading - No TOC", "TOC1": "toc 1", "TOC2": "toc 2"}


def _p(text: str, style: str | None = None) -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"


def _docx(*blocks: str, extra_styles: str = "") -> bytes:
    styles = extra_styles + "".join(
        f'<w:style w:styleId="{i}"><w:name w:val="{n}"/></w:style>' for i, n in _STYLES.items()
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId9" TargetMode="External" Target="https://github.com/ENERTEF/wave"/>'
        + "".join(f'<Relationship Id="{i}" Target="{t}"/>' for i, (t, _) in _MEDIA.items())
        + "</Relationships>"
    )
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/styles.xml", f"<w:styles {_NS}>{styles}</w:styles>")
        z.writestr("word/_rels/document.xml.rels", rels)
        for target, data in _MEDIA.values():
            z.writestr(f"word/{target}", data)
        z.writestr("word/document.xml", f"<w:document {_NS}><w:body>{''.join(blocks)}</w:body></w:document>")
    return buf.getvalue()


_TITLE_PAGE = (
    "<w:p><w:r><mc:AlternateContent><mc:Choice><w:txbxContent>"
    + _p("D5.9 - Wave services (1st cycle)")
    + "</w:txbxContent></mc:Choice><mc:Fallback><w:txbxContent>"
    + _p("D5.9 - Wave services (1st cycle)")
    + "</w:txbxContent></mc:Fallback></mc:AlternateContent></w:r></w:p>"
)
_BODY = [
    _p("Document History", "Front"),
    _p("V0.1 by someone"),
    _p("Executive Summary", "Front"),
    _p("This report covers the wave service."),
    _p("1 Introduction 3", "TOC1"),
    _p("2 TEF RES 4", "TOC1"),
    _p("2.1 Wave forecasting 4", "TOC2"),
    _p("Introduction", "H1"),
    _p("Scope."),
    _p("TEF RES", "H1"),
    _p("Wave forecasting", "H2"),
    '<w:p><w:hyperlink r:id="rId9"><w:r><w:t>Repository</w:t></w:r></w:hyperlink></w:p>',
    "<w:tbl><w:tr><w:tc>" + _p("Metric") + "</w:tc><w:tc>" + _p("MAE") + "</w:tc></w:tr>"
    "<w:tr><w:tc>" + _p("Wave height") + "</w:tc><w:tc>" + _p("0.12 m") + "</w:tc></w:tr></w:tbl>",
]


def test_sections_numbered_and_front_matter_trimmed() -> None:
    title, sections, _ = read(_docx(_TITLE_PAGE, *_BODY))
    assert title == "D5.9 - Wave services (1st cycle)"  # found in the text box, its fallback copy not read twice
    assert [(s.number, s.path) for s in sections] == [
        (None, ["Executive Summary"]),  # kept; the document history is not
        ("1", ["1 Introduction"]),
        ("2", ["2 TEF RES"]),
        ("2.1", ["2 TEF RES", "2.1 Wave forecasting"]),  # the template's own heading style counts too
    ]
    assert sections[3].paragraphs == [
        "Repository (https://github.com/ENERTEF/wave)",
        "Metric | MAE\nWave height | 0.12 m",
    ]


def test_chunks_cite_the_section_number() -> None:
    _, chunks, _ = docx_chunks(_docx(_TITLE_PAGE, *_BODY))
    assert [(c.anchor, c.heading_path) for c in chunks] == [
        (None, "Executive Summary"),
        ("§1", "1 Introduction"),
        ("§2.1", "2 TEF RES > 2.1 Wave forecasting"),  # "2 TEF RES" alone has no text: no chunk
    ]
    assert chunks[2].text.startswith("2.1 Wave forecasting\n\nRepository")


def test_numbers_that_disagree_with_the_table_of_contents_stop_the_read() -> None:
    stale_toc = [b.replace("2.1 Wave forecasting 4", "2.2 Wave forecasting 4") for b in _BODY]
    with pytest.raises(DocxError, match="table of contents"):
        read(_docx(*stale_toc))


def _img(rid: str) -> str:
    return f'<w:p><w:r><w:drawing><a:blip r:embed="{rid}"/></w:drawing></w:r></w:p>'


_COPYRIGHT = _p("Copyright Message", "Front") + _p(
    "This report, if not confidential, is licensed under a Creative Commons Attribution 4.0 International"
    " License (CC BY 4.0); a copy is available here: https://creativecommons.org/licenses/by/4.0/."
    " You are free to share"
)


def test_captions_take_the_images_on_their_one_side() -> None:
    _, sections, figures = read(
        _docx(
            _COPYRIGHT,
            _img("rId1"),  # a logo before any section: no caption, left out
            _p("Results", "H1"),
            _p("Figure 1 - Caption above"),
            _img("rId1"),
            _p("Text."),
            _img("rId2"),
            _p("Figure 2 - Caption below"),
            _p("Text."),
            _img("rId1"),
            _p("Figure 3 - Images on both sides, until Figure 4 takes the one below"),
            _img("rId2"),
            _p("Figure 4 - Caption below"),
            _p("Text."),
            _p("Figure 5 - An EMF chart"),
            _img("rId3"),
        )
    )
    assert [(f.label, f.section, f.images) for f in figures] == [
        ("Figure 1", "1", [("image/png", b"one")]),
        ("Figure 2", "1", [("image/jpeg", b"two")]),
        ("Figure 3", "1", [("image/png", b"one")]),
        ("Figure 4", "1", [("image/jpeg", b"two")]),
    ]  # Figure 5: a browser can't show EMF
    assert "Figure 2 - Caption below" in sections[0].paragraphs  # captions stay in the text, so passages find them
    assert {(f.licence, f.licence_url) for f in figures} == {
        ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/")
    }


def test_no_licence_statement_no_figures() -> None:
    _, _, figures = read(_docx(_p("Results", "H1"), _p("Figure 1 - Caption above"), _img("rId1")))
    assert figures == []  # an image is shown only under the licence its document states


def test_a_style_without_a_name_value_does_not_stop_the_read() -> None:
    nameless = '<w:style w:styleId="Odd"><w:name/></w:style>'  # seen in hand-edited templates
    _, sections, _ = read(_docx(_p("Results", "H1"), _p("Text.", "Odd"), extra_styles=nameless))
    assert [(s.number, s.paragraphs) for s in sections] == [("1", ["Text."])]
