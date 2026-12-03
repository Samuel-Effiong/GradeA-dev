"""Word equations kept on lesson upload (tracker lesson-upload-equations;
owner go 2026-12-02 5A, confirmed 2026-12-03 1A; SM ruling A).

mammoth has no equation support, so a Word (.docx) lesson lost every real
Word equation (OMML m:oMath / m:oMathPara) on upload, with not even its text
left. Each equation now becomes LaTeX in the text, exactly as AI lessons
store math: $...$ inline and $$...$$ display in its own paragraph. The PDF,
the Word export (back to m:oMath), search and the editor then work with no
new export code. An equation the converter does not know keeps its plain
text, the upload never fails over math, and it stays zero-credit (BE-D-03).
A lesson with no equations converts exactly as before.
"""

import importlib
import io
import re
import zipfile
from unittest import mock

import mammoth
from django.test import SimpleTestCase
from lxml import etree

from assignments.prosemirror_converter import html_to_prosemirror_json
from lessons import latex_math, text_extract
from lessons.export import lesson_document_html, render_lesson_docx
from lessons.tests_text_extract import docx_bytes, nodes, text_of
from lessons.text import document_text
from lessons.text_extract import extract_lesson

M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


# --- OMML builders -------------------------------------------------------------


def q(value):
    """An XML attribute value in double quotes."""
    return '"' + value + '"'


def r(value):
    return f"<m:r><m:t>{value}</m:t></m:r>"


def frac(num, den, kind=None):
    pr = f"<m:fPr><m:type m:val={q(kind)}/></m:fPr>" if kind else ""
    return f"<m:f>{pr}<m:num>{num}</m:num><m:den>{den}</m:den></m:f>"


def sup(base, script):
    return f"<m:sSup><m:e>{base}</m:e><m:sup>{script}</m:sup></m:sSup>"


def sub(base, script):
    return f"<m:sSub><m:e>{base}</m:e><m:sub>{script}</m:sub></m:sSub>"


def subsup(base, lower, upper):
    return (
        f"<m:sSubSup><m:e>{base}</m:e><m:sub>{lower}</m:sub>"
        f"<m:sup>{upper}</m:sup></m:sSubSup>"
    )


def rad(body, degree=None):
    if degree is None:
        return (
            '<m:rad><m:radPr><m:degHide m:val="1"/></m:radPr><m:deg/>'
            f"<m:e>{body}</m:e></m:rad>"
        )
    return f"<m:rad><m:deg>{degree}</m:deg><m:e>{body}</m:e></m:rad>"


def nary(sign, lower, upper, body, location="undOvr"):
    return (
        f"<m:nary><m:naryPr><m:chr m:val={q(sign)}/><m:limLoc m:val={q(location)}/>"
        f"</m:naryPr><m:sub>{lower}</m:sub><m:sup>{upper}</m:sup>"
        f"<m:e>{body}</m:e></m:nary>"
    )


def delim(body, opening="(", closing=")"):
    return (
        f"<m:d><m:dPr><m:begChr m:val={q(opening)}/><m:endChr m:val={q(closing)}/>"
        f"</m:dPr><m:e>{body}</m:e></m:d>"
    )


def matrix(rows):
    return (
        "<m:m>"
        + "".join(
            "<m:mr>" + "".join(f"<m:e>{cell}</m:e>" for cell in row) + "</m:mr>"
            for row in rows
        )
        + "</m:m>"
    )


def func(name, argument):
    return f"<m:func><m:fName>{name}</m:fName><m:e>{argument}</m:e></m:func>"


def lim_low(base, limit):
    return f"<m:limLow><m:e>{base}</m:e><m:lim>{limit}</m:lim></m:limLow>"


def nor(value):
    """A normal-text run, as LibreOffice writes operators."""
    return f"<m:r><m:rPr><m:lit/><m:nor/></m:rPr><m:t>{value}</m:t></m:r>"


def omath(inner):
    return f"<m:oMath xmlns:m={q(M_NS)}>{inner}</m:oMath>"


#: The fixture formulas: the OMML Word writes, and the LaTeX it becomes.
FRACTION = frac(r("1"), r("2"))
POWER_SUB = sup(r("x"), r("2")) + r("+") + sub(r("a"), r("n"))
ROOTS = rad(r("x+1")) + r("+") + rad(r("8"), r("3"))
SUM = nary("∑", r("i=1"), r("n"), r("i"))
INTEGRAL = nary("∫", r("0"), r("1"), sup(r("x"), r("2")) + r("dx"), "subSup")
MATRIX = delim(matrix([[r("1"), r("2")], [r("3"), r("4")]]))
LIMIT = func(lim_low(r("lim"), r("x→0")), frac(func(r("sin"), r("x")), r("x")))

EXPECTED = {
    "fraction": r"\frac{1}{2}",
    "power_sub": r"x^{2}+a_{n}",
    "roots": r"\sqrt{x+1}+\sqrt[3]{8}",
    "sum": r"\sum_{i=1}^{n}{i}",
    "integral": r"\int_{0}^{1}{x^{2}dx}",
    "matrix": r"\begin{pmatrix}1&2\\3&4\end{pmatrix}",
}


# --- a real .docx with equations ------------------------------------------------


def _run(value):
    return f'<w:r><w:t xml:space="preserve">{value}</w:t></w:r>'


def _para(*parts, properties=""):
    return f"<w:p>{properties}{''.join(parts)}</w:p>"


def _inline(inner):
    return f"<m:oMath>{inner}</m:oMath>"


def _display(inner):
    return f"<w:p><m:oMathPara><m:oMath>{inner}</m:oMath></m:oMathPara></w:p>"


def with_body(data, body_xml):
    """`data` (a python-docx file) with its body replaced by `body_xml`, so
    the package parts (styles, numbering, relationships) are Word's own."""
    source = zipfile.ZipFile(io.BytesIO(data))
    document = source.read("word/document.xml").decode()
    start = document.index("<w:body>") + len("<w:body>")
    end = document.index("<w:sectPr")
    document = document[:start] + body_xml + document[end:]
    if "xmlns:m=" not in document[:2000]:
        document = document.replace(
            "<w:document ", f"<w:document xmlns:m={q(M_NS)} ", 1
        )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for entry in source.infolist():
            payload = source.read(entry.filename)
            if entry.filename == "word/document.xml":
                payload = document.encode()
            target.writestr(entry, payload)
    return out.getvalue()


def _numbering_ready(d):
    # A bulleted paragraph makes python-docx write numbering.xml (numId 1+).
    d.add_paragraph("seed", style="List Bullet")


def fixture_docx():
    """The Step 1 fixture: inline and display equations, one in a table
    cell, one in a list item, and money text."""
    data = docx_bytes(_numbering_ready)
    styles = zipfile.ZipFile(io.BytesIO(data)).read("word/styles.xml").decode()
    bullet_style = styles[styles.index('w:styleId="ListBullet"') :]
    found = re.search(r'<w:numId w:val="(\d+)"/>', bullet_style)
    assert found is not None
    num_id = found.group(1)
    bullet = (
        f'<w:pPr><w:pStyle w:val="ListBullet"/><w:numPr><w:ilvl w:val="0"/>'
        f"<w:numId w:val={q(num_id)}/></w:numPr></w:pPr>"
    )
    body = "".join(
        [
            _para(
                _run("Equations lesson"),
                properties='<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>',
            ),
            _para(_run("Inline fraction: "), _inline(FRACTION), _run(" then words.")),
            _para(_run("Inline power and subscript: "), _inline(POWER_SUB), _run(".")),
            _para(_run("Inline roots: "), _inline(ROOTS)),
            _para(_run("Display sum:")),
            _display(SUM),
            _para(_run("Display integral:")),
            _display(INTEGRAL),
            _para(_run("Display matrix:")),
            _display(MATRIX),
            "<w:tbl><w:tr><w:tc>"
            + _para(_run("Cell: "), _inline(FRACTION))
            + "</w:tc><w:tc>"
            + _para(_run("plain cell"))
            + "</w:tc></w:tr></w:tbl>",
            _para(_run("List item: "), _inline(POWER_SUB), properties=bullet),
            _para(_run("Money stays text: $5 or $6.")),
            _para(_run("It costs $5 and "), _inline(FRACTION), _run(" of it is tax.")),
        ]
    )
    return with_body(data, body)


FIXTURE_TEXT = "\n".join(
    [
        "Equations lesson",
        r"Inline fraction: $\frac{1}{2}$ then words.",
        r"Inline power and subscript: $x^{2}+a_{n}$.",
        r"Inline roots: $\sqrt{x+1}+\sqrt[3]{8}$",
        "Display sum:",
        r"$$\sum_{i=1}^{n}{i}$$",
        "Display integral:",
        r"$$\int_{0}^{1}{x^{2}dx}$$",
        "Display matrix:",
        r"$$\begin{pmatrix}1&2\\3&4\end{pmatrix}$$",
        r"Cell: $\frac{1}{2}$",
        "plain cell",
        r"List item: $x^{2}+a_{n}$",
        "Money stays text: $5 or $6.",
        r"It costs $5 and $\frac{1}{2}$ of it is tax.",
    ]
)

#: Every formula in the fixture, in order; each must come back as an equation.
FIXTURE_FORMULAS = 9


def upload(data):
    return extract_lesson("lesson.docx", data).content


# --- tests ---------------------------------------------------------------------


class Step1FixtureTests(SimpleTestCase):
    """Red before: every equation was dropped, text and all."""

    def test_every_equation_survives_the_upload(self):
        self.assertEqual(document_text(upload(fixture_docx())), FIXTURE_TEXT)

    def test_a_display_equation_is_its_own_paragraph(self):
        paragraphs = [text_of(p) for p in nodes(upload(fixture_docx()), "paragraph")]
        for formula in ("sum", "integral", "matrix"):
            self.assertIn(f"$${EXPECTED[formula]}$$", paragraphs)

    def test_the_table_and_the_list_keep_their_equations(self):
        content = upload(fixture_docx())
        self.assertIn(r"$\frac{1}{2}$", text_of(nodes(content, "table_cell")[0]))
        items = [text_of(item) for item in nodes(content, "list_item")]
        self.assertIn(r"List item: $x^{2}+a_{n}$", items)

    def test_every_converted_formula_reads_back_as_math(self):
        """The money rule must not turn a fixture formula into literal text."""
        found = []
        for line in document_text(upload(fixture_docx())).splitlines():
            found += [v for k, v in latex_math.segments(line) if k != "text"]
        self.assertEqual(
            found,
            [
                EXPECTED["fraction"],
                EXPECTED["power_sub"],
                EXPECTED["roots"],
                EXPECTED["sum"],
                EXPECTED["integral"],
                EXPECTED["matrix"],
                EXPECTED["fraction"],
                EXPECTED["power_sub"],
                EXPECTED["fraction"],
            ],
        )

    def test_money_stays_text_and_math_beside_money_is_math(self):
        lines = document_text(upload(fixture_docx())).splitlines()
        self.assertEqual(
            latex_math.segments("Money stays text: $5 or $6."),
            [("text", "Money stays text: $5 or $6.")],
        )
        self.assertIn("Money stays text: $5 or $6.", lines)
        beside = next(line for line in lines if line.startswith("It costs"))
        self.assertEqual(
            latex_math.segments(beside),
            [
                ("text", "It costs $5 and "),
                ("inline", r"\frac{1}{2}"),
                ("text", " of it is tax."),
            ],
        )


class RoundTripTests(SimpleTestCase):
    def test_the_word_export_gives_back_an_equation_for_every_formula(self):
        content = upload(fixture_docx())
        data = render_lesson_docx("Equations lesson", content)
        xml = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode()
        self.assertEqual(len(re.findall(r"<m:oMath[ >]", xml)), FIXTURE_FORMULAS)
        self.assertEqual(xml.count("<m:oMathPara>"), 3)
        self.assertNotIn("$", re.sub(r"\$5|\$6", "", xml))

    def test_the_pdf_page_typesets_the_math(self):
        page = lesson_document_html("Equations lesson", upload(fixture_docx()))
        for formula in EXPECTED.values():
            escaped = formula.replace("&", "&amp;")
            self.assertIn(escaped, page)
        self.assertIn(r"<span>$$\sum_{i=1}^{n}{i}$$</span>", page)
        self.assertIn(r"<span>$\frac{1}{2}$</span>", page)

    def test_search_text_has_the_math(self):
        text = document_text(upload(fixture_docx()))
        for formula in EXPECTED.values():
            self.assertIn(formula, text)


class NoMathTests(SimpleTestCase):
    def build(self, d):
        d.add_heading("Plain lesson", level=1)
        d.add_paragraph("Costs $5 or $6, nothing else.")
        d.add_paragraph("A bullet", style="List Bullet")
        table = d.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "a"
        table.cell(0, 1).text = "b"

    def test_a_lesson_without_equations_converts_exactly_as_before(self):
        data = docx_bytes(self.build)
        before = html_to_prosemirror_json(
            mammoth.convert_to_html(io.BytesIO(data)).value
        )
        self.assertEqual(upload(data), before)

    def test_a_lesson_without_equations_reaches_mammoth_untouched(self):
        data = docx_bytes(self.build)
        seen = []
        real = mammoth.convert_to_html

        def spy(fileobj, **kwargs):
            seen.append(fileobj.getvalue())
            return real(fileobj, **kwargs)

        with mock.patch.object(text_extract.mammoth, "convert_to_html", spy):
            upload(data)
        self.assertEqual(seen, [data])


class ConverterTests(SimpleTestCase):
    """The OMML walk, element by element."""

    def latex(self, inner):
        omml = importlib.import_module("lessons.omml")

        return omml.equation_latex(etree.fromstring(omath(inner)))

    def test_the_fixture_formulas(self):
        for name, inner in (
            ("fraction", FRACTION),
            ("power_sub", POWER_SUB),
            ("roots", ROOTS),
            ("sum", SUM),
            ("integral", INTEGRAL),
            ("matrix", MATRIX),
        ):
            with self.subTest(name):
                self.assertEqual(self.latex(inner), EXPECTED[name])

    def test_more_shapes(self):
        cases = (
            (subsup(r("x"), r("1"), r("2")), r"x_{1}^{2}"),
            (LIMIT, r"\lim_{x\to 0}{\frac{\sin{x}}{x}}"),
            (frac(r("a"), r("b"), "lin"), r"{a}/{b}"),
            (delim(r("x+1")), r"\left(x+1\right)"),
            (delim(r("x"), "|", "|"), r"\left|x\right|"),
            (delim(r("x"), "{", ""), r"\left\{x\right."),
            (
                delim(matrix([[r("1")], [r("2")]]), "[", "]"),
                r"\begin{bmatrix}1\\2\end{bmatrix}",
            ),
            (r("α≤β×γ·δ≠∞"), r"\alpha \le \beta \times \gamma \cdot \delta \ne \infty"),
            (
                '<m:bar><m:barPr><m:pos m:val="top"/></m:barPr><m:e>'
                + r("AB")
                + "</m:e></m:bar>",
                r"\overline{AB}",
            ),
            ("<m:bar><m:e>" + r("x") + "</m:e></m:bar>", r"\underline{x}"),
            (
                '<m:acc><m:accPr><m:chr m:val="⃗"/></m:accPr><m:e>'
                + r("v")
                + "</m:e></m:acc>",
                r"\vec{v}",
            ),
            ("<m:acc><m:e>" + r("x") + "</m:e></m:acc>", r"\hat{x}"),
            ("<m:borderBox><m:e>" + r("x") + "</m:e></m:borderBox>", r"\boxed{x}"),
            (
                "<m:eqArr><m:e>"
                + r("a&amp;=b")
                + "</m:e><m:e>"
                + r("c&amp;=d")
                + "</m:e></m:eqArr>",
                r"\begin{aligned}a&=b\\c&=d\end{aligned}",
            ),
            (
                "<m:r><m:rPr><m:nor/></m:rPr><m:t>area</m:t></m:r>"
                + r("=π")
                + sup(r("r"), r("2")),
                r"\text{area}=\pi r^{2}",
            ),
            (r("{a}%#_"), r"\{a\}\%\#\_"),
            (r("x²"), r"x^{2}"),
        )
        for inner, expected in cases:
            with self.subTest(expected):
                self.assertEqual(self.latex(inner), expected)

    def test_every_shape_becomes_a_word_equation(self):
        for inner in (FRACTION, POWER_SUB, ROOTS, SUM, INTEGRAL, MATRIX, LIMIT):
            with self.subTest(inner[:40]):
                self.assertIsNotNone(latex_math.word_equation(self.latex(inner)))

    def test_an_unknown_element_keeps_the_equation_text(self):
        omml = importlib.import_module("lessons.omml")

        element = etree.fromstring(
            omath(r("y=") + "<m:unknown>" + r("q") + "</m:unknown>")
        )
        self.assertIsNone(omml.equation_latex(element))
        self.assertEqual(omml.equation_text(element), "y=q")


class NormalTextRunTests(SimpleTestCase):
    """LibreOffice writes operators as normal-text (m:nor) runs. A run with
    no letters is plain math; a worded one stays \\text{} (SM 2026-12-03)."""

    def latex(self, inner):
        omml = importlib.import_module("lessons.omml")

        return omml.equation_latex(etree.fromstring(omath(inner)))

    def test_libreoffice_operators_stay_operators(self):
        cases = (
            (sup(r("x"), r("2")) + nor("+") + sub(r("a"), r("n")), r"x^{2}+a_{n}"),
            (
                nary("∑", r("i") + nor("=") + r("1"), r("n"), r("i"))
                + nor("=")
                + frac(r("n(n") + nor("+") + r("1)"), r("2")),
                r"\sum_{i=1}^{n}{i}=\frac{n(n+1)}{2}",
            ),
            (r("x") + nor(" = ") + r("2"), r"x=2"),
        )
        for inner, expected in cases:
            with self.subTest(expected):
                self.assertEqual(self.latex(inner), expected)

    def test_a_worded_run_stays_text(self):
        self.assertEqual(
            self.latex(r("x") + nor(" if ") + r("x>0")), r"x\text{ if }x>0"
        )
        self.assertEqual(self.latex(nor("x2")), r"\text{x2}")

    def test_an_upload_keeps_libreoffice_operators(self):
        data = with_body(
            docx_bytes(lambda d: d.add_paragraph("x")),
            _para(
                _run("Power: "),
                _inline(sup(r("x"), r("2")) + nor("+") + sub(r("a"), r("n"))),
            ),
        )
        self.assertEqual(document_text(upload(data)), r"Power: $x^{2}+a_{n}$")


class SafetyTests(SimpleTestCase):
    def test_an_unknown_element_in_an_upload_keeps_its_text(self):
        data = with_body(
            docx_bytes(lambda d: d.add_paragraph("x")),
            _para(
                _run("Odd: "),
                _inline(r("y=") + "<m:unknown>" + r("q") + "</m:unknown>"),
            ),
        )
        self.assertEqual(document_text(upload(data)), "Odd: y=q")

    def test_an_entity_in_the_body_is_never_resolved(self):
        data = docx_bytes(lambda d: d.add_paragraph("x"))
        source = zipfile.ZipFile(io.BytesIO(data))
        document = source.read("word/document.xml").decode()
        document = document.replace(
            "?>",
            '?><!DOCTYPE w:document [<!ENTITY secret SYSTEM "file:///etc/hostname">]>',
            1,
        )
        start = document.index("<w:body>") + len("<w:body>")
        end = document.index("<w:sectPr")
        document = (
            document[:start]
            + _para(_run("Leak: "), _inline(r("&secret;")))
            + document[end:]
        ).replace("<w:document ", f"<w:document xmlns:m={q(M_NS)} ", 1)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as target:
            for entry in source.infolist():
                payload = source.read(entry.filename)
                if entry.filename == "word/document.xml":
                    payload = document.encode()
                target.writestr(entry, payload)
        with open("/etc/hostname") as handle:
            host = handle.read().strip()
        try:
            text = document_text(upload(out.getvalue()))
        except Exception as exc:  # refusing the file is also safe
            text = str(exc)
        self.assertNotIn(host, text)

    def test_a_math_error_never_fails_the_upload(self):
        omml = importlib.import_module("lessons.omml")

        with mock.patch.object(omml, "equation_latex", side_effect=RuntimeError("x")):
            text = document_text(upload(fixture_docx()))
        self.assertIn("Inline fraction: 12 then words.", text)

    def test_no_ai_call_is_made(self):
        with mock.patch(
            "ai_processor.services.AIProcessor.execute_graded_task"
        ) as call:
            upload(fixture_docx())
        call.assert_not_called()
