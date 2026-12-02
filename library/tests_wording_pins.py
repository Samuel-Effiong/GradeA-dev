"""D/F2: the library texts the owner approved, pinned word for word.

LB2-LB4 were approved as written on 2026-11-30. A failure here means a text
changed: that needs the owner again.
"""

from django.test import SimpleTestCase

from library import wording

APPROVED = {
    # LB2
    "VERSION_REQUIRED": "This library assignment has changed. Reload it and try again.",
    # LB3
    "DELETE_NOT_ALLOWED": (
        "Only the teacher who added this library assignment, or a school admin, can "
        "remove it."
    ),
    # LB4
    "ADMIN_MAY_NOT_EDIT": (
        "School admins can't edit library assignments. Ask a teacher in the "
        "department to edit it."
    ),
}


class LibraryWordingPinTests(SimpleTestCase):
    def test_each_text_is_the_approved_text(self):
        for name, text in APPROVED.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(wording, name), text)
