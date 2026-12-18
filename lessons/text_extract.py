"""Reading an uploaded lesson file (D/F2 S2; owner Q2 A revised, 2026-11-28).

Lesson upload is zero-credit (BE-D-03): nothing here reaches a model. A
Word (.docx) or PDF file is turned into the same ProseMirror document the
assignment editor uses, keeping the teacher's own words and formatting:
headings, bullet and numbered lists, tables, bold and italic. There is no
fixed lesson structure (research/UPLOAD_HANDLING.md): structure is whatever
headings the teacher wrote.

- Word goes through mammoth (>= 1.11.0: CVE-2025-11849 let older versions
  read server files through an external image link). Our image handler never
  reads image bytes; it only counts pictures.
- Word equations (Office Math) are read before mammoth, which has none:
  each becomes LaTeX in the text the way AI lessons store math, $...$
  inline and $$...$$ display (lessons/omml.py; owner 2026-12-02, SM ruling
  A 2026-12-03). One the converter does not know keeps its own characters,
  and a math problem never fails the upload. A file with no equations
  reaches mammoth byte for byte as it was uploaded.
- PDF goes through PyMuPDF. A PDF has no headings or lists, only positioned
  text, so they are inferred: text clearly larger than the body is a
  heading, lines starting with a bullet or "1." are list items, ruled tables
  are found with `find_tables`, and a line repeated in the top or bottom band
  of most pages (a page header or footer) is dropped. Anything else is a
  plain paragraph, so a strange layout degrades to text, never to an error.
- Pictures are not imported in v1 (W21): the count is returned.
- A file with no text at all (a scan, a photo) is refused (W5).

The bytes decide the type, never the file name or the declared type.
Everything goes through the shared sanitizer and converter
(assignments/prosemirror_converter.py) before it is returned.
"""

from __future__ import annotations

import html
import io
import logging
import math
import re
import secrets
import zipfile
from collections import Counter
from dataclasses import dataclass

import fitz
import mammoth
from lxml import etree

from assignments.prosemirror_converter import html_to_prosemirror_json
from AutoGrader import word_files
from AutoGrader.reason_codes import LESSON_VARIANT, NO_REMEDIATION, CodedError
from AutoGrader.uploads import max_upload_size_bytes

from . import latex_math, omml

logger = logging.getLogger(__name__)

#: Same page limit as the assignment PDF reader (ai_processor PDFService).
MAX_PDF_PAGES = 300
#: A .docx is a zip. Its unpacked size and entry count are checked from the
#: zip directory before anything is unpacked (zip bomb guard). One copy,
#: shared with Word uploads for assignments and answers.
MAX_UNZIPPED_BYTES = word_files.MAX_UNZIPPED_BYTES
MAX_ZIP_ENTRIES = word_files.MAX_ZIP_ENTRIES

_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"
_DOCX_BODY = "word/document.xml"
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

#: Text at least this much larger than the body text is a heading.
_HEADING_RATIO = 1.25
#: A heading is a short line; a long large line is a pull quote or title page.
_HEADING_MAX_CHARS = 120
#: Top and bottom share of the page where headers and footers live.
_MARGIN_BAND = 0.1
#: Bullets as PDFs carry them: the Unicode ones, a middle dot (what a
#: base-14 font makes of U+2022), and the private-use Symbol and Wingdings
#: code points Word uses when it saves a bulleted list as PDF.
_BULLET = re.compile(
    "^[\u2022\u00b7\u25cf\u25aa\u25e6\u2023\u2043\uf0b7\uf0a7\uf076\uf0d8"
    "\\-\u2013*]\\s+"
)
_NUMBERED = re.compile(r"^\(?\d{1,3}[.)]\s+")
_BOLD_FLAG = 1 << 4
_ITALIC_FLAG = 1 << 1


@dataclass(frozen=True)
class ExtractedLesson:
    #: The ProseMirror document (sanitized), ready for the lesson service.
    content: dict
    #: Pictures found and not imported (W21 and the audit metadata).
    pictures_dropped: int


def extract_lesson(file_name: str, data: bytes) -> ExtractedLesson:
    """Read one uploaded lesson file. Raises CodedError on refusal:
    FILE_EMPTY, FILE_TOO_LARGE (bytes or pages), FILE_TYPE_UNSUPPORTED (W3),
    FILE_UNREADABLE, LESSON_FILE_NO_TEXT (W5)."""
    if not data:
        raise CodedError("FILE_EMPTY", params={"file_name": file_name})
    limit = max_upload_size_bytes()
    if len(data) > limit:
        raise CodedError(
            "FILE_TOO_LARGE",
            params={
                "file_name": file_name,
                "actual": len(data),
                "limit": limit,
                "dimension": "bytes",
            },
            display={"actual": _megabytes(len(data)), "limit": _megabytes(limit)},
        )
    if data.startswith(_PDF_MAGIC):
        body, text, pictures = _read_pdf(file_name, data)
    elif data.startswith(_ZIP_MAGIC) and _is_docx(data):
        body, text, pictures = _read_docx(file_name, data)
    else:
        raise CodedError(
            "FILE_TYPE_UNSUPPORTED",
            params={"file_name": file_name},
            variant=LESSON_VARIANT,
            remediation=NO_REMEDIATION,
        )
    if not text.strip():
        raise CodedError("LESSON_FILE_NO_TEXT")
    try:
        content = html_to_prosemirror_json(body)
    except (ValueError, RuntimeError) as exc:
        raise _unreadable(file_name) from exc
    if not _has_text(content):
        raise CodedError("LESSON_FILE_NO_TEXT")
    return ExtractedLesson(content=content, pictures_dropped=pictures)


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def _unreadable(file_name: str) -> CodedError:
    return CodedError("FILE_UNREADABLE", params={"file_name": file_name})


def _has_text(node: dict) -> bool:
    if node.get("type") == "text" and (node.get("text") or "").strip():
        return True
    return any(_has_text(child) for child in node.get("content", []) or [])


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------


def _is_docx(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return _DOCX_BODY in archive.namelist()
    except zipfile.BadZipFile:
        return False


class _PictureCounter:
    """mammoth's image converter. Counts pictures and returns no attributes,
    so the <img> has no src and the sanitizer drops it. It never calls
    `image.open()`: no image bytes are read, embedded or external."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, image) -> dict:
        self.count += 1
        return {}


def _read_docx(file_name: str, data: bytes) -> tuple[str, str, int]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES or (
            sum(entry.file_size for entry in entries) > MAX_UNZIPPED_BYTES
        ):
            raise _unreadable(file_name)
    data, equations = _equations_as_text(data)
    counter = _PictureCounter()
    try:
        result = mammoth.convert_to_html(
            io.BytesIO(data), convert_image=mammoth.images.img_element(counter)
        )
        raw_text = mammoth.extract_raw_text(io.BytesIO(data)).value
    except Exception as exc:  # any parser failure is "we couldn't read it"
        raise _unreadable(file_name) from exc
    body = result.value
    for token, value in equations.items():
        body = body.replace(token, html.escape(value, quote=False))
        raw_text = raw_text.replace(token, value)
    return body, raw_text, counter.count


def _equations_as_text(data: bytes) -> tuple[bytes, dict[str, str]]:
    """`data` with each Word equation replaced by a placeholder run, and
    the text each placeholder stands for. No equations: `data` unchanged.
    Anything wrong here leaves the file as uploaded (equations then drop, as
    before), so the upload never fails over math."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            body = archive.read(_DOCX_BODY)
            if b"oMath" not in body:
                return data, {}
            parser = etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                load_dtd=False,
                huge_tree=False,
            )
            root = etree.fromstring(body, parser)
            equations = _replace_equations(root)
            if not equations:
                return data, {}
            # The root alone: no DOCTYPE goes on, and no entity is left.
            new_body = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True
            )
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
                for entry in archive.infolist():
                    payload = (
                        new_body
                        if entry.filename == _DOCX_BODY
                        else archive.read(entry)
                    )
                    target.writestr(entry, payload)
    except Exception as exc:
        logger.info("Lesson upload: equations not read: %s", type(exc).__name__)
        return data, {}
    return out.getvalue(), equations


def _replace_equations(root) -> dict[str, str]:
    for entity in list(root.iter(etree.Entity)):
        _remove_keeping_tail(entity)
    nonce = secrets.token_hex(8)
    found: dict[str, str] = {}
    math_para = f"{{{omml.M}}}oMathPara"
    targets = [
        element
        for element in root.iter(math_para, f"{{{omml.M}}}oMath")
        if element.tag == math_para or element.getparent().tag != math_para
    ]
    for index, element in enumerate(targets):
        token = f"GAPEQ{nonce}X{index}Y"
        if element.tag == math_para:
            parts = [c for c in element if c.tag == f"{{{omml.M}}}oMath"]
            value = " ".join(_formula_text(part, display=True) for part in parts)
        else:
            value = _formula_text(element, display=False)
        found[token] = value
        run = etree.Element(f"{{{_W}}}r")
        text = etree.SubElement(run, f"{{{_W}}}t")
        text.text = token
        run.tail = element.tail
        element.getparent().replace(element, run)
    return found


def _formula_text(element, display: bool) -> str:
    """The text one equation becomes: math the lesson reads back as math,
    or the equation's own characters."""
    try:
        latex = omml.equation_latex(element)
        if latex:
            if display:
                if latex_math.segments(f"$${latex}$$") == [("display", latex)]:
                    return f"$${latex}$$"
            else:
                for candidate in (latex, "{}" + latex):
                    if latex_math.segments(f"${candidate}$") == [("inline", candidate)]:
                        return f"${candidate}$"
    except Exception as exc:  # whatever is wrong, the characters stay
        logger.info("Lesson upload: an equation stays text: %s", type(exc).__name__)
    return omml.equation_text(element)


def _remove_keeping_tail(node) -> None:
    parent = node.getparent()
    if node.tail:
        previous = node.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + node.tail
        else:
            parent.text = (parent.text or "") + node.tail
    parent.remove(node)


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


@dataclass
class _Line:
    page: int
    y: float
    order: int
    block: int
    text: str
    html: str
    size: float
    in_margin: bool


def _read_pdf(file_name: str, data: bytes) -> tuple[str, str, int]:
    try:
        document = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise _unreadable(file_name) from exc
    try:
        if document.needs_pass or document.page_count == 0:
            raise _unreadable(file_name)
        if document.page_count > MAX_PDF_PAGES:
            raise CodedError(
                "FILE_TOO_LARGE",
                params={
                    "file_name": file_name,
                    "actual": document.page_count,
                    "limit": MAX_PDF_PAGES,
                    "dimension": "pages",
                },
                display={
                    "actual": f"{document.page_count} pages",
                    "limit": f"{MAX_PDF_PAGES} pages",
                },
            )
        try:
            lines, tables, pictures = _collect_pdf(document)
        except CodedError:
            raise
        except Exception as exc:
            raise _unreadable(file_name) from exc
        page_count = document.page_count
    finally:
        document.close()
    lines = _drop_repeated_margins(lines, page_count)
    text = " ".join(line.text for line in lines) + " ".join(
        cell for _, _, rows in tables for row in rows for cell in row
    )
    return _pdf_html(lines, tables), text, pictures


def _collect_pdf(document):
    lines: list[_Line] = []
    tables: list[tuple[int, float, list[list[str]]]] = []
    pictures = 0
    order = 0
    for page_number, page in enumerate(document):
        pictures += len(page.get_images())
        height = page.rect.height or 1
        boxes = []
        if page.get_drawings():
            for table in page.find_tables().tables:
                rows = [
                    [(cell or "").strip() for cell in row] for row in table.extract()
                ]
                if rows and any(any(row) for row in rows):
                    boxes.append(fitz.Rect(table.bbox))
                    tables.append((page_number, table.bbox[1], rows))
        for block_number, block in enumerate(page.get_text("dict")["blocks"]):
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                spans = [s for s in line["spans"] if s["text"].strip()]
                if not spans:
                    continue
                box = fitz.Rect(line["bbox"])
                centre = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
                if any(centre in table_box for table_box in boxes):
                    continue
                text = "".join(s["text"] for s in line["spans"]).strip()
                order += 1
                lines.append(
                    _Line(
                        page=page_number,
                        y=box.y0,
                        order=order,
                        block=block_number,
                        text=text,
                        html=_spans_html(line["spans"]),
                        size=max(s["size"] for s in spans),
                        in_margin=(
                            box.y1 < height * _MARGIN_BAND
                            or box.y0 > height * (1 - _MARGIN_BAND)
                        ),
                    )
                )
    return lines, tables, pictures


def _spans_html(spans) -> str:
    parts = []
    for span in spans:
        piece = html.escape(span["text"])
        if not span["text"].strip():
            parts.append(piece)
            continue
        font = (span.get("font") or "").lower()
        if span["flags"] & _ITALIC_FLAG or "italic" in font or "oblique" in font:
            piece = f"<em>{piece}</em>"
        if span["flags"] & _BOLD_FLAG or "bold" in font:
            piece = f"<strong>{piece}</strong>"
        parts.append(piece)
    return "".join(parts).strip()


def _margin_key(text: str) -> str:
    return re.sub(r"\d+", "#", text.strip().lower())


def _drop_repeated_margins(lines: list[_Line], page_count: int) -> list[_Line]:
    if page_count < 2:
        return lines
    pages_with = Counter(
        key
        for key in {
            (line.page, _margin_key(line.text)) for line in lines if line.in_margin
        }
    )
    per_key = Counter(key for _, key in pages_with)
    needed = max(2, math.ceil(page_count * 0.6))
    repeated = {key for key, count in per_key.items() if count >= needed}
    return [
        line
        for line in lines
        if not (line.in_margin and _margin_key(line.text) in repeated)
    ]


def _body_size(lines: list[_Line]) -> float:
    weights: Counter = Counter()
    for line in lines:
        weights[round(line.size)] += len(line.text)
    return float(weights.most_common(1)[0][0]) if weights else 0.0


def _pdf_html(lines: list[_Line], tables) -> str:
    body = _body_size(lines)
    heading_sizes = sorted(
        {
            round(line.size)
            for line in lines
            if body
            and line.size >= body * _HEADING_RATIO
            and len(line.text) <= _HEADING_MAX_CHARS
        },
        reverse=True,
    )
    level_of = {size: min(index + 1, 3) for index, size in enumerate(heading_sizes)}

    items: list[tuple[int, float, int, _Line | list[list[str]]]] = []
    for line in lines:
        items.append((line.page, line.y, line.order, line))
    for index, (page, y, rows) in enumerate(tables):
        items.append((page, y, -1 - index, rows))
    items.sort(key=lambda item: (item[0], item[1], item[2]))

    out: list[str] = []
    paragraph: list[str] = []
    paragraph_key = None
    list_kind = None

    def close_paragraph():
        nonlocal paragraph, paragraph_key
        if paragraph:
            out.append(f"<p>{' '.join(paragraph)}</p>")
        paragraph, paragraph_key = [], None

    def close_list():
        nonlocal list_kind
        if list_kind:
            out.append(f"</{list_kind}>")
        list_kind = None

    for page, _, _, payload in items:
        if not isinstance(payload, _Line):
            close_paragraph()
            close_list()
            out.append(_table_html(payload))
            continue
        line = payload
        level = level_of.get(round(line.size))
        if level:
            close_paragraph()
            close_list()
            out.append(f"<h{level}>{html.escape(line.text)}</h{level}>")
            continue
        match = _BULLET.match(line.text)
        wanted = "ul"
        if match is None:
            match = _NUMBERED.match(line.text)
            wanted = "ol"
        if match is not None:
            close_paragraph()
            if list_kind != wanted:
                close_list()
                out.append(f"<{wanted}>")
                list_kind = wanted
            marker = match.group(0)
            out.append(f"<li><p>{_strip_marker(line.html, marker)}</p></li>")
            continue
        close_list()
        key = (page, line.block)
        if paragraph and key != paragraph_key:
            close_paragraph()
        paragraph.append(line.html)
        paragraph_key = key
    close_paragraph()
    close_list()
    return "".join(out)


def _strip_marker(line_html: str, marker: str) -> str:
    """Remove the bullet or number from the line's html, keeping its marks."""
    escaped = html.escape(marker.strip())
    index = line_html.find(escaped)
    if index == -1:
        return line_html
    return (
        (line_html[:index] + line_html[index + len(escaped) :])
        .replace("<strong></strong>", "")
        .replace("<em></em>", "")
        .strip()
    )


def _table_html(rows: list[list[str]]) -> str:
    body = "".join(
        "<tr>"
        + "".join(f"<td><p>{html.escape(cell)}</p></td>" for cell in row)
        + "</tr>"
        for row in rows
    )
    return f"<table>{body}</table>"
