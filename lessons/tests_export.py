"""S5 (D/F2, BE-D-09, owner Q3 B and Q17 A): a lesson exported as PDF and Word.

Both come from the stored ProseMirror document through one allow-list
serializer, so what a teacher sees is what they export (QA-D-05: a complete,
readable artifact). The PDF goes through the shared Chromium renderer in the
web process; Word is built with python-docx and never fetches anything.
"""

import io
import zipfile
from unittest import mock

from django.test import SimpleTestCase
from docx import Document

from assignments.pdf_renderer import PDFRendererBusy
from assignments.prosemirror_converter import html_to_prosemirror_json
from lessons import export
from lessons.export import lesson_document_html, render_lesson_docx, render_lesson_pdf
from lessons.text_extract import extract_lesson

RICH = html_to_prosemirror_json(
    "<h1>Photosynthesis</h1>"
    "<h2>Learning objectives</h2>"
    "<ul><li><p>Students will be able to <strong>name</strong> the inputs</p>"
    "<ul><li><p>light</p></li></ul></li>"
    "<li><p>Students will be able to <em>explain</em> the outputs</p></li></ul>"
    "<ol><li><p>Warm up</p></li><li><p>Explain</p></li></ol>"
    "<p>Read <a href='https://example.org/leaf'>the leaf page</a> first.<br>"
    "Second line.</p>"
    "<table><tr><th><p>Step</p></th><th><p>Minutes</p></th></tr>"
    "<tr><td colspan='2'><p>Hook &amp; question</p></td></tr></table>"
    "<p><u>under</u> <s>struck</s> H<sub>2</sub>O x<sup>2</sup></p>"
)


def text_nodes(node):
    if node.get("type") == "text":
        yield node["text"]
    for child in node.get("content", []) or []:
        yield from text_nodes(child)


def docx_text(data):
    document = Document(io.BytesIO(data))
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.extend(p.text for p in cell.paragraphs)
    return "\n".join(parts), document


class HtmlTests(SimpleTestCase):
    def test_structure_is_kept(self):
        page = lesson_document_html("Photosynthesis", RICH)
        for fragment in (
            "<h1>Photosynthesis</h1>",
            "<h2>Learning objectives</h2>",
            "<strong>name</strong>",
            "<em>explain</em>",
            "<ol>",
            '<a href="https://example.org/leaf">the leaf page</a>',
            "<br>",
            'colspan="2"',
            "<th>",
            "<u>under</u>",
            "<s>struck</s>",
            "<sub>2</sub>",
            "<sup>2</sup>",
        ):
            self.assertIn(fragment, page)
        self.assertIn("</head>", page)
        self.assertIn("</body>", page)

    def test_every_word_is_in_the_page(self):
        page = lesson_document_html("T", RICH)
        for text in text_nodes(RICH):
            self.assertIn(text.replace("&", "&amp;"), page)

    def test_title_and_text_are_escaped(self):
        content = {
            "type": "doc",
            "content": [
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": "<script>alert(1)</script>"}],
                }
            ],
        }
        page = lesson_document_html("<img src=x onerror=alert(1)>", content)
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;", page)

    def test_unsafe_links_and_images_are_dropped(self):
        content = {
            "type": "doc",
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "click",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {"href": "javascript:alert(1)"},
                                }
                            ],
                        },
                        {
                            "type": "image",
                            "attrs": {"src": "data:image/png;base64,AAAA"},
                        },
                        {
                            "type": "image",
                            "attrs": {"src": "https://img.example/a.png", "alt": 'a"b'},
                        },
                    ],
                }
            ],
        }
        page = lesson_document_html("T", content)
        self.assertNotIn("javascript", page)
        self.assertNotIn("data:image", page)
        self.assertIn("click", page)
        self.assertIn('src="https://img.example/a.png"', page)
        self.assertIn('alt="a&quot;b"', page)

    def test_unknown_nodes_and_attributes_do_not_leak(self):
        content = {
            "type": "doc",
            "content": [
                {
                    "type": "iframe",
                    "attrs": {"src": "https://evil.example"},
                    "content": [{"type": "text", "text": "kept words"}],
                },
                {
                    "type": "paragraph",
                    "attrs": {"textAlign": "center;background:url(x)", "style": "x"},
                    "content": [{"type": "text", "text": "para"}],
                },
                {
                    "type": "heading",
                    "attrs": {"level": 9},
                    "content": [{"type": "text", "text": "h"}],
                },
            ],
        }
        page = lesson_document_html("T", content)
        self.assertNotIn("iframe", page)
        self.assertNotIn("evil", page)
        self.assertIn("kept words", page)
        self.assertNotIn("url(x)", page)
        self.assertIn("<h6>h</h6>", page)

    def test_an_empty_lesson_still_renders(self):
        page = lesson_document_html("Only a title", {"type": "doc", "content": []})
        self.assertIn("Only a title", page)


class TitleOnceTests(SimpleTestCase):
    def test_a_title_that_is_the_first_heading_shows_once(self):
        page = lesson_document_html("Photosynthesis", RICH)
        self.assertEqual(page.count(">Photosynthesis<"), 1 + 1)  # <title> + h1
        self.assertNotIn('class="lesson-title"', page)
        _, document = docx_text(render_lesson_docx("photosynthesis ", RICH))
        self.assertNotIn("Title", [p.style.name for p in document.paragraphs])

    def test_a_different_title_is_shown(self):
        page = lesson_document_html("Plants, week 3", RICH)
        self.assertIn('<div class="lesson-title">Plants, week 3</div>', page)


class PdfTests(SimpleTestCase):
    def test_renders_through_the_shared_renderer(self):
        with mock.patch.object(
            export, "ensure_capacity"
        ) as capacity, mock.patch.object(
            export, "render_html_to_pdf", return_value=b"%PDF-1.7 fake"
        ) as render:
            data = render_lesson_pdf("Photosynthesis", RICH)
        self.assertEqual(data, b"%PDF-1.7 fake")
        capacity.assert_called_once()
        page = render.call_args.args[0]
        self.assertIn("<h2>Learning objectives</h2>", page)

    def test_busy_is_passed_up_before_any_render(self):
        with mock.patch.object(
            export, "ensure_capacity", side_effect=PDFRendererBusy("busy")
        ), mock.patch.object(export, "render_html_to_pdf") as render:
            with self.assertRaises(PDFRendererBusy):
                render_lesson_pdf("T", RICH)
        render.assert_not_called()


class DocxTests(SimpleTestCase):
    def test_it_is_a_word_file_with_every_word(self):
        data = render_lesson_docx("Photosynthesis", RICH)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(data)))
        text, _ = docx_text(data)
        for piece in text_nodes(RICH):
            self.assertIn(piece, text)

    def test_headings_lists_and_title_use_word_styles(self):
        _, document = docx_text(render_lesson_docx("My lesson", RICH))
        styles = [(p.style.name, p.text) for p in document.paragraphs]
        self.assertIn(("Title", "My lesson"), styles)
        self.assertIn(("Heading 1", "Photosynthesis"), styles)
        self.assertIn(("Heading 2", "Learning objectives"), styles)
        self.assertIn(("List Bullet 2", "light"), styles)
        self.assertIn(("List Number", "Warm up"), styles)
        bullet = [s for s, t in styles if t.startswith("Students will be able to name")]
        self.assertEqual(bullet, ["List Bullet"])

    def test_marks_become_run_formatting(self):
        _, document = docx_text(render_lesson_docx("T", RICH))
        runs = {r.text: r for p in document.paragraphs for r in p.runs}
        self.assertTrue(runs["name"].bold)
        self.assertTrue(runs["explain"].italic)
        self.assertTrue(runs["under"].underline)
        self.assertTrue(runs["struck"].font.strike)
        self.assertTrue(runs["2"].font.subscript or runs["2"].font.superscript)

    def test_a_link_is_a_real_hyperlink(self):
        data = render_lesson_docx("T", RICH)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            rels = archive.read("word/_rels/document.xml.rels").decode()
            body = archive.read("word/document.xml").decode()
        self.assertIn('Target="https://example.org/leaf"', rels)
        self.assertIn("<w:hyperlink", body)

    def test_a_table_keeps_its_cells_and_span(self):
        _, document = docx_text(render_lesson_docx("T", RICH))
        table = document.tables[0]
        self.assertEqual(table.cell(0, 0).text, "Step")
        self.assertEqual(table.cell(1, 0).text, "Hook & question")
        # colspan=2: one merged cell across both columns.
        self.assertIs(table.cell(1, 0)._tc, table.cell(1, 1)._tc)

    def test_control_characters_do_not_break_the_file(self):
        content = {
            "type": "doc",
            "content": [
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": "a\x00b\x0bc"}],
                }
            ],
        }
        text, _ = docx_text(render_lesson_docx("T\x01", content))
        self.assertIn("abc", text)

    def test_images_are_never_fetched(self):
        content = {
            "type": "doc",
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "before"},
                        {
                            "type": "image",
                            "attrs": {"src": "http://169.254.169.254/x.png"},
                        },
                    ],
                }
            ],
        }
        with mock.patch("urllib.request.urlopen") as urlopen:
            text, _ = docx_text(render_lesson_docx("T", content))
        urlopen.assert_not_called()
        self.assertIn("before", text)

    def test_round_trip_through_upload_keeps_the_structure(self):
        data = render_lesson_docx("Photosynthesis", RICH)
        again = extract_lesson("export.docx", data).content
        kinds = {node["type"] for node in again["content"]}
        self.assertTrue(
            {"heading", "bullet_list", "ordered_list", "table"} <= kinds, kinds
        )
