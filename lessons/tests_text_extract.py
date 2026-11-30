"""S2 (D/F2, owner Q2 A revised 2026-11-28): reading an uploaded lesson file.

Word (.docx) and PDF only, read without AI (BE-D-03 zero-credit). The
teacher's words and formatting are kept: headings, lists, tables, bold and
italic become the same ProseMirror document assignments use. Pictures are
not imported (counted, for W21). A scan or photo has no text and is refused
(W5). Type is decided by the bytes, never by the name or the declared type.
"""

import io
import json
import zipfile
from unittest import mock

import fitz
from django.test import SimpleTestCase
from docx import Document

from AutoGrader.reason_codes import CodedError
from lessons import text_extract, wording
from lessons.text_extract import extract_lesson

PNG_1PX = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08"
    b"\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?"
    b"\x00\x05\xfe\x02\xfe\xa7\x35\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82"
)


def docx_bytes(build):
    document = Document()
    build(document)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def pdf_bytes(build, pages=1):
    doc = fitz.open()
    for number in range(pages):
        page = doc.new_page()
        build(page, number)
    data = doc.tobytes()
    doc.close()
    return data


def nodes(content, kind):
    """Every node of type `kind`, depth first."""
    found = []

    def walk(node):
        if node.get("type") == kind:
            found.append(node)
        for child in node.get("content", []) or []:
            walk(child)

    walk(content)
    return found


def text_of(node):
    if node.get("type") == "text":
        return node.get("text", "")
    return "".join(text_of(child) for child in node.get("content", []) or [])


def marks_on(content, word):
    for node in nodes(content, "text"):
        if word in node.get("text", ""):
            return {mark["type"] for mark in node.get("marks", []) or []}
    raise AssertionError(f"{word!r} not found")


class CodedAssertions(SimpleTestCase):
    def assertRefused(self, code, call, variant_text=None):
        with self.assertRaises(CodedError) as caught:
            call()
        self.assertEqual(str(caught.exception.reason_code), code)
        if variant_text is not None:
            self.assertEqual(str(caught.exception), variant_text)
        return caught.exception


class DocxTests(CodedAssertions):
    def test_headings_keep_their_level(self):
        def build(d):
            d.add_heading("Photosynthesis", level=1)
            d.add_heading("Learning objectives", level=2)
            d.add_paragraph("Students will be able to name the inputs.")

        result = extract_lesson("lesson.docx", docx_bytes(build))
        headings = [
            (h["attrs"]["level"], text_of(h)) for h in nodes(result.content, "heading")
        ]
        self.assertIn((1, "Photosynthesis"), headings)
        self.assertIn((2, "Learning objectives"), headings)
        paragraphs = [text_of(p) for p in nodes(result.content, "paragraph")]
        self.assertIn("Students will be able to name the inputs.", paragraphs)
        self.assertEqual(result.content["type"], "doc")

    def test_bullet_and_numbered_lists(self):
        def build(d):
            d.add_paragraph("Leaf", style="List Bullet")
            d.add_paragraph("Light", style="List Bullet")
            d.add_paragraph("Warm up", style="List Number")
            d.add_paragraph("Explain", style="List Number")

        result = extract_lesson("lesson.docx", docx_bytes(build))
        bullets = nodes(result.content, "bullet_list")
        ordered = nodes(result.content, "ordered_list")
        self.assertTrue(bullets, json.dumps(result.content)[:500])
        self.assertTrue(ordered, json.dumps(result.content)[:500])
        self.assertEqual(
            [text_of(i) for i in nodes(bullets[0], "list_item")], ["Leaf", "Light"]
        )

    def test_a_table_stays_a_table(self):
        def build(d):
            table = d.add_table(rows=2, cols=2)
            table.cell(0, 0).text = "Objective"
            table.cell(0, 1).text = "Name the inputs"
            table.cell(1, 0).text = "Materials"
            table.cell(1, 1).text = "Leaves, lamp"

        result = extract_lesson("lesson.docx", docx_bytes(build))
        tables = nodes(result.content, "table")
        self.assertEqual(len(tables), 1)
        cells = [text_of(c) for c in nodes(tables[0], "table_cell")]
        self.assertEqual(
            cells, ["Objective", "Name the inputs", "Materials", "Leaves, lamp"]
        )

    def test_bold_and_italic_are_kept(self):
        def build(d):
            p = d.add_paragraph("Plain ")
            p.add_run("strong").bold = True
            p.add_run(" and ")
            p.add_run("slanted").italic = True

        result = extract_lesson("lesson.docx", docx_bytes(build))
        self.assertIn("strong", marks_on(result.content, "strong"))
        self.assertIn("em", marks_on(result.content, "slanted"))

    def test_pictures_are_dropped_and_counted(self):
        def build(d):
            d.add_paragraph("Look at the diagram.")
            d.add_picture(io.BytesIO(PNG_1PX))
            d.add_picture(io.BytesIO(PNG_1PX))

        result = extract_lesson("lesson.docx", docx_bytes(build))
        self.assertEqual(result.pictures_dropped, 2)
        self.assertEqual(nodes(result.content, "image"), [])
        self.assertNotIn("data:", json.dumps(result.content))

    def test_the_image_handler_never_opens_an_image(self):
        # CVE-2025-11849: an external image link in a .docx made mammoth read
        # files from the server. Our handler must not read image bytes at all.
        image = mock.Mock()
        image.open.side_effect = AssertionError("image bytes were read")
        counter = text_extract._PictureCounter()
        self.assertEqual(counter(image), {})
        self.assertEqual(counter.count, 1)
        image.open.assert_not_called()

    def test_markup_typed_as_text_stays_text(self):
        def build(d):
            d.add_paragraph('<script>alert("x")</script> & <b>not bold</b>')

        result = extract_lesson("lesson.docx", docx_bytes(build))
        texts = "".join(text_of(p) for p in nodes(result.content, "paragraph"))
        self.assertIn('<script>alert("x")</script>', texts)
        self.assertNotIn("strong", json.dumps(result.content))

    def test_only_pictures_is_refused_as_no_text(self):
        def build(d):
            d.add_picture(io.BytesIO(PNG_1PX))

        self.assertRefused(
            "LESSON_FILE_NO_TEXT",
            lambda: extract_lesson("scan.docx", docx_bytes(build)),
            wording.FILE_NO_TEXT,
        )

    def test_a_zip_that_is_not_a_word_file_is_unsupported(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("hello.txt", "hi")
        self.assertRefused(
            "FILE_TYPE_UNSUPPORTED",
            lambda: extract_lesson("lesson.docx", out.getvalue()),
            wording.FILE_TYPE_UNSUPPORTED,
        )

    def test_a_damaged_word_file_is_unreadable(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "this is not xml <<<")
        self.assertRefused(
            "FILE_UNREADABLE", lambda: extract_lesson("lesson.docx", out.getvalue())
        )

    def test_a_zip_bomb_is_refused_before_conversion(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "<w:document/>")
            z.writestr(
                "word/media/big.bin", b"\0" * (text_extract.MAX_UNZIPPED_BYTES + 1)
            )
        with mock.patch.object(text_extract.mammoth, "convert_to_html") as convert:
            self.assertRefused(
                "FILE_UNREADABLE", lambda: extract_lesson("lesson.docx", out.getvalue())
            )
        convert.assert_not_called()

    def test_a_javascript_link_is_not_kept(self):
        def build(d):
            p = d.add_paragraph("See ")
            part = d.part
            r_id = part.relate_to(
                "javascript:alert(1)",
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                is_external=True,
            )
            link = p._p.makeelement(
                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}hyperlink",
                {
                    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id": r_id
                },
            )
            run = p.add_run("this")
            link.append(run._r)
            p._p.append(link)

        result = extract_lesson("lesson.docx", docx_bytes(build))
        self.assertNotIn("javascript", json.dumps(result.content))


class PdfTests(CodedAssertions):
    def test_larger_text_becomes_a_heading(self):
        def build(page, _):
            page.insert_text((72, 80), "Photosynthesis", fontsize=22)
            page.insert_text((72, 120), "Plants turn light into sugar.", fontsize=11)
            page.insert_text((72, 136), "They need water and air.", fontsize=11)

        result = extract_lesson("lesson.pdf", pdf_bytes(build))
        headings = [text_of(h) for h in nodes(result.content, "heading")]
        self.assertEqual(headings, ["Photosynthesis"])
        body = " ".join(text_of(p) for p in nodes(result.content, "paragraph"))
        self.assertIn("Plants turn light into sugar.", body)

    def test_bullet_lines_become_a_list(self):
        def build(page, _):
            page.insert_text((72, 80), "Materials", fontsize=11)
            page.insert_text((72, 100), "• Leaves", fontsize=11)
            page.insert_text((72, 116), "• A lamp", fontsize=11)
            page.insert_text((72, 140), "1. Warm up", fontsize=11)
            page.insert_text((72, 156), "2. Explain", fontsize=11)

        result = extract_lesson("lesson.pdf", pdf_bytes(build))
        bullets = nodes(result.content, "bullet_list")
        self.assertEqual(
            [text_of(i) for i in nodes(bullets[0], "list_item")], ["Leaves", "A lamp"]
        )
        ordered = nodes(result.content, "ordered_list")
        self.assertEqual(
            [text_of(i) for i in nodes(ordered[0], "list_item")], ["Warm up", "Explain"]
        )

    def test_bold_text_is_kept(self):
        def build(page, _):
            page.insert_text((72, 80), "Normal words here.", fontsize=11)
            page.insert_text((72, 100), "Important", fontsize=11, fontname="hebo")
            page.insert_text((72, 120), "More normal words.", fontsize=11)

        result = extract_lesson("lesson.pdf", pdf_bytes(build))
        self.assertIn("strong", marks_on(result.content, "Important"))

    def test_a_page_header_repeated_on_every_page_is_dropped(self):
        def build(page, number):
            page.insert_text((72, 30), "Springfield Middle School", fontsize=9)
            page.insert_text((72, 200), f"Body of page {number + 1}.", fontsize=11)

        result = extract_lesson("lesson.pdf", pdf_bytes(build, pages=3))
        everything = json.dumps(result.content)
        self.assertNotIn("Springfield Middle School", everything)
        for n in (1, 2, 3):
            self.assertIn(f"Body of page {n}.", everything)

    def test_pictures_are_dropped_and_counted(self):
        def build(page, _):
            page.insert_text((72, 80), "See the picture.", fontsize=11)
            page.insert_image(fitz.Rect(72, 100, 172, 200), stream=PNG_1PX)

        result = extract_lesson("lesson.pdf", pdf_bytes(build))
        self.assertEqual(result.pictures_dropped, 1)
        self.assertEqual(nodes(result.content, "image"), [])

    def test_a_scan_has_no_text(self):
        def build(page, _):
            page.insert_image(page.rect, stream=PNG_1PX)

        self.assertRefused(
            "LESSON_FILE_NO_TEXT",
            lambda: extract_lesson("scan.pdf", pdf_bytes(build)),
            wording.FILE_NO_TEXT,
        )

    def test_a_password_protected_pdf_is_unreadable(self):
        doc = fitz.open()
        doc.new_page().insert_text((72, 80), "Secret lesson", fontsize=11)
        data = doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u"
        )
        self.assertRefused(
            "FILE_UNREADABLE", lambda: extract_lesson("lesson.pdf", data)
        )

    def test_a_damaged_pdf_is_unreadable(self):
        self.assertRefused(
            "FILE_UNREADABLE",
            lambda: extract_lesson("lesson.pdf", b"%PDF-1.7\n garbage garbage"),
        )

    def test_too_many_pages_is_too_large(self):
        def build(page, number):
            page.insert_text((72, 80), f"Page {number}", fontsize=11)

        with mock.patch.object(text_extract, "MAX_PDF_PAGES", 2):
            error = self.assertRefused(
                "FILE_TOO_LARGE",
                lambda: extract_lesson("lesson.pdf", pdf_bytes(build, 3)),
            )
        self.assertEqual(error.params["dimension"], "pages")

    def test_a_ruled_table_stays_a_table(self):
        def build(page, _):
            page.insert_text((72, 60), "Plan", fontsize=11)
            x0, y0, w, h = 72, 80, 200, 24
            for row in range(3):
                for col in range(2):
                    rect = fitz.Rect(
                        x0 + col * w,
                        y0 + row * h,
                        x0 + (col + 1) * w,
                        y0 + (row + 1) * h,
                    )
                    page.draw_rect(rect, color=(0, 0, 0), width=1)
                    page.insert_text(
                        (rect.x0 + 4, rect.y0 + 16), f"r{row}c{col}", fontsize=10
                    )

        result = extract_lesson("lesson.pdf", pdf_bytes(build))
        tables = nodes(result.content, "table")
        self.assertEqual(len(tables), 1, json.dumps(result.content)[:800])
        cells = [text_of(c) for c in nodes(tables[0], "table_cell")] + [
            text_of(c) for c in nodes(tables[0], "table_header")
        ]
        self.assertCountEqual(cells, [f"r{r}c{c}" for r in range(3) for c in range(2)])
        # The cell text is not repeated as loose paragraphs.
        loose = [text_of(p) for p in nodes(result.content, "paragraph")]
        self.assertNotIn("r1c1", " ".join(p for p in loose if "r1c1" == p))


class TypeAndSizeTests(CodedAssertions):
    def test_an_empty_file(self):
        self.assertRefused("FILE_EMPTY", lambda: extract_lesson("lesson.pdf", b""))

    def test_a_file_over_the_upload_limit(self):
        with mock.patch.object(text_extract, "max_upload_size_bytes", return_value=10):
            error = self.assertRefused(
                "FILE_TOO_LARGE",
                lambda: extract_lesson("lesson.pdf", b"%PDF-" + b"x" * 20),
            )
        self.assertEqual(error.params["dimension"], "bytes")

    def test_an_image_is_unsupported_with_the_lesson_text(self):
        error = self.assertRefused(
            "FILE_TYPE_UNSUPPORTED",
            lambda: extract_lesson("photo.png", PNG_1PX),
            wording.FILE_TYPE_UNSUPPORTED,
        )
        self.assertFalse(error.remediation)

    def test_an_old_word_file_is_unsupported(self):
        ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100
        self.assertRefused(
            "FILE_TYPE_UNSUPPORTED", lambda: extract_lesson("lesson.doc", ole)
        )

    def test_the_bytes_decide_not_the_name(self):
        def build(page, _):
            page.insert_text((72, 80), "Real PDF content", fontsize=11)

        result = extract_lesson("misnamed.docx", pdf_bytes(build))
        self.assertIn("Real PDF content", json.dumps(result.content))
