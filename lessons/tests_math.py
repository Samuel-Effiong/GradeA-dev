"""Lesson math and node names (owner 2026-12-02, lesson depth round 2).

Math is LaTeX between $...$ or $$...$$ in the text (as assignments write it)
or an editor math node (attrs.latex). The PDF typesets it, Word gets a real
editable equation, and money ("$5 or $6") is never read as math. A formula
Word cannot have keeps its LaTeX text; a download never fails over one.
"""

import importlib
import io
import json
import re
import zipfile
from html import unescape
from unittest import mock

from django.test import SimpleTestCase
from docx import Document

from lessons.export import lesson_document_html, render_lesson_docx
from lessons.text import document_text

export = importlib.import_module("lessons.export")
generation = importlib.import_module("lessons.generation")
math = importlib.import_module("lessons.latex_math")

FORMULAS = (
    r"\frac{1}{2}x^{2}",
    r"\int_{0}^{1} x^2\,dx = \left[\frac{x^3}{3}\right]_{0}^{1}",
    r"\lim_{x \to 0} \frac{\sin x}{x} = 1",
    r"\sum_{i=1}^{n} i = \frac{n(n+1)}{2}",
    r"\sqrt[3]{x} + \sqrt{y}",
    r"\begin{pmatrix}1&2\\3&4\end{pmatrix}",
    r"f(x)=\begin{cases}x&x>0\\-x&x\le 0\end{cases}",
    r"\begin{aligned}2x+3&=11\\2x&=8\end{aligned}",
    r"\vec{v}\cdot\overline{AB}",
    r"a<b \text{ and } b \neq c",
    r"x_{1}^{2}",
)


def doc(*blocks):
    return {"type": "doc", "content": list(blocks)}


def para(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def text(value, *marks):
    node = {"type": "text", "text": value}
    if marks:
        node["marks"] = [{"type": mark} for mark in marks]
    return node


def word_xml(content, title="T"):
    data = render_lesson_docx(title, content)
    Document(io.BytesIO(data))  # python-docx opens it
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read("word/document.xml").decode()


class SegmentTests(SimpleTestCase):
    def kinds(self, value):
        return [kind for kind, _ in math.segments(value) if kind != "text"]

    def test_money_is_text(self):
        for value in (
            "It costs $5 or $6.",
            "Pens are $5, $6 and $7",
            "$5-$6",
            "($5/$6)",
            "Pay $20",
            "$5.00 each and $6.00 each",
            "a fee of $5 per person ($",
            "$ 5 $",
            "He has $$ to spend",
            "",
        ):
            with self.subTest(value=value):
                self.assertEqual(self.kinds(value), [])
                self.assertEqual("".join(v for _, v in math.segments(value)), value)

    def test_math_is_found(self):
        self.assertEqual(
            math.segments(r"Solve $2x + 3 = 11$. Then $$x = 4$$ ok"),
            [
                ("text", "Solve "),
                ("inline", "2x + 3 = 11"),
                ("text", ". Then "),
                ("display", "x = 4"),
                ("text", " ok"),
            ],
        )
        self.assertEqual(self.kinds("$5$"), ["inline"])
        self.assertEqual(self.kinds("$12$ apples and $x$"), ["inline"] * 2)

    def test_money_beside_math(self):
        for value in (
            "A pen costs $5 and $p$ is the price.",
            "A pen costs $5 ($p$ is the price).",
            "Between $5-$x$ dollars",
            "It is $5 for each of them, so that $p$",
        ):
            with self.subTest(value=value):
                self.assertEqual(self.kinds(value), ["inline"])
                self.assertIn(dict(math.segments(value))["inline"], ("p", "x"))


class WordEquationTests(SimpleTestCase):
    def test_every_formula_becomes_an_equation(self):
        for latex in FORMULAS:
            with self.subTest(latex=latex):
                xml = word_xml(doc(para(text(f"See ${latex}$ now"))))
                self.assertIn("<m:oMath", xml)
                self.assertNotIn("$", xml)
                self.assertNotIn("\\", xml)

    def test_the_limit_is_under_and_functions_are_upright(self):
        xml = word_xml(doc(para(text(r"$\lim_{x \to 0} \sin x$"))))
        self.assertIn("<m:limLow>", xml)
        self.assertRegex(
            xml, r'<m:sty m:val="p"/></m:rPr>(<w:rPr>.*?</w:rPr>)?<m:t[^>]*>sin'
        )

    def test_words_in_math_are_normal_text(self):
        xml = word_xml(doc(para(text(r"$a \text{ and } b$"))))
        self.assertRegex(xml, r"<m:nor/></m:rPr>(<w:rPr>.*?</w:rPr>)?<m:t[^>]*>\sand\s")

    def test_a_limit_holds_its_own_fraction(self):
        xml = word_xml(doc(para(text(r"$\lim_{x \to 0} \frac{\sin x}{x} = 1$"))))
        self.assertRegex(xml, r"</m:fName><m:e><m:f>")

    def test_an_integral_takes_its_limits_and_body(self):
        xml = word_xml(doc(para(text(r"$\int_{0}^{1} x\,dx$"))))
        self.assertIn("<m:nary>", xml)

    def test_a_display_formula_is_its_own_paragraph_of_math(self):
        xml = word_xml(doc(para(text("$$x = 4$$"))))
        self.assertIn("<m:oMathPara>", xml)

    def test_what_cannot_be_converted_keeps_its_latex(self):
        for latex in (r"\frac{1}{", r"\notacommand{x}", "{" * 5000):
            with self.subTest(latex=latex[:20]):
                xml = word_xml(doc(para(text(f"a ${latex}$ b"))))
                self.assertNotIn("<m:oMath", xml)
                self.assertIn(latex, unescape(xml))

    def test_a_library_error_never_fails_the_download(self):
        with mock.patch.object(math, "convert", side_effect=RuntimeError("boom")):
            xml = word_xml(doc(para(text("a $x^2$ b"))))
        self.assertIn("$x^2$", xml)

    def test_money_and_code_stay_text(self):
        xml = word_xml(doc(para(text("$5 or $6 "), text("$x$", "code"))))
        self.assertNotIn("<m:oMath", xml)
        self.assertIn("$5 or $6", xml)
        self.assertIn("$x$", xml)


class NodeTests(SimpleTestCase):
    def test_editor_math_nodes_are_kept_everywhere(self):
        content = doc(
            para(
                text("Area "),
                {"type": "math_inline", "attrs": {"latex": "x^2"}},
            ),
            {"type": "math_display", "attrs": {"latex": r"\frac{1}{2}"}},
        )
        page = lesson_document_html("T", content)
        self.assertIn("<span>$x^2$</span>", page)
        self.assertIn(r"<span>$$\frac{1}{2}$$</span>", page)
        xml = word_xml(content)
        self.assertEqual(len(re.findall(r"<m:oMath[ >]", xml)), 2)
        self.assertEqual(document_text(content), "Area $x^2$\n$$\\frac{1}{2}$$")

    def test_a_math_node_without_latex_is_nothing(self):
        content = doc(para(text("a"), {"type": "math_inline", "attrs": {"latex": 5}}))
        self.assertIn("<p>a</p>", lesson_document_html("T", content))
        self.assertNotIn("<m:oMath", word_xml(content))
        self.assertEqual(document_text(content), "a")

    def test_the_latex_is_escaped(self):
        content = doc(
            para({"type": "math_inline", "attrs": {"latex": "a</span><script>b"}})
        )
        self.assertNotIn("<script>b", lesson_document_html("T", content))

    def test_money_cannot_pair_in_the_page(self):
        """KaTeX pairs $ inside one text node only, so each literal $ is
        alone in its own element, in the title too."""
        page = lesson_document_html("$5 or $6", doc(para(text("$7 or $8 and $x$"))))
        body = page.split("<body>")[1]
        self.assertIn("<span>$</span>7 or <span>$</span>8 and <span>$x$</span>", body)
        self.assertIn("<span>$</span>5 or <span>$</span>6", body)

    def test_names_saved_by_the_first_generator_still_export(self):
        old = doc(
            para(text("Warm-up", "bold")),
            {
                "type": "bulletList",
                "content": [{"type": "listItem", "content": [para(text("one"))]}],
            },
        )
        page = lesson_document_html("T", old)
        self.assertIn("<strong>Warm-up</strong>", page)
        self.assertIn("<ul><li><p>one</p></li></ul>", page)
        xml = word_xml(old)
        self.assertIn("ListBullet", xml)
        self.assertIn("<w:b/>", xml)


class GeneratorTests(SimpleTestCase):
    ANSWER = {
        "title": "T",
        "summary": "S",
        "objectives": ["add"],
        "success_criteria": ["I can add"],
        "vocabulary": [{"term": "sum", "definition": "the total"}],
        "materials": ["paper"],
        "steps": [
            {
                "title": "Warm-up (5 minutes)",
                "minutes": 5,
                "activities": "Say: solve.\n$$\nx = 4\n\n+ 0\n$$\nDone.",
            }
        ],
        "differentiation": ["help"],
        "check_for_understanding": ["Q"],
        "homework": "H",
        "teacher_notes": "N",
    }

    def document(self):
        return generation.to_document(self.ANSWER, {"grade_level": "5"})[1]

    def test_every_node_and_mark_is_one_the_editor_schema_has(self):
        from assignments.prosemirror_converter import build_schema

        schema = build_schema()
        nodes, marks = set(schema.nodes), set(schema.marks)

        def walk(node):
            self.assertIn(node["type"], nodes)
            for mark in node.get("marks", []):
                self.assertIn(mark["type"], marks)
            for child in node.get("content", []):
                walk(child)

        walk(self.document())

    def test_a_display_block_is_never_cut(self):
        page = lesson_document_html("T", self.document())
        self.assertIn("<p><span>$$x = 4 + 0$$</span></p>", page)
        self.assertIn("<p>Say: solve.</p>", page)
        self.assertIn("<p>Done.</p>", page)

    def reply(self, activities):
        """A raw reply whose "activities" is this raw JSON string text."""
        answer = {**self.ANSWER, "steps": [{"title": "S", "activities": "RAW"}]}
        return json.dumps(answer).replace("RAW", activities)

    def activities(self, raw):
        return generation.parse(self.reply(raw))["steps"][0]["activities"]

    def test_a_single_backslash_command_comes_back(self):
        for raw in (
            r"Solve $x \neq 3$ now.",
            r"$x\ne 3$, $\nabla f$, $h\nu$, $\nu$, $3 \ni x$, $\neg p$",
            r"$a \rightarrow b$ and $\rho$",
            r"$\left(a+b\right)^2$",
            r"$\sqrt{2}$, $\int_0^1 x\,dx$, $\sum$, $2 \cdot \pi$, $\lim$",
            r"$\frac{1}{2} \times 3$, $\beta$, $\theta$, $x \to 0$, $\tan x$",
            r"$\{1, 2\}$, $5\%$ and $\underline{x}$",
            r"$$\nabla f \neq 0 \rightarrow h\nu$$",
            r"$$a \ne b$$",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self.activities(raw),
                    raw,
                )

    def test_a_single_backslash_lesson_is_not_cut_or_lost(self):
        answer = generation.parse(
            self.reply(r"Solve $x \neq 3$ now.\nSay: $\sqrt{2}$.")
        )
        page = lesson_document_html(
            "T", generation.to_document(answer, {"grade_level": "5"})[1]
        )
        self.assertIn(r"<p>Solve <span>$x \neq 3$</span> now.</p>", page)
        self.assertIn(r"<p>Say: <span>$\sqrt{2}$</span>.</p>", page)

    def test_a_correct_reply_is_left_exactly_as_it_is(self):
        for text in (
            "Solve $x \\neq 3$.\nNext: $\\frac{1}{2}$ and $\\sqrt{2}$.",
            'Say: "Hi".\nnot now\nu = 3\ne = 2\ttab\r\nright\r\ntan',
            "$$\nx = 4\nu = 2\n\n+ 0\n$$\nDone \u00e9 \u2019 C:/a",
            "$$\\begin{matrix}1 & 2 \\\\ 3 & 4\\end{matrix}$$",
            "It costs $5.\nu = 3 is next.\nnew costs $6 or \\$7.",
            "Set $u = 2$\nu = 3 here, then $v$",
        ):
            with self.subTest(text=text):
                for ascii_only in (True, False):
                    raw = json.dumps({"a": text}, ensure_ascii=ascii_only)
                    self.assertEqual(generation.restore_backslashes(raw), raw)

    def test_known_limit_a_short_command_in_a_display_block(self):
        """Known limit (SM accepted 2026-12-02): in a $$ block, a single
        backslash before a short command (ne, nu, ni, neg, to, tan...) is read
        as the line break or tab a correct reply could have there, unless a
        space comes before it or "$", "}" or ")" after it."""
        self.assertEqual(self.activities(r"$$a\ne b$$"), "$$a\ne b$$")
        self.assertEqual(self.activities(r"$$x\to 0$$"), "$$x\to 0$$")
        for raw in (r"$$a \ne b$$", r"$$x \to 0$$", r"$$E = h\nu$$"):
            with self.subTest(raw=raw):
                self.assertEqual(self.activities(raw), raw)

    def test_a_reply_that_is_not_json_still_fails(self):
        for raw in ("", None, "Sorry, $\\sqrt{2}$", '{"title": "T\\', '{"a": "\\sqrt"'):
            with self.subTest(raw=raw):
                with self.assertRaises(generation.GenerationFailed):
                    generation.parse(raw)

    def test_the_export_uses_one_name_table(self):
        self.assertEqual(
            export.house_names({"type": "codeBlock"})["type"], "code_block"
        )
