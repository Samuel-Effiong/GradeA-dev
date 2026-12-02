"""D/F2: the activity log labels the owner approved, pinned word for word
(W16, approved 2026-11-28; T4 "Tag merged", approved 2026-11-30). A failure
here means a label changed: that needs the owner again.
"""

from django.test import SimpleTestCase

from audit.enums import AuditAction
from audit.serializers import _TARGET_LABEL


class DF2ActivityLabelPinTests(SimpleTestCase):
    def test_action_labels(self):
        for action, label in (
            (AuditAction.TAG_MERGE, "Tag merged"),  # T4
            (AuditAction.LESSON_COPY, "Lesson copied"),  # W16
            (AuditAction.LIBRARY_DELETE, "Library assignment removed"),  # W16
        ):
            with self.subTest(action=action.value):
                self.assertEqual(action.label, label)

    def test_kind_labels(self):  # W16
        self.assertEqual(_TARGET_LABEL["Lesson"], "Lesson")
        self.assertEqual(_TARGET_LABEL["LibraryEntry"], "Library assignment")
