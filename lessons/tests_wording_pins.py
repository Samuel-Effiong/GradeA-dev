"""D/F2: the lesson texts the owner approved, pinned word for word.

W3, W4, W5, W21 are copied from docs/evidence/epic-d-f2/OWNER_SHEET.md
(approved 2026-11-28); W19 reuses the assignment PDF busy text
(assignments/views.py download_pdf); L1 and L3 were approved as written on
2026-11-30. A failure here means a text changed: that needs the owner again.
"""

from django.test import SimpleTestCase

from lessons import wording

APPROVED = {
    # W3
    "FILE_TYPE_UNSUPPORTED": (
        "This file type isn't supported. Upload a PDF or a Word document."
    ),
    # W4
    "FILE_UNREADABLE": "We couldn't open this file. Try another copy of it.",
    # W5
    "FILE_NO_TEXT": (
        "We couldn't find any text in this file. It may be a scan. Upload a PDF "
        "or Word document that contains text."
    ),
    # W19
    "PDF_BUSY": (
        "The server is busy generating PDFs right now. Please try again in a moment."
    ),
    # W21
    "PICTURES_NOT_IMPORTED": (
        "Pictures in your file weren't imported. Add them in the editor if you "
        "need them."
    ),
    # L1
    "TOO_LARGE": "This lesson is too long. A lesson can have up to 500 KB of text.",
    # L3
    "DELETE_NOT_ALLOWED": (
        "Only the teacher who added this lesson or your school admin can delete it."
    ),
}


class LessonWordingPinTests(SimpleTestCase):
    def test_each_text_is_the_approved_text(self):
        for name, text in APPROVED.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(wording, name), text)
