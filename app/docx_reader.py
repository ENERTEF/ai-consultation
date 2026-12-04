"""Read a DOCX deliverable into numbered sections, with the standard library only.

A DOCX is zipped XML, so headings, tables, captions and links are read as
the author wrote them, with no layout guessing. Sections follow the heading
styles (Word's ``heading N`` and the template's ``EnerTEF Heading N``) and
are numbered the way Word numbers them; the numbers are checked against the
document's own table of contents, because citations name them ("§3.1.2")
and a wrong number would send the reader to the wrong section. Of the
unnumbered front matter (``Heading - No TOC``: disclaimer, copyright,
document history, consortium, lists) only the executive summary is kept.
Tables become one line per row, cells separated by " | "; a hyperlink keeps
its text and adds its target.

Figures are captioned images: a caption paragraph ("Figure 12 - ...") and
the image paragraphs directly next to it. Deliverables put captions above
or below their images, even within one document, so a caption takes the
images on the one side that has them; a caption with images on both sides
waits until a neighbouring caption has claimed one side; two captions
competing for the same images get neither. Uncaptioned images (logos) and
formats a browser can't show (EMF, charts) are left out. Figures are shown
under their licence, read from the document's copyright message ("... licensed
under a Creative Commons ... (CC BY 4.0); a copy is available here: <link>");
a document that states none has no figures.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import BytesIO
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

_HEADING = re.compile(r"^(?:enertef )?heading (\d)$")
_FRONT_HEADING = "heading - no toc"
_FRONT_KEPT = {"executive summary"}
_SKIPPED_STYLES = re.compile(r"^(toc \d|toc heading|table of figures)$")
_CAPTION = re.compile(r"^(?:Figure|Fig\.)\s*(\d+)")
_IMAGE_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg"}
_LICENCE = re.compile(r"licensed under .*?\((CC BY[^)]*)\).*?(https://creativecommons\.org/licenses/\S+)")
_REFERENCE = re.compile(r"^D\d+\.\d+\s*[\u2013-]\s*\S")  # "D5.2 - Demonstration ...", with a hyphen or an en dash


class DocxError(ValueError):
    """The document can't be read reliably (e.g. its section numbers disagree with its table of contents)."""


@dataclass
class Section:
    number: str | None  # "3.1.2"; None for the executive summary
    path: list[str]  # headings from the chapter down, each with its number
    paragraphs: list[str] = field(default_factory=list)


@dataclass
class Figure:
    label: str  # "Figure 12"
    caption: str  # the caption paragraph as written
    section: str | None  # number of the section it is in, "4.1.2"
    images: list[tuple[str, bytes]]  # (media type, bytes); several when one caption covers several images
    licence: str  # as the document states it, "CC BY 4.0"
    licence_url: str


def _parse(z: zipfile.ZipFile, name: str) -> ET.Element:
    return ET.fromstring(z.read(name))  # noqa: S314 see the import


def _text(el: ET.Element, links: dict[str, str]) -> str:
    """Visible text of a paragraph: runs, tabs, breaks, link targets; not the fallback copy of a text box."""
    out: list[str] = []

    def walk(e: ET.Element) -> None:
        if e.tag == MC + "Fallback":
            return
        if e.tag == W + "t":
            out.append(e.text or "")
        elif e.tag == W + "tab":
            out.append(" ")
        elif e.tag == W + "br" and e.get(W + "type") != "page":
            out.append("\n")
        for child in e:
            walk(child)
        target = links.get(e.get(R + "id") or "") if e.tag == W + "hyperlink" else None
        if target and target not in "".join(out):
            out.append(f" ({target})")

    walk(el)
    return "".join(out).strip()


def _table(tbl: ET.Element, links: dict[str, str]) -> str:
    rows = []
    for tr in tbl.iter(W + "tr"):
        cells = [" ".join(t for p in tc.iter(W + "p") if (t := _text(p, links))) for tc in tr.findall(W + "tc")]
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _targets(rels: ET.Element, *, external: bool) -> dict[str, str]:
    """{relationship id: target} of the external links, or of the package parts (images)."""
    return {
        rid: target
        for r in rels
        if (r.get("TargetMode") == "External") == external and (rid := r.get("Id")) and (target := r.get("Target"))
    }


def read(raw: bytes) -> tuple[str | None, list[Section], list[Figure]]:
    """(title, sections, figures) of a DOCX; DocxError if its numbering can't be trusted."""
    with zipfile.ZipFile(BytesIO(raw)) as z:
        styles = {
            s.get(W + "styleId"): ((n.get(W + "val") if (n := s.find(W + "name")) is not None else None) or "").lower()
            for s in _parse(z, "word/styles.xml").iter(W + "style")
        }
        rels = _parse(z, "word/_rels/document.xml.rels")
        links = _targets(rels, external=True)
        media = _targets(rels, external=False)
        body = _parse(z, "word/document.xml").find(W + "body")
    if body is None:
        raise DocxError("no document body")

    def style(p: ET.Element) -> str:
        ps = p.find(f"{W}pPr/{W}pStyle")
        return styles.get(ps.get(W + "val"), "") if ps is not None else ""

    sections: list[Section] = []
    current: Section | None = None  # None: text is dropped (title page, unkept front matter)
    counters = [0] * 9
    stack: list[str] = []
    toc: list[str] = []
    # reading order of what matters for pairing figures: ("image", [rel ids]), ("caption", text), ("text", None)
    entries: list[tuple[str, object, Section | None]] = []

    def blocks(
        parent: ET.Element,
    ) -> Iterator[ET.Element]:  # paragraphs and tables in reading order, also inside content controls
        for child in parent:
            if child.tag in (W + "p", W + "tbl"):
                yield child
            elif child.tag == W + "sdt" and (content := child.find(W + "sdtContent")) is not None:
                yield from blocks(content)

    for block in blocks(body):
        if block.tag == W + "tbl":
            if current is not None and (text := _table(block, links)):
                current.paragraphs.append(text)
            entries.append(("text", None, current))
            continue
        name, text = style(block), _text(block, links)
        if _SKIPPED_STYLES.match(name):
            if name.startswith("toc ") and (m := re.match(r"\d+(?:\.\d+)*", text)):
                toc.append(m[0])
            continue
        if entry := _entry(block, text, current):
            entries.append(entry)
        if (m := _HEADING.match(name)) and text:
            level = int(m[1])
            counters[level - 1] += 1
            counters[level:] = [0] * (9 - level)
            number = ".".join(str(c) for c in counters[:level])
            stack[level - 1 :] = [f"{number} {text}"]
            current = Section(number, list(stack))
            sections.append(current)
        elif name == _FRONT_HEADING and text:
            current = Section(None, [text]) if text.lower() in _FRONT_KEPT else None
            if current:
                sections.append(current)
        elif current is not None and text:
            current.paragraphs.append(text)

    _check_numbers([s.number for s in sections if s.number], toc)
    return _title(body, links), sections, _figures(raw, entries, media, _licence(body, links))


def _entry(p: ET.Element, text: str, section: Section | None) -> tuple[str, object, Section | None] | None:
    """What a paragraph is for pairing figures: images, a caption, or other text (None if empty)."""
    if rids := [b.get(R + "embed") for b in p.iter(A + "blip") if b.get(R + "embed")]:
        return ("image", rids, section)
    if _CAPTION.match(text):
        return ("caption", text, section)
    return ("text", None, section) if text else None


def _licence(body: ET.Element, links: dict[str, str]) -> tuple[str, str] | None:
    """(name, link) of the licence the document states for itself, or None."""
    for p in body.iter(W + "p"):
        if m := _LICENCE.search(_text(p, links)):
            return m[1].strip(), m[2].rstrip(".,;)")
    return None


def _figures(
    raw: bytes, entries: list[tuple[str, object, Section | None]], media: dict, licence: tuple[str, str] | None
) -> list[Figure]:
    """The paired captions that have images a browser can show, inside a kept section; none without a licence."""
    if licence is None:
        return []
    figures = []
    with zipfile.ZipFile(BytesIO(raw)) as z:
        for cap, image_entries in sorted(_pair(entries).items()):
            caption, section = str(entries[cap][1]), entries[cap][2]
            images = []
            for i in image_entries:
                rids = entries[i][1]
                for rid in rids if isinstance(rids, list) else []:
                    target = media.get(rid) or ""
                    if kind := _IMAGE_TYPES.get(target.rsplit(".", 1)[-1].lower()):
                        images.append((kind, z.read("word/" + target.removeprefix("/word/").lstrip("/"))))
            if images and section is not None and (m := _CAPTION.match(caption)):
                figures.append(Figure(f"Figure {m[1]}", caption, section.number, images, *licence))
    return figures


def _pair(entries: list[tuple[str, object, Section | None]]) -> dict[int, list[int]]:
    """{caption entry: its image entries}: the images directly above or below, on one side only."""

    def run(i: int, step: int) -> list[int]:
        out, j = [], i + step
        while 0 <= j < len(entries) and entries[j][0] == "image":
            out.append(j)
            j += step
        return out

    captions = [i for i, e in enumerate(entries) if e[0] == "caption"]
    sides = {i: (run(i, -1), run(i, 1)) for i in captions}
    single = {i: b or a for i, (b, a) in sides.items() if bool(b) != bool(a)}
    contested = {i for i in single for k in single if k != i and set(single[i]) & set(single[k])}
    result: dict[int, list[int]] = {}
    claimed: set[int] = set()
    changed = True
    while changed:  # a claim can leave a neighbouring caption with images on one side only
        changed = False
        for i in captions:
            if i in result or i in contested:
                continue
            before, after = ([j for j in side if j not in claimed] for side in sides[i])
            if bool(before) != bool(after):
                result[i] = before or after
                claimed.update(result[i])
                changed = True
    return result


def _title(body: ET.Element, links: dict[str, str]) -> str | None:
    """The first paragraph that starts with a deliverable number, as written; text boxes included."""
    for p in body.iter(W + "p"):  # a title page's text boxes are paragraphs nested in another paragraph
        if _REFERENCE.match(text := _text(p, links)):
            return text
    return None


def _check_numbers(numbers: list[str], toc: list[str]) -> None:
    """The numbers counted from the headings must be the table of contents', down to its depth."""
    if not toc:
        return  # nothing to check against; the counted numbers stand
    depth = max(n.count(".") for n in toc)
    counted = [n for n in numbers if n.count(".") <= depth]
    if counted != toc:
        at = next(
            (i for i, (a, b) in enumerate(zip(counted, toc, strict=False)) if a != b), min(len(counted), len(toc))
        )
        raise DocxError(
            f"section numbers differ from the table of contents at entry {at + 1} "
            f"({len(counted)} headings, {len(toc)} entries); refresh the table of contents in Word"
        )
