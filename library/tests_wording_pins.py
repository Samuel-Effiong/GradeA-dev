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
    # Copy-in of an assignment with no questions yet (owner B, 2026-12-18).
    "NOT_READY_TO_COPY": (
        "This assignment isn't ready to copy yet. Wait until its questions are "
        "ready, then try again."
    ),
}


class LibraryWordingPinTests(SimpleTestCase):
    def test_each_text_is_the_approved_text(self):
        for name, text in APPROVED.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(wording, name), text)

    def test_the_not_ready_code_carries_the_approved_text(self):
        from audit.enums import ReasonCode
        from AutoGrader.reason_codes import REASON_CODES

        spec = REASON_CODES[ReasonCode("ASSIGNMENT_NOT_READY_TO_COPY")]
        self.assertEqual(spec.message, APPROVED["NOT_READY_TO_COPY"])
