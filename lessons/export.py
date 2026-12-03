"""Lesson export to PDF and Word (D/F2 S5; BE-D-09, owner Q3 B and Q17 A).

Both formats come from the stored ProseMirror document through one
allow-list walk, so an export shows exactly what the editor shows and no
more (QA-D-05: a complete, readable artifact). Unknown node types keep
their text and lose their wrapper; unknown attributes are never copied.

- PDF: an HTML document rendered by the shared Chromium renderer
  (assignments/pdf_renderer.py) in the web process; it cannot run on the
  gevent worker (Q17 A). `ensure_capacity` refuses with PDFRendererBusy
  before any work when the renderer is full; the view turns that into a 503
  with Retry-After (W19). Images are kept as absolute http(s) links, the
  same rule assignment PDFs follow.
- Math: $...$ and $$...$$ in the text, and the editor's math nodes
  (attrs.latex), are typeset in the PDF and become editable equations in
  Word (lessons/latex_math.py). Money ("$5 or $6") stays text.
- Word: built with python-docx in memory. Word styles carry the structure
  (Title, Heading 1-6, List Bullet/Number 1-3, Quote, Table Grid), so the
  file stays editable. Images are left out: the server never fetches a
  remote URL to embed it.

There is deliberately no new label text here (no "Last edited by"): an
export is the lesson's own title and content, so it needs no new wording.
"""

from __future__ import annotations

import html
import io
import re
from urllib.parse import urlparse

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from assignments.pdf_renderer import ensure_capacity, render_html_to_pdf

from . import latex_math

_LINK_SCHEMES = ("http", "https", "mailto")
_IMAGE_SCHEMES = ("http", "https")
_ALIGNMENTS = ("left", "center", "right", "justify")
_MAX_SPAN = 100
#: Characters XML 1.0 cannot hold; python-docx refuses them.
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

_MARK_TAGS = (
    ("strong", "strong"),
    ("em", "em"),
    ("underline", "u"),
    ("strike", "s"),
    ("code", "code"),
    ("superscript", "sup"),
    ("subscript", "sub"),
)

_PAGE_CSS = """
body { font-family: Arial, Helvetica, sans-serif; font-size: 11pt;
       line-height: 1.45; color: #111; }
.lesson-title { font-size: 20pt; font-weight: bold; margin: 0 0 12pt; }
h1 { font-size: 17pt; } h2 { font-size: 14pt; } h3 { font-size: 12.5pt; }
h4, h5, h6 { font-size: 11.5pt; }
h1, h2, h3, h4, h5, h6 { margin: 14pt 0 6pt; page-break-after: avoid; }
p { margin: 0 0 6pt; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; }
th, td { border: 1px solid #888; padding: 4pt 6pt; vertical-align: top;
         text-align: left; }
th { background: #f0f0f0; }
tr { page-break-inside: avoid; }
blockquote { border-left: 3px solid #bbb; margin: 6pt 0; padding-left: 10pt; }
pre { font-family: "Courier New", monospace; white-space: pre-wrap; }
img { max-width: 100%; }
"""

_PDF_MARGINS = {"top": "2cm", "right": "2cm", "bottom": "2cm", "left": "2cm"}


#: Other names for the house node and mark names: what the first AI lessons
#: were saved with (bulletList, listItem, bold), and Tiptap's own defaults.
_HOUSE_NODES = {
    "bulletList": "bullet_list",
    "orderedList": "ordered_list",
    "listItem": "list_item",
    "codeBlock": "code_block",
    "horizontalRule": "horizontal_rule",
    "hardBreak": "hard_break",
    "tableRow": "table_row",
    "tableCell": "table_cell",
    "tableHeader": "table_header",
    **latex_math.NODE_ALIASES,
}
_HOUSE_MARKS = {"bold": "strong", "italic": "em"}


def house_names(node: dict) -> dict:
    """A copy of the document with every node and mark under its house name."""
    out = {**node, "type": _HOUSE_NODES.get(str(node.get("type")), node.get("type"))}
    if _marks(node):
        out["marks"] = [
            {**mark, "type": _HOUSE_MARKS.get(str(mark.get("type")), mark.get("type"))}
            for mark in _marks(node)
        ]
    if "content" in node:
        out["content"] = [house_names(child) for child in _children(node)]
    return out


def _children(node: dict) -> list[dict]:
    content = node.get("content") or []
    return [child for child in content if isinstance(child, dict)]


def _attrs(node: dict) -> dict:
    attrs = node.get("attrs")
    return attrs if isinstance(attrs, dict) else {}


def _safe_url(value, schemes) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in schemes:
        return ""
    if parsed.scheme.lower() != "mailto" and not parsed.netloc:
        return ""
    return candidate


def _span(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return min(max(number, 1), _MAX_SPAN)


def _heading_level(node: dict) -> int:
    try:
        level = int(_attrs(node).get("level", 1))
    except (TypeError, ValueError):
        level = 1
    return min(max(level, 1), 6)


def _alignment(node: dict) -> str:
    value = _attrs(node).get("textAlign")
    return value if value in _ALIGNMENTS else "left"


def _link_href(marks) -> str:
    for mark in marks:
        if mark.get("type") == "link":
            return _safe_url(_attrs(mark).get("href"), _LINK_SCHEMES)
    return ""


def _marks(node: dict) -> list[dict]:
    return [m for m in node.get("marks") or [] if isinstance(m, dict)]


# ---------------------------------------------------------------------------
# HTML (for the PDF)
# ---------------------------------------------------------------------------


def _plain(node: dict) -> str:
    if node.get("type") == "text":
        text = node.get("text")
        return text if isinstance(text, str) else ""
    return "".join(_plain(child) for child in _children(node))


def _title_is_first_heading(title: str, content: dict) -> bool:
    """An uploaded lesson usually starts with its own title as a heading;
    the export then shows it once, not twice."""
    blocks = _children(content)
    return bool(
        blocks
        and blocks[0].get("type") == "heading"
        and _plain(blocks[0]).strip().casefold() == (title or "").strip().casefold()
    )


def lesson_document_html(title: str, content: dict) -> str:
    """The whole HTML page for one lesson, every value escaped."""
    content = house_names(content) if isinstance(content, dict) else {}
    body = _html_children(content)
    safe_title = html.escape(title or "")
    banner = (
        ""
        if _title_is_first_heading(title, content)
        else f'<div class="lesson-title">{_html_math_text(title or "")}</div>'
    )
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f"<title>{safe_title}</title><style>{_PAGE_CSS}</style></head>"
        f"<body>{banner}{body}</body></html>"
    )


def _html_children(node: dict) -> str:
    return "".join(_html_node(child) for child in _children(node))


def _html_formula(latex: str, display: bool) -> str:
    """A formula for KaTeX, in an element of its own."""
    fence = "$$" if display else "$"
    return f"<span>{fence}{html.escape(latex, quote=False)}{fence}</span>"


def _html_math_text(text: str) -> str:
    """Escaped text with its formulas marked for KaTeX. KaTeX pairs dollar
    signs inside one text node only, so a dollar sign that is not math gets
    an element of its own and can never pair ("$5 or $6")."""
    return "".join(
        (
            html.escape(value, quote=False).replace("$", "<span>$</span>")
            if kind == "text"
            else _html_formula(value, kind == "display")
        )
        for kind, value in latex_math.segments(text)
    )


def _html_node(node: dict) -> str:
    kind = node.get("type")
    if kind in latex_math.NODES:
        latex = latex_math.node_latex(node)
        display = kind == latex_math.DISPLAY
        formula = _html_formula(latex, display) if latex else ""
        return f"<div>{formula}</div>" if formula and display else formula
    inner = _html_children(node)
    if kind == "text":
        return _html_text(node)
    if kind == "paragraph":
        align = _alignment(node)
        style = f' style="text-align:{align}"' if align != "left" else ""
        return f"<p{style}>{inner}</p>"
    if kind == "heading":
        level = _heading_level(node)
        return f"<h{level}>{inner}</h{level}>"
    if kind == "bullet_list":
        return f"<ul>{inner}</ul>"
    if kind == "ordered_list":
        start = _span(_attrs(node).get("order", 1)) if _attrs(node).get("order") else 1
        start_attr = f' start="{start}"' if start > 1 else ""  # noqa: B907
        return f"<ol{start_attr}>{inner}</ol>"
    if kind == "list_item":
        return f"<li>{inner}</li>"
    if kind == "blockquote":
        return f"<blockquote>{inner}</blockquote>"
    if kind == "code_block":
        return f"<pre>{html.escape(_plain(node), quote=False)}</pre>"
    if kind == "horizontal_rule":
        return "<hr>"
    if kind == "hard_break":
        return "<br>"
    if kind == "image":
        src = _safe_url(_attrs(node).get("src"), _IMAGE_SCHEMES)
        if not src:
            return ""
        alt = html.escape(str(_attrs(node).get("alt") or ""))
        return f'<img src="{html.escape(src)}" alt="{alt}">'  # noqa: B907
    if kind == "table":
        return f"<table><tbody>{inner}</tbody></table>"
    if kind == "table_row":
        return f"<tr>{inner}</tr>"
    if kind in ("table_cell", "table_header"):
        tag = "th" if kind == "table_header" else "td"
        spans = ""
        for name in ("colspan", "rowspan"):
            value = _span(_attrs(node).get(name, 1))
            if value > 1:
                spans += f' {name}="{value}"'  # noqa: B907
        return f"<{tag}{spans}>{inner}</{tag}>"
    # doc, and any type we do not know: keep the text, drop the wrapper.
    return inner


def _html_text(node: dict) -> str:
    text = node.get("text")
    if not isinstance(text, str):
        return ""
    marks = _marks(node)
    kinds = {mark.get("type") for mark in marks}
    # KaTeX leaves <code> alone, so code keeps its dollar signs as they are.
    out = html.escape(text, quote=False) if "code" in kinds else _html_math_text(text)
    for name, tag in _MARK_TAGS:
        if name in kinds:
            out = f"<{tag}>{out}</{tag}>"
    href = _link_href(marks)
    if href:
        out = f'<a href="{html.escape(href)}">{out}</a>'  # noqa: B907
    return out


def render_lesson_pdf(title: str, content: dict) -> bytes:
    """The lesson as PDF bytes. Raises PDFRendererBusy (before any work)
    when the shared renderer is full, and PDFRenderError on failure."""
    ensure_capacity()
    return render_html_to_pdf(
        lesson_document_html(title, content), margins=_PDF_MARGINS
    )


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------

_DOCX_ALIGN = {
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}


def _clean(text: str) -> str:
    return _XML_INVALID.sub("", text or "")


def _list_style(kind: str, depth: int) -> str:
    base = "List Bullet" if kind == "bullet_list" else "List Number"
    return base if depth <= 1 else f"{base} {min(depth, 3)}"


class _CellSink:
    """A table cell as a block container. A new cell already holds one
    empty paragraph; the first paragraph written reuses it."""

    def __init__(self, cell):
        self.cell = cell
        self.used_first = False

    def add_paragraph(self, text="", style=None):
        if not self.used_first:
            self.used_first = True
            paragraph = self.cell.paragraphs[0]
            if style:
                paragraph.style = style
            if text:
                paragraph.add_run(text)
            return paragraph
        return self.cell.add_paragraph(text, style=style)

    def add_table(self, rows, cols):
        self.used_first = True
        return self.cell.add_table(rows=rows, cols=cols)


def render_lesson_docx(title: str, content: dict) -> bytes:
    """The lesson as a Word (.docx) file, built in memory."""
    document = Document()
    content = house_names(content) if isinstance(content, dict) else {}
    if not _title_is_first_heading(title, content):
        document.add_paragraph(_clean(title or ""), style="Title")
    for child in _children(content):
        _docx_block(document, document, child, list_kind=None, depth=0, bold=False)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _docx_block(document, container, node, *, list_kind, depth, bold, style=None):
    kind = node.get("type")
    if kind == "paragraph":
        paragraph = container.add_paragraph(style=style)
        alignment = _DOCX_ALIGN.get(_alignment(node))
        if alignment is not None:
            paragraph.alignment = alignment
        _docx_inline(document, paragraph, node, bold=bold)
        return
    if kind == "heading":
        paragraph = container.add_paragraph(style=f"Heading {_heading_level(node)}")
        _docx_inline(document, paragraph, node, bold=bold)
        return
    if kind in ("bullet_list", "ordered_list"):
        for item in _children(node):
            _docx_list_item(document, container, item, kind, depth + 1, bold)
        return
    if kind == "blockquote":
        for child in _children(node):
            _docx_block(
                document,
                container,
                child,
                list_kind=None,
                depth=depth,
                bold=bold,
                style="Quote" if child.get("type") == "paragraph" else None,
            )
        return
    if kind == "code_block":
        paragraph = container.add_paragraph(style=style)
        _docx_inline(document, paragraph, node, bold=bold, code=True)
        return
    if kind == "horizontal_rule":
        container.add_paragraph()
        return
    if kind == "table":
        _docx_table(document, container, node)
        return
    if kind in ("text", "hard_break", "image", *latex_math.NODES):
        paragraph = container.add_paragraph(style=style)
        _docx_inline(document, paragraph, {"content": [node]}, bold=bold)
        return
    # Unknown wrapper: keep what is inside it.
    for child in _children(node):
        _docx_block(
            document, container, child, list_kind=list_kind, depth=depth, bold=bold
        )


def _docx_list_item(document, container, item, kind, depth, bold):
    first = True
    for child in _children(item):
        if child.get("type") in ("bullet_list", "ordered_list"):
            _docx_block(
                document, container, child, list_kind=kind, depth=depth, bold=bold
            )
            continue
        style = (
            _list_style(kind, depth)
            if first
            else ("List Continue" if depth <= 1 else f"List Continue {min(depth, 3)}")
        )
        _docx_block(
            document,
            container,
            child,
            list_kind=kind,
            depth=depth,
            bold=bold,
            style=style,
        )
        first = False


def _docx_table(document, container, node):
    rows = [row for row in _children(node) if row.get("type") == "table_row"]
    if not rows:
        return
    # Lay the cells on a grid first, so colspan and rowspan land where the
    # editor put them.
    placements = []
    occupied: set[tuple[int, int]] = set()
    width = 0
    for r, row in enumerate(rows):
        c = 0
        for cell in _children(row):
            if cell.get("type") not in ("table_cell", "table_header"):
                continue
            while (r, c) in occupied:
                c += 1
            colspan = _span(_attrs(cell).get("colspan", 1))
            rowspan = min(_span(_attrs(cell).get("rowspan", 1)), len(rows) - r)
            for dr in range(rowspan):
                for dc in range(colspan):
                    occupied.add((r + dr, c + dc))
            placements.append((r, c, rowspan, colspan, cell))
            c += colspan
            width = max(width, c)
    if not placements:
        return
    table = container.add_table(rows=len(rows), cols=width)
    table.style = "Table Grid"
    for r, c, rowspan, colspan, cell in placements:
        target = table.cell(r, c)
        if rowspan > 1 or colspan > 1:
            target = target.merge(table.cell(r + rowspan - 1, c + colspan - 1))
            for extra in target.paragraphs[1:]:
                extra._element.getparent().remove(extra._element)
        sink = _CellSink(target)
        header = cell.get("type") == "table_header"
        for child in _children(cell):
            _docx_block(document, sink, child, list_kind=None, depth=0, bold=header)


def _docx_formula(paragraph, latex, display):
    """An editable equation, or the LaTeX text when Word cannot have it."""
    equation = latex_math.word_equation(latex, display)
    if equation is not None:
        paragraph._p.append(equation)
        return
    fence = "$$" if display else "$"
    paragraph.add_run(_clean(f"{fence}{latex}{fence}"))


def _docx_inline(document, paragraph, node, *, bold, code=False):
    for child in _children(node):
        kind = child.get("type")
        if kind in latex_math.NODES:
            latex = latex_math.node_latex(child)
            if latex:
                _docx_formula(paragraph, latex, kind == latex_math.DISPLAY)
            continue
        if kind == "hard_break":
            paragraph.add_run().add_break()
            continue
        if kind != "text":
            # Images are not embedded (never fetched); unknown inline nodes
            # keep their text.
            if kind != "image":
                _docx_inline(document, paragraph, child, bold=bold, code=code)
            continue
        raw = child.get("text")
        text = _clean(raw if isinstance(raw, str) else "")
        if not text:
            continue
        marks = _marks(child)
        kinds = {mark.get("type") for mark in marks}
        href = _link_href(marks)
        is_code = code or "code" in kinds
        pieces = [("text", text)] if href or is_code else latex_math.segments(text)
        for piece, value in pieces:
            if piece != "text":
                _docx_formula(paragraph, value, piece == "display")
                continue
            if href:
                run = _hyperlink_run(document, paragraph, href)
                run.text = value
                run.font.underline = True
                run.font.color.rgb = RGBColor(0x05, 0x63, 0xC1)
            else:
                run = paragraph.add_run(value)
            _format_run(run, kinds, bold=bold, code=is_code)


def _format_run(run, kinds, *, bold, code):
    if bold or "strong" in kinds:
        run.bold = True
    if "em" in kinds:
        run.italic = True
    if "underline" in kinds:
        run.underline = True
    if "strike" in kinds:
        run.font.strike = True
    if "superscript" in kinds:
        run.font.superscript = True
    if "subscript" in kinds:
        run.font.subscript = True
    if code:
        run.font.name = "Courier New"
        run.font.size = Pt(10)


def _hyperlink_run(document, paragraph, href):
    """A run inside a real w:hyperlink to an external URL. python-docx has
    no public API for writing one, so the element is built directly."""
    from docx.text.run import Run

    rel_id = document.part.relate_to(
        href, RELATIONSHIP_TYPE.HYPERLINK, is_external=True
    )
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rel_id)
    run_element = OxmlElement("w:r")
    link.append(run_element)
    paragraph._p.append(link)
    return Run(run_element, paragraph)
