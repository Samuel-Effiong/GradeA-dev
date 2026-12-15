"""
Owner, 2026-12-15 (1 yes, 2 B, 3 A): a total that doesn't match the sum of
its question scores is flagged AND in "Needs review", whoever made it
differ, the teacher's own total-only edit included. Only numbers that match
clear it. A student is sent none of it, and a paper back in the queue only
for this never shows its student "Needs Review".

Run with:
    python manage.py test students.tests_score_mismatch_teacher_flag
"""

import copy
import importlib
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps as django_apps
from django.core import mail
from django.db import connection
from django.utils import timezone

from ai_processor.extraction_flags import OFF_TOPIC
from audit.models import AuditEvent
from students.models import StudentSubmission
from students.review_state import open_reasons, review_state
from students.tests_h242_submission_flags import CLEAN, answer
from students.tests_post_grading_submission_lock import VALID_GRADE
from students.tests_review_flags import QUESTION_KIND_REPLIES
from students.tests_score_mismatch import CONFIRMED, KIND, MismatchBase, breakdown

MIGRATION = "students.migrations.0052_flag_teacher_score_mismatch"
OTHER = {"type": "ai_reply_corrected"}
#: An upload flag on one answer: the student is shown "Needs Review" for it.
FLAGGED_REPLY = dict(
    CLEAN, answers=[answer(1, html="4"), QUESTION_KIND_REPLIES[OFF_TOPIC]]
)
LATER = (timezone.now() + timedelta(days=1)).isoformat()
COLUMNS = ("needs_review", "review_reasons", "review_severity", "review_tier")


def module():
    return importlib.import_module(MIGRATION)


def migrate():
    module().flag_mismatches(django_apps, SimpleNamespace(connection=connection))


def unmigrate():
    module().unflag_mismatches(django_apps, SimpleNamespace(connection=connection))


def entries(reasons):
    return [r for r in reasons or [] if isinstance(r, dict) and r.get("type") == KIND]


class Base(MismatchBase):
    tag = "smt"

    def state(self, submission):
        return StudentSubmission.objects.values(*COLUMNS).get(pk=submission.pk)


class TheTeachersEditTest(Base):
    tag = "smt-e"

    def test_a_total_only_edit_is_flagged_and_queued(self):
        submission = self.paper(score=15)
        self.assert_not_flagged(submission)
        reply = self.edit(submission, score=18)
        self.assertIsNotNone(self.flag(reply))
        self.assertIs(reply["needs_review"], True)
        self.assertIs(reply["flagged_for_review"], True)
        self.assertEqual(len(entries(submission.review_reasons)), 1)
        self.assertEqual(submission.review_tier, "moderate")
        self.assertIsNotNone(submission.review_severity)
        self.assert_flagged(submission, queued=True)
        self.assert_student_told_nothing(submission)

    def test_a_second_edit_that_still_differs_keeps_it(self):
        submission = self.paper(score=15)
        self.edit(submission, score=18)
        reply = self.edit(submission, score=19)
        self.assertIs(reply["needs_review"], True)
        open_ones = open_reasons(submission.review_reasons)
        self.assertEqual([r.get("type") for r in open_ones], [KIND])
        self.assertEqual(submission.review_tier, "moderate")
        self.assert_flagged(submission, queued=True, total=19)

    def test_an_edit_leaves_other_reasons_resolved_and_keeps_the_mismatch(self):
        submission = self.paper(
            score=15,
            needs_review=True,
            review_reasons=[{"type": "answers_unreadable", "left_out": "all"}],
            review_severity=1.0,
            review_tier="critical",
        )
        self.edit(submission, score=18)
        self.assertTrue(submission.needs_review)
        self.assertEqual(
            [r.get("resolved") or r.get("type") for r in submission.review_reasons],
            ["answers_unreadable", "overridden", KIND],
        )
        self.assertEqual(submission.review_tier, "moderate")
        self.assert_flagged(submission, queued=True)

    def test_mark_reviewed_clears_it_until_a_score_changes(self):
        submission = self.paper(score=15)
        self.edit(submission, score=18)
        reply = self.confirm(submission)
        self.assertIs(reply["needs_review"], False)
        self.assertIs(reply["flagged_for_review"], False)
        self.assertEqual(submission.review_reasons[-1]["resolved"], "confirmed")
        # The message is still there for the teacher to read.
        self.assert_flagged(submission, queued=False)

        # The same numbers saved again, or only read: still cleared.
        self.edit(submission, score=18)
        self.assertFalse(submission.needs_review)
        self.assert_flagged(submission, queued=False)

        # A changed total that still differs: back in the queue.
        reply = self.edit(submission, score=19)
        self.assertIs(reply["needs_review"], True)
        self.assert_flagged(submission, queued=True, total=19)
        self.assert_student_told_nothing(submission)

    def test_a_regrade_that_does_not_add_up_flags_it_again(self):
        submission = self.paper(score=15)
        self.edit(submission, score=18)
        self.confirm(submission)
        StudentSubmission.objects.filter(pk=submission.pk).update(is_published=False)
        submission.refresh_from_db()
        submission = self.grade(submission, breakdown_grade(4, 3))
        self.assertTrue(submission.needs_review)
        self.assert_flagged(submission, queued=True, total=8, questions=7)

    def test_matching_numbers_clear_it_either_way(self):
        for name, fix in (
            ("the total put back", {"score": 15}),
            ("the questions made to match", {"question_scores": {"1": 13}}),
        ):
            with self.subTest(name):
                submission = self.paper(score=15)
                self.edit(submission, score=18)
                reply = self.edit(submission, **fix)
                self.assertIs(reply["needs_review"], False)
                self.assertIsNone(self.flag(reply))
                self.assert_not_flagged(submission)
                self.assertNotIn(str(submission.pk), self.queue())

    def test_an_edit_that_matches_keeps_other_reasons_resolved(self):
        """Already so: a matching save records "overridden" and leaves the
        queue, as before the ruling."""
        submission = self.paper(
            score=15,
            needs_review=True,
            review_reasons=[OTHER],
            review_severity=review_state([OTHER])[0],
            review_tier="moderate",
        )
        reply = self.edit(submission, score=15)
        self.assertIs(reply["needs_review"], False)
        self.assertEqual(
            [r.get("resolved") for r in submission.review_reasons],
            [None, "overridden"],
        )

    def test_a_student_never_sees_needs_review_for_it(self):
        """A paper whose upload flag a teacher already dealt with, put back
        in the queue only by a total-only edit."""
        submission = self.paper(
            score=15,
            reply=FLAGGED_REPLY,
            needs_review=False,
            review_reasons=None,
        )
        before = self.student_pages(submission)
        self.assertIs(before[0]["flagged_for_review"], False)
        self.edit(submission, score=18)
        self.assertTrue(submission.needs_review)
        self.assert_flagged(submission, queued=True)
        for page in self.student_pages(submission):
            self.assertIs(page["flagged_for_review"], False)
            self.assertNotIn(KIND, str(page))
            self.assertNotIn("doesn't match the sum", str(page))

    def test_an_open_upload_flag_still_shows_the_student(self):
        """Unchanged: a flag not yet reviewed shows "Needs Review", with or
        without a mismatch beside it."""
        submission = self.grade(self.upload(FLAGGED_REPLY), breakdown_grade(4, 3))
        self.assertTrue(submission.needs_review)
        self.assertTrue(entries(submission.review_reasons))
        for page in self.student_pages(submission):
            self.assertIs(page["flagged_for_review"], True)


def breakdown_grade(*scores):
    return {
        **copy.deepcopy(VALID_GRADE),
        "question_evaluations": breakdown(*scores)["question_evaluations"],
    }


class MigrationTest(Base):
    tag = "smt-m"

    def everything(self):
        """Every column but the four the migration owns."""
        return [
            {k: v for k, v in r.items() if k not in COLUMNS}
            for r in StudentSubmission.objects.order_by("pk").values()
        ]

    def test_forward_back_and_forward(self):
        by_hand = breakdown(10, 5, manual_override={"reconciled": False})
        flagged = [
            # 0051 left these out as the teacher's own.
            self.paper(feedback=by_hand, was_regraded=True),
            self.paper(ai_score=15, was_regraded=True),
            # ... and these as reviewed.
            self.paper(review_reasons=[OTHER, CONFIRMED]),
            self.paper(review_reasons=[CONFIRMED]),
            # An old flag a teacher dealt with: the student is still shown
            # nothing (below).
            self.paper(reply=FLAGGED_REPLY, needs_review=False, review_reasons=None),
        ]
        left_alone = [
            self.paper(score=15),  # matches
            self.paper(score=Decimal("15.01")),  # within the tolerance
            self.paper(
                needs_review=True,
                review_reasons=[
                    {"type": KIND, "total_score": 18, "questions_total": 15}
                ],
                review_tier="moderate",
            ),  # already has the entry (0051's)
            self.paper(graded_at=None),
            self.paper(feedback="odd"),
            # Marked reviewed after its last score change.
            self.paper(review_reasons=[OTHER, {**CONFIRMED, "at": LATER}]),
            self.paper(review_reasons="odd"),
            self.paper(review_reasons={"odd": 1}),
        ]
        before = {p.pk: self.state(p) for p in (*flagged, *left_alone)}
        students = {p.pk: self.student_pages(p) for p in flagged}
        rest = self.everything()
        events, sent = AuditEvent.objects.count(), len(mail.outbox)

        def check_forward():
            for submission in flagged:
                state = self.state(submission)
                self.assertIs(state["needs_review"], True)
                self.assertEqual(len(entries(state["review_reasons"])), 1)
                self.assertEqual(state["review_tier"], "moderate")
                self.assertIsNotNone(state["review_severity"])
                self.assert_flagged(submission, queued=True)
                self.assertEqual(
                    self.student_pages(submission), students[submission.pk]
                )
            for submission in left_alone:
                self.assertEqual(self.state(submission), before[submission.pk])

        with self.assertLogs(MIGRATION, level="INFO") as logs:
            migrate()
        self.assertIn(str(len(flagged)), logs.output[0])
        for submission in flagged:
            self.assertNotIn(str(submission.pk), "".join(logs.output))
        check_forward()
        migrate()  # a second run adds nothing
        check_forward()
        unmigrate()
        for pk, state in before.items():
            self.assertEqual(
                StudentSubmission.objects.values(*COLUMNS).get(pk=pk), state
            )
        unmigrate()
        migrate()
        check_forward()
        self.assertEqual(self.everything(), rest)
        self.assertEqual(AuditEvent.objects.count(), events)
        self.assertEqual(len(mail.outbox), sent)

    def test_back_leaves_0051s_entries(self):
        stored = {"type": KIND, "total_score": 18, "questions_total": 15}
        submission = self.paper(
            needs_review=True, review_reasons=[stored], review_tier="moderate"
        )
        state = self.state(submission)
        migrate()
        unmigrate()
        self.assertEqual(self.state(submission), state)

    def test_more_rows_than_one_batch(self):
        papers = [self.paper(ai_score=15, was_regraded=True) for _ in range(5)]
        with patch.object(module(), "BATCH_SIZE", 2):
            migrate()
        for submission in papers:
            self.assertIs(self.state(submission)["needs_review"], True)
