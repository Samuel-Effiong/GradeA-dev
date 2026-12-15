"""
A paper whose total score doesn't match the sum of its question scores is
flagged to its teacher (owner, 2026-12-13).

- Any mismatch: the flag is shown and the paper is in "Needs review", the
  teacher's own total edit included (owner, 2026-12-15; see
  students/tests_score_mismatch_teacher_flag.py). Until then a teacher's
  edit was flagged and kept out of the queue: migration 0051's rule.
- The flag goes away once the numbers match. A student is sent none of it.

Run with:
    python manage.py test students.tests_score_mismatch
"""

import copy
import importlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps as django_apps
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from ai_processor.extraction_flags import OFF_TOPIC
from audit.models import AuditEvent
from students import score_mismatch
from students.models import StudentSubmission
from students.review_state import review_state, teacher_review_reasons
from students.tests_h242_submission_flags import CLEAN, answer
from students.tests_no_grade_tell_before_release import plain
from students.tests_post_grading_submission_lock import VALID_GRADE
from students.tests_review_flags import QUESTION_KIND_REPLIES, Base

MIGRATION = "students.migrations.0051_flag_score_mismatch"
KIND = "score_mismatch"
CONFIRMED = {"resolved": "confirmed", "by": "t", "at": "2026-12-13T09:00:00+00:00"}


def breakdown(*scores, **extra):
    return {
        "grading_summary": {
            "total_score": 0,
            "max_total_points": 100,
            "percentage": 0,
        },
        "question_evaluations": [
            {"question_number": n, "score_awarded": score, "max_points": 50}
            for n, score in enumerate(scores, 1)
        ],
        **extra,
    }


def row(score=18, scores=(10, 5), ai_score=18, was_regraded=False, **extra):
    """A graded row's own numbers, unsaved."""
    feedback = extra.pop("feedback", None) or breakdown(*scores)
    return SimpleNamespace(
        score=score,
        ai_score=ai_score,
        was_regraded=was_regraded,
        graded_at=timezone.now(),
        feedback=feedback,
        **extra,
    )


class TheNumbersTest(SimpleTestCase):
    def sentence(self, score, *scores):
        reason = score_mismatch.reason_for(row(score=score, scores=scores))
        if reason is None:
            return None
        [sent] = teacher_review_reasons([reason])
        self.assertEqual(sent["level"], "assignment")
        return sent["message"]

    def test_the_owners_sentence(self):
        self.assertEqual(
            self.sentence(18, 10, 5),
            "The total score (18) doesn't match the sum of the question scores (15).",
        )

    def test_no_trailing_zeros_and_two_decimals(self):
        for score, scores, shown in (
            (Decimal("18.00"), (10.0, 5.5), ("18", "15.5")),
            (Decimal("18.50"), (10, 5.25), ("18.5", "15.25")),
            ("18.25", (10, 0), ("18.25", "10")),
            (20, (33.333333, 33.333333), ("20", "66.67")),
            (Decimal("100.00"), (0, 0), ("100", "0")),
        ):
            with self.subTest(score=score):
                self.assertEqual(
                    self.sentence(score, *scores),
                    f"The total score ({shown[0]}) doesn't match the sum of the "
                    f"question scores ({shown[1]}).",
                )

    def test_the_tolerance_is_one_hundredth(self):
        for total in (14.99, 15, 15.01):
            self.assertIsNone(self.sentence(total, 10, 5), total)
        self.assertIsNotNone(self.sentence(15.02, 10, 5))
        # Thirds, summed whole and rounded once as grading does.
        self.assertIsNone(self.sentence(Decimal("10.00"), 3.333333, 3.333333, 3.333333))

    def test_two_numbers_that_differ_are_never_printed_alike(self):
        for thousandths in range(11, 31):
            for base in ("18", "17.995", "17.994", "18.004"):
                low = Decimal(base)
                high = low + Decimal(thousandths) / 1000
                for score, total in ((high, low), (low, high)):
                    reason = score_mismatch.reason_for(
                        row(score=score, scores=(float(total),))
                    )
                    with self.subTest(score=score, total=total):
                        self.assertNotEqual(
                            reason["total_score"], reason["questions_total"]
                        )

    def test_no_flag_without_a_whole_breakdown(self):
        for feedback in (
            None,
            "text",
            [],
            {"question_evaluations": []},
            {"question_evaluations": "x"},
            {"question_evaluations": [1, 2]},
            {"question_evaluations": [{"score_awarded": 1}, {"score_awarded": None}]},
            {"question_evaluations": [{"score_awarded": "1"}]},
            {"question_evaluations": [{"score_awarded": True}]},
            {"question_evaluations": [{"score_awarded": float("nan")}]},
            {"question_evaluations": [{"score_awarded": 1e300}]},
            {"question_evaluations": [{}]},
        ):
            with self.subTest(feedback=feedback):
                paper = row()
                paper.feedback = feedback
                self.assertIsNone(score_mismatch.reason_for(paper))
                self.assertFalse(score_mismatch.needs_queue(paper))
        for score in (None, "x", "NaN", float("inf")):
            with self.subTest(score=score):
                self.assertIsNone(score_mismatch.reason_for(row(score=score)))

    def test_an_ungraded_row_is_not_flagged(self):
        paper = row()
        paper.graded_at = None
        self.assertIsNone(score_mismatch.reason_for(paper))

    def test_who_caused_it(self):
        by_hand = breakdown(10, 5, manual_override={"reconciled": False})
        summed = breakdown(10, 5, manual_override={"reconciled": True})
        for name, paper, queued in (
            ("the system", row(), True),
            ("a total edit", row(feedback=by_hand, was_regraded=True), False),
            ("an old total edit", row(was_regraded=True, ai_score=15), False),
            (
                "an old total edit, within the tolerance",
                row(was_regraded=True, ai_score=Decimal("15.01")),
                False,
            ),
            ("an old edit, the AI's own total off", row(was_regraded=True), True),
            (
                "an old edit, no AI score",
                row(was_regraded=True, ai_score=None),
                True,
            ),
            ("never edited", row(ai_score=15), True),
            (
                "a question edit that did not add up",
                row(feedback=summed, was_regraded=True, ai_score=15),
                True,
            ),
        ):
            with self.subTest(name):
                self.assertIsNotNone(score_mismatch.reason_for(paper))
                self.assertIs(score_mismatch.needs_queue(paper), queued)

    def test_it_ranks_as_moderate(self):
        self.assertEqual(
            review_state([score_mismatch.reason_for(row())])[1], "moderate"
        )


class MismatchBase(Base):
    tag = "sm"

    def call(self, method, name, submission, data=None):
        self.client.force_authenticate(user=self.teacher)
        with (
            patch("students.views.notify_student_of_graded_submission"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = getattr(self.client, method)(
                reverse(name, kwargs={"pk": submission.pk}), data, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        submission.refresh_from_db()
        return plain(response.data)

    def edit(self, submission, **data):
        return self.call("patch", "student-submission-update-grade", submission, data)

    def confirm(self, submission):
        return self.call("post", "student-submission-mark-reviewed", submission)

    def paper(self, score=18, scores=(10, 5), reply=CLEAN, **columns):
        """A paper graded by the real save, then given these numbers as an
        old row holds them: nothing stored says they differ."""
        submission = self.grade(self.upload(reply), copy.deepcopy(VALID_GRADE))
        columns = {
            "score": score,
            "ai_score": score,
            "max_points": 100,
            "feedback": breakdown(*scores),
            **columns,
        }
        StudentSubmission.objects.filter(pk=submission.pk).update(**columns)
        submission.refresh_from_db()
        return submission

    def flag(self, page):
        found = [r for r in page["review_reasons"] or [] if r["type"] == KIND]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def queue(self):
        return [
            str(r["id"]) for r in self.list_rows(self.teacher, {"needs_review": "true"})
        ]

    def assert_flagged(self, submission, *, queued, total=18, questions=15):
        for route in (self.detail, self.list_row):
            page = route(self.teacher, submission)
            with self.subTest(route=route.__name__):
                self.assertEqual(
                    self.flag(page),
                    {
                        "type": KIND,
                        "total_score": total,
                        "questions_total": questions,
                        "message": (
                            f"The total score ({total}) doesn't match the sum of "
                            f"the question scores ({questions})."
                        ),
                        "level": "assignment",
                    },
                )
                self.assertIs(page["needs_review"], queued)
                self.assertIs(page["flagged_for_review"], queued)
        self.assertIs(self.assignment_row(submission)["flagged_for_review"], queued)
        self.assertEqual(str(submission.pk) in self.queue(), queued)

    def assert_not_flagged(self, submission):
        for route in (self.detail, self.list_row):
            self.assertIsNone(self.flag(route(self.teacher, submission)))

    def student_pages(self, submission):
        return [
            self.detail(submission.student, submission),
            self.list_row(submission.student, submission),
        ]

    def assert_student_told_nothing(self, submission, flagged=False):
        for published in (False, True):
            StudentSubmission.objects.filter(pk=submission.pk).update(
                is_published=published
            )
            for page in self.student_pages(submission):
                with self.subTest(published=published):
                    self.assertIsNone(page.get("review_reasons"))
                    self.assertIsNone(page.get("pending_result"))
                    self.assertIs(page["flagged_for_review"], flagged)
                    self.assertNotIn(KIND, str(page))
                    self.assertNotIn("doesn't match the sum", str(page))


class OnThePagesTest(MismatchBase):
    tag = "sm-p"

    def test_a_total_only_edit_is_flagged_and_queued(self):
        """Owner, 2026-12-15: was kept out of the queue."""
        submission = self.paper(score=15)
        self.assert_not_flagged(submission)
        reply = self.edit(submission, score=18)
        self.assertIsNotNone(self.flag(reply))
        self.assertIs(reply["needs_review"], True)
        self.assertEqual([r["type"] for r in submission.review_reasons], [KIND])
        self.assert_flagged(submission, queued=True)
        self.assert_student_told_nothing(submission)

    def test_it_goes_when_the_questions_are_made_to_match(self):
        submission = self.paper(score=15)
        self.edit(submission, score=18)
        reply = self.edit(submission, question_scores={"1": 13})
        self.assertIsNone(self.flag(reply))
        self.assertEqual(float(submission.score), 18.0)
        self.assert_not_flagged(submission)

    def test_it_goes_when_the_total_is_put_back(self):
        submission = self.paper(score=15)
        self.edit(submission, score=18)
        self.assertIsNone(self.flag(self.edit(submission, score=15)))
        self.assert_not_flagged(submission)

    def test_an_old_total_edit_is_flagged_and_queued_only_by_0052(self):
        submission = self.paper(ai_score=15, was_regraded=True)
        self.assert_flagged(submission, queued=False)

    def test_a_stored_entry_never_goes_stale(self):
        # Stored with other numbers: what is sent is the row's own.
        stored = {"type": KIND, "total_score": 1, "questions_total": 2}
        submission = self.paper(needs_review=True, review_reasons=[stored])
        self.assert_flagged(submission, queued=True)
        StudentSubmission.objects.filter(pk=submission.pk).update(score=15)
        self.assert_not_flagged(submission)

    def test_the_grading_save_queues_a_grade_that_does_not_add_up(self):
        grading = {
            **copy.deepcopy(VALID_GRADE),
            "question_evaluations": breakdown(4, 3)["question_evaluations"],
        }
        submission = self.grade(self.upload(CLEAN), grading)
        self.assertTrue(submission.needs_review)
        self.assertEqual(submission.review_tier, "moderate")
        self.assertEqual(
            submission.review_reasons,
            [{"type": KIND, "total_score": 8, "questions_total": 7}],
        )
        self.assert_flagged(submission, queued=True, total=8, questions=7)
        self.assert_student_told_nothing(submission)

        grading["question_evaluations"] = breakdown(4, 4)["question_evaluations"]
        StudentSubmission.objects.filter(pk=submission.pk).update(is_published=False)
        submission.refresh_from_db()
        submission = self.grade(submission, grading)
        self.assertFalse(submission.needs_review)
        self.assertIsNone(submission.review_reasons)

    def test_a_reviewed_paper_keeps_the_flag_and_stays_out_of_the_queue(self):
        submission = self.paper()
        migrate()
        self.assert_flagged(submission, queued=True)
        reply = self.confirm(submission)
        self.assertIsNotNone(self.flag(reply))
        for _ in range(2):
            self.assert_flagged(submission, queued=False)
            migrate()
            submission.refresh_from_db()
            self.assertFalse(submission.needs_review)

    def test_a_held_regrade_is_compared_with_its_own_numbers(self):
        held = {
            "score": "9.00",
            "ai_score": "9.00",
            "review_reasons": None,
            "feedback": breakdown(5, 3),
            "graded_at": timezone.now().isoformat(),
        }
        submission = self.paper(score=15, is_published=True, pending_result=held)
        page = self.detail(self.teacher, submission)
        self.assertIsNone(self.flag(page))
        found = self.flag(page["pending_result"])
        self.assertEqual((found["total_score"], found["questions_total"]), (9, 8))

        # The other way round: the released numbers differ, the held do not.
        held["feedback"] = breakdown(5, 4)
        StudentSubmission.objects.filter(pk=submission.pk).update(
            score=18, pending_result=held
        )
        page = self.detail(self.teacher, submission)
        self.assertIsNotNone(self.flag(page))
        self.assertIsNone(self.flag(page["pending_result"]))
        self.assert_student_told_nothing(submission)

    def test_the_list_makes_no_query_for_it(self):
        def queries():
            cache.clear()
            self.client.force_authenticate(user=self.teacher)
            with CaptureQueriesContext(connection) as found:
                response = self.client.get(reverse("student-submission-list"))
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return len(found)

        self.paper(score=15)
        before = queries()
        for _ in range(4):
            self.paper()
        self.assertEqual(queries(), before)


def module():
    return importlib.import_module(MIGRATION)


def migrate():
    module().flag_mismatches(django_apps, SimpleNamespace(connection=connection))


def unmigrate():
    module().unflag_mismatches(django_apps, SimpleNamespace(connection=connection))


class MigrationTest(MismatchBase):
    tag = "sm-m"

    COLUMNS = ("needs_review", "review_reasons", "review_severity", "review_tier")
    ENTRY = {"type": KIND, "total_score": 18, "questions_total": 15}

    def state(self, submission):
        return StudentSubmission.objects.values(*self.COLUMNS).get(pk=submission.pk)

    def everything(self):
        """Every column but the four the migration owns."""
        return [
            {k: v for k, v in r.items() if k not in self.COLUMNS}
            for r in StudentSubmission.objects.order_by("pk").values()
        ]

    def test_forward_back_and_forward(self):
        other = {"type": "ai_reply_corrected"}
        off_queue = self.paper()
        queued = self.paper(
            needs_review=True,
            review_reasons=[other],
            review_severity=review_state([other])[0],
            review_tier="moderate",
        )
        left_alone = [
            self.paper(score=15),
            self.paper(ai_score=15, was_regraded=True),
            self.paper(review_reasons=[other, CONFIRMED]),
            self.paper(
                feedback=breakdown(10, 5, manual_override={"reconciled": False})
            ),
            self.paper(graded_at=None),
            self.paper(feedback="odd"),
            self.paper(feedback={"question_evaluations": [None]}),
            self.paper(review_reasons="odd"),
            self.paper(review_reasons={"odd": 1}),
        ]
        before = {p.pk: self.state(p) for p in (off_queue, queued, *left_alone)}
        rest = self.everything()
        events, sent = AuditEvent.objects.count(), len(mail.outbox)

        def check_forward():
            for submission, reasons in (
                (off_queue, [self.ENTRY]),
                (queued, [other, self.ENTRY]),
            ):
                state = self.state(submission)
                self.assertIs(state["needs_review"], True)
                self.assertEqual(state["review_reasons"], reasons)
                self.assertEqual(
                    (state["review_severity"], state["review_tier"]),
                    review_state(reasons),
                )
            for submission in left_alone:
                self.assertEqual(self.state(submission), before[submission.pk])

        migrate()
        check_forward()
        migrate()  # a second run adds nothing
        check_forward()
        unmigrate()
        for pk, state in before.items():
            self.assertEqual(
                StudentSubmission.objects.values(*self.COLUMNS).get(pk=pk), state
            )
        unmigrate()
        migrate()
        check_forward()
        # No grade, feedback or other column changed; nobody was told.
        self.assertEqual(self.everything(), rest)
        self.assertEqual(AuditEvent.objects.count(), events)
        self.assertEqual(len(mail.outbox), sent)

    def test_back_keeps_a_review(self):
        submission = self.paper()
        migrate()
        self.confirm(submission)
        unmigrate()
        state = self.state(submission)
        self.assertIs(state["needs_review"], False)
        self.assertEqual(
            [r["resolved"] for r in state["review_reasons"]], ["confirmed"]
        )
        migrate()
        self.assertEqual(self.state(submission), state)

    def test_more_rows_than_one_batch(self):
        papers = [self.paper() for _ in range(5)]
        with (
            patch.object(module(), "BATCH_SIZE", 2),
            self.assertLogs(MIGRATION, level="INFO") as logs,
        ):
            migrate()
        for submission in papers:
            self.assertIs(self.state(submission)["needs_review"], True)
        # A count, and no row's id.
        self.assertEqual(len(logs.records), 1)
        self.assertIn("5", logs.output[0])
        for submission in papers:
            self.assertNotIn(str(submission.pk), logs.output[0])

    def test_a_student_is_never_shown_needs_review_by_it(self):
        # An upload flag the teacher already dealt with: queueing the paper
        # again would show the student "Needs Review" again.
        reply = dict(
            CLEAN, answers=[answer(1, html="4"), QUESTION_KIND_REPLIES[OFF_TOPIC]]
        )
        gone = self.paper(reply=reply, needs_review=False, review_reasons=None)
        waiting = self.paper(reply=reply)
        plain_paper = self.paper()
        before = [self.student_pages(p) for p in (gone, waiting, plain_paper)]
        migrate()
        after = [self.student_pages(p) for p in (gone, waiting, plain_paper)]
        self.assertEqual(after, before)
        self.assertEqual(
            [pages[0]["flagged_for_review"] for pages in after], [False, True, False]
        )
        self.assertIs(self.state(gone)["needs_review"], False)
        self.assertIn(self.ENTRY, self.state(waiting)["review_reasons"])
        # The teacher still sees why.
        self.assertIsNotNone(self.flag(self.detail(self.teacher, gone)))
