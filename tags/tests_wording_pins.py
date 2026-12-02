"""D/F2 C2: the tag merge and department tag texts the owner approved,
pinned word for word (T1-T3 approved 2026-11-30; T4 is the activity log
label, pinned in audit/tests_wording_pins_df2.py). A failure here means a
text changed: that needs the owner again.
"""

from django.test import SimpleTestCase

from tags import wording

APPROVED = {
    # T1
    "MERGE_SAME": "Choose a different tag to merge into.",
    # T2
    "MERGE_TYPE_MISMATCH": "You can only merge tags of the same type.",
    # T3
    "DEPARTMENT_NAME_TAKEN": 'This department already has a {tag_type} tag named "{name}".',
}


class TagWordingPinTests(SimpleTestCase):
    def test_each_text_is_the_approved_text(self):
        for name, text in APPROVED.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(wording, name), text)
