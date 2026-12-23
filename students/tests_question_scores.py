"""A teacher changes individual question scores (owner, 2026-12-02;
SPECIFICATION_V2.md section 1, where the owner's decisions win).

PATCH submissions/{id}/update-grade takes `score`, `question_scores`
({"3": 8}) or both. Any score from 0 to the question's maximum (no snapping
to rubric levels). The total and percentage are recomputed from ALL the
questions in the same save. All or nothing: any refusal changes nothing.
The total-only edit stays, marked `reconciled: false`.

Each test class below names the rule it pins.
"""

import copy
import json
import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from django.db import connection
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase

from billing.models import CreditBucket, CreditBucketType, CreditWallet
from dashboard.question_difficulty import _evaluations, _marks_match_score
from students.feedback_projection import grading_result_for_formatter
from students.models import StudentSubmission
from students.services import HELD_RESULT_FIELDS
from students.tests_student_feedback_routes import StudentFeedbackRoutesBase, as_plain

FEEDBACK: dict[str, Any] = {
    "grading_summary": {
        "total_score": 13,
        "max_total_points": 25,
        "percentage": 52.0,
    },
    "question_evaluations": [
        {
            "question_number": 1,
            "question_text": "Q1?",
            "question_type": "ESSAY",
            "max_points": 10,
            "student_answer": "One.",
            "evidence_quotes": ["One."],
            "evaluation_rationale": "RATIONALE ONE",
            "level_achieved": "fair",
            "score_awarded": 6,
            "points_awarded": 6,
        },
        {
            "question_number": "2",  # a string, as extraction sometimes has it
            "question_text": "Q2?",
            "question_type": "ESSAY",
            "max_points": 10,
            "student_answer": "Two.",
            "evidence_quotes": ["Two."],
            "evaluation_rationale": "RATIONALE TWO",
            "level_achieved": "fair",
            "score_awarded": 4,
        },
        {
            "question_number": 3,
            "question_text": "Q3?",
            "question_type": "SHORT-ANSWER",
            "max_points": 5,
            "student_answer": "Three.",
            "evidence_quotes": ["Three."],
            "evaluation_rationale": "RATIONALE THREE",
            "level_achieved": "good",
            "score_awarded": 3,
        },
    ],
    "score_calculation_verification": {
        "individual_scores": [6, 4, 3],
        "manual_sum": 13,
        "verification_status": "PASS",
        "calculation_notes": (
            "Score arithmetic calculated by the system from the clamped "
            "per-question scores: 6 + 4 + 3 = 13. Model-reported totals are "
            "not used."
        ),
        "snapped_to_rubric_level_count": 1,
    },
    "grading_confidence": 90,
}

#: What a student must never receive (rule 6).
NEVER_FOR_A_STUDENT = (
    "ai_score_awarded",
    "overridden_by_teacher",
    "overridden_by",
    "overridden_at",
    "manual_override",
    "feedback_out_of_date",
    "formatted_at",
)


def give_credits(teacher):
    """The route needs a teacher with credits (HasCreditBalance)."""
    wallet, _ = CreditWallet.objects.get_or_create(user=teacher)
    CreditBucket.objects.create(
        wallet=wallet,
        bucket_type=CreditBucketType.MONTHLY,
        total_credits=100_000,
        used_credits=0,
        expires_at=timezone.now() + timedelta(days=30),
    )


class ScoresBase(StudentFeedbackRoutesBase):
    feedback = FEEDBACK
    #: On a published paper a hand edit waits for Publish (owner,
    #: 2026-12-23). These tests are about the edit as the paper's grade: an
    #: accepted edit is published, and Publish's answer is the reply.
    #: students/tests_held_hand_edits.py turns this off.
    publish_edits = True

    def setUp(self):
        super().setUp()
        give_credits(self.teacher)
        self.set_grade(
            feedback=copy.deepcopy(self.feedback),
            score=13,
            max_points=25,
            score_percentage=52.0,
            is_published=True,
            needs_review=True,
            review_reasons=[
                {
                    "type": "ai_reply_corrected",
                    "repeated_questions": [2],
                    "repeated_dropped": 1,
                    "unmatched_dropped": 0,
                }
            ],
            formatted_grade="OLD FORMATTED GRADE",
        )
        self.client.force_authenticate(self.teacher)

    def url(self):
        return reverse(
            "student-submission-update-grade", kwargs={"pk": self.submission.pk}
        )

    def row(self):
        return StudentSubmission.objects.get(pk=self.submission.pk)

    def patch_grade(self, body, *, raw=None):
        """The PATCH, with what runs after it replaced and counted."""
        with (
            patch("students.views.formatted_grade_async") as task,
            patch("students.services.student_summary_async") as summary,
            patch("students.views.notify_student_of_graded_submission") as notice,
            patch(
                "students.services.notify_student_of_graded_submission"
            ) as notice_at_publish,
            self.captureOnCommitCallbacks(execute=True),
        ):
            task.delay.return_value.id = f"fake-{uuid.uuid4()}"
            if raw is not None:
                response = self.client.patch(
                    self.url(), raw, content_type="application/json"
                )
            else:
                response = self.client.patch(self.url(), body, format="json")
            if (
                self.publish_edits
                and response.status_code == 200
                and self.row().pending_result is not None
            ):
                # The student is told at Publish, from the release.
                notice = notice_at_publish
                response = self.client.post(
                    reverse(
                        "student-submission-publish-grade",
                        kwargs={"pk": self.submission.pk},
                    )
                )
        self.task, self.summary, self.notice = task, summary, notice
        return response

    def ev(self, number, row=None):
        for evaluation in (row or self.row()).feedback["question_evaluations"]:
            if str(evaluation["question_number"]) == str(number):
                return evaluation
        raise AssertionError(f"no question {number}")

    def assert_refused_and_nothing_changed(
        self, response, body=None, raw=None, error_key=True
    ):
        before = self.row()
        response = self.patch_grade(body, raw=raw)
        self.assertEqual(response.status_code, 400, response.content[:300])
        if error_key:
            self.assertIn("error", response.data)
        after = self.row()
        self.assertEqual(after.feedback, before.feedback)
        self.assertEqual(
            (after.score, after.score_percentage, after.needs_review),
            (before.score, before.score_percentage, before.needs_review),
        )
        self.assertEqual(after.formatted_grade, before.formatted_grade)
        self.task.delay.assert_not_called()
        self.summary.delay.assert_not_called()
        self.notice.assert_not_called()
        return response


class TheSavedChange(ScoresBase):
    """Rules 1, 3, 4, 5: what a question edit writes."""

    def test_one_question_changes_and_the_total_follows_from_all_of_them(self):
        response = self.patch_grade({"question_scores": {"3": 5}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = self.row()
        self.assertEqual(self.ev(3)["score_awarded"], 5)
        self.assertEqual(self.ev(1)["score_awarded"], 6)  # untouched
        self.assertEqual(self.ev(2)["score_awarded"], 4)
        self.assertEqual(row.score, Decimal("15.00"))
        self.assertEqual(row.score_percentage, Decimal("60.00"))
        summary = row.feedback["grading_summary"]
        self.assertEqual((summary["total_score"], summary["percentage"]), (15, 60.0))
        self.assertEqual(summary["max_total_points"], 25)
        self.assertEqual(row.max_points, 25)

    def test_any_value_up_to_the_maximum_is_kept_as_sent(self):
        # Not snapped to a rubric level: 7.25 stays 7.25.
        self.patch_grade({"question_scores": {"1": 7.25, "2": 0, "3": 5}})
        row = self.row()
        self.assertEqual(self.ev(1, row)["score_awarded"], 7.25)
        self.assertEqual(self.ev(2, row)["score_awarded"], 0)
        self.assertEqual(row.score, Decimal("12.25"))
        self.assertNotIn("snapped_from", self.ev(1, row))

    def test_a_string_key_and_an_int_key_find_the_same_question(self):
        # Question "2" is stored as a string, 3 as an int; the key "3" and a
        # key written "02" both resolve through the pipeline's helper.
        self.patch_grade({"question_scores": {"02": 9, "3": 1}})
        self.assertEqual(self.ev(2)["score_awarded"], 9)
        self.assertEqual(self.ev(3)["score_awarded"], 1)

    def test_the_questions_scores_come_with_the_override_record(self):
        response = self.patch_grade({"question_scores": {"1": 9}})
        self.assertEqual(response.status_code, 200)
        first = self.ev(1)
        self.assertEqual(first["score_awarded"], 9)
        self.assertEqual(first["points_awarded"], 9)  # where present
        self.assertEqual(first["ai_score_awarded"], 6)
        self.assertIs(first["overridden_by_teacher"], True)
        self.assertEqual(first["overridden_by"], str(self.teacher.id))
        self.assertTrue(first["overridden_at"])
        # Rationale and evidence are the AI's and stay.
        self.assertEqual(first["evaluation_rationale"], "RATIONALE ONE")
        self.assertEqual(first["evidence_quotes"], ["One."])
        self.assertEqual(first["level_achieved"], "fair")
        # A question not named carries no override fields at all.
        untouched = self.ev(3)
        for name in NEVER_FOR_A_STUDENT:
            self.assertNotIn(name, untouched)
        self.assertNotIn("points_awarded", self.ev(2))

    def test_the_ai_score_is_kept_from_the_first_change_only(self):
        self.patch_grade({"question_scores": {"1": 9}})
        self.patch_grade({"question_scores": {"1": 2}})
        first = self.ev(1)
        self.assertEqual((first["score_awarded"], first["ai_score_awarded"]), (2, 6))

    def test_manual_override_says_who_when_and_that_it_is_reconciled(self):
        self.patch_grade({"question_scores": {"1": 9}})
        marker = self.row().feedback["manual_override"]
        self.assertEqual(set(marker), {"total_score", "by", "at", "reconciled"})
        self.assertEqual(marker["total_score"], 16)
        self.assertEqual(marker["by"], str(self.teacher.id))
        self.assertIs(marker["reconciled"], True)
        self.assertTrue(marker["at"])

    def test_a_total_only_edit_stays_and_is_marked_unreconciled(self):
        response = self.patch_grade({"score": 20})
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = self.row()
        self.assertEqual(row.score, Decimal("20.00"))
        self.assertEqual(row.feedback["grading_summary"]["total_score"], 20)
        self.assertEqual(self.ev(1)["score_awarded"], 6)  # not touched
        marker = row.feedback["manual_override"]
        self.assertEqual(set(marker), {"total_score", "by", "at", "reconciled"})
        self.assertEqual(marker["total_score"], 20)
        self.assertIs(marker["reconciled"], False)

    def test_a_question_edit_after_a_total_only_edit_reconciles_again(self):
        self.patch_grade({"score": 20})
        self.patch_grade({"question_scores": {"3": 4}})
        row = self.row()
        self.assertEqual(row.score, Decimal("14.00"))  # 6 + 4 + 4
        self.assertIs(row.feedback["manual_override"]["reconciled"], True)

    def test_score_with_question_scores_must_agree_within_a_hundredth(self):
        ok = self.patch_grade({"score": 15.01, "question_scores": {"3": 5}})
        self.assertEqual(ok.status_code, 200, ok.content[:300])
        self.assertEqual(self.row().score, Decimal("15.00"))
        response = self.assert_refused_and_nothing_changed(
            None, {"score": 15.5, "question_scores": {"1": 6}}
        )
        self.assertIn("score", response.data["error"].lower())


class AllOrNothing(ScoresBase):
    """Rule 2: a refusal changes nothing and queues nothing."""

    def test_each_bad_body_is_a_400_and_changes_nothing(self):
        bodies = {
            "unknown question": {"question_scores": {"9": 1}},
            "one good, one unknown": {"question_scores": {"1": 7, "9": 1}},
            "below zero": {"question_scores": {"1": -1}},
            "above the maximum": {"question_scores": {"3": 5.01}},
            "one good, one above": {"question_scores": {"1": 7, "3": 6}},
            "a boolean": {"question_scores": {"1": True}},
            "a string": {"question_scores": {"1": "8"}},
            "null": {"question_scores": {"1": None}},
            "three decimals": {"question_scores": {"1": 7.125}},
            "empty": {"question_scores": {}},
            "not an object": {"question_scores": [1, 2]},
            "the same question twice": {"question_scores": {"1": 7, "01": 8}},
            "nothing at all": {},
            "score only, out of range": {"score": 26},
        }
        for label, body in bodies.items():
            with self.subTest(label):
                self.assert_refused_and_nothing_changed(None, body)

    def test_not_a_number_and_infinity_are_refused(self):
        for text in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(text):
                # The JSON parser refuses these before the route sees them.
                self.assert_refused_and_nothing_changed(
                    None, raw=f'{{"question_scores": {{"1": {text}}}}}', error_key=False
                )

    def test_the_total_never_exceeds_the_assignments_maximum(self):
        feedback = copy.deepcopy(FEEDBACK)
        feedback["grading_summary"]["max_total_points"] = 20  # the parts sum to 25
        self.set_grade(feedback=feedback, max_points=20)
        self.assert_refused_and_nothing_changed(
            None, {"question_scores": {"1": 10, "2": 10, "3": 5}}
        )


class TheTotalRounding(ScoresBase):
    """The score columns hold 2 decimals: the total is rounded once, half
    up, and that one number is written everywhere. An untouched question's
    stored score is never refused for its decimals."""

    def stored_with(self, third):
        feedback = copy.deepcopy(FEEDBACK)
        feedback["question_evaluations"][2]["score_awarded"] = third
        self.set_grade(feedback=feedback)

    def test_an_untouched_stored_3_333_is_left_alone_and_the_total_rounds(self):
        self.stored_with(3.333)
        response = self.patch_grade({"question_scores": {"1": 2}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = self.row()
        self.assertEqual(self.ev(3, row)["score_awarded"], 3.333)  # as stored
        self.assertEqual(row.score, Decimal("9.33"))  # 2 + 4 + 3.333
        self.assertEqual(row.feedback["grading_summary"]["total_score"], 9.33)
        verification = row.feedback["score_calculation_verification"]
        self.assertEqual(verification["manual_sum"], 9.33)
        self.assertEqual(row.feedback["manual_override"]["total_score"], 9.33)

    def test_half_up_not_half_even_and_not_float_error(self):
        self.stored_with(3.335)  # 2 + 4 + 3.335 = 9.335 -> 9.34
        self.patch_grade({"question_scores": {"1": 2}})
        self.assertEqual(self.row().score, Decimal("9.34"))
        self.assertEqual(self.row().feedback["grading_summary"]["total_score"], 9.34)

    def test_the_percentage_is_from_the_rounded_total(self):
        self.stored_with(3.333)
        self.patch_grade({"question_scores": {"1": 2}})
        self.assertEqual(self.row().score_percentage, Decimal("37.32"))  # 9.33 / 25


class TheVerificationNote(ScoresBase):
    """Rule 5: students read it, so it matches the new scores."""

    def test_the_note_is_refreshed_in_its_existing_form(self):
        self.patch_grade({"question_scores": {"1": 9, "3": 1}})
        note = self.row().feedback["score_calculation_verification"]
        self.assertEqual(note["individual_scores"], [9, 4, 1])
        self.assertEqual(note["manual_sum"], 14)
        self.assertEqual(note["verification_status"], "PASS")
        self.assertEqual(
            note["calculation_notes"],
            "Score arithmetic calculated by the system from the clamped "
            "per-question scores: 9 + 4 + 1 = 14. Model-reported totals are "
            "not used.",
        )
        # What the grader added besides is kept.
        self.assertEqual(note["snapped_to_rubric_level_count"], 1)

    def test_a_row_with_no_note_gets_one(self):
        feedback = copy.deepcopy(FEEDBACK)
        del feedback["score_calculation_verification"]
        self.set_grade(feedback=feedback)
        self.patch_grade({"question_scores": {"2": 5}})
        note = self.row().feedback["score_calculation_verification"]
        self.assertEqual(
            (note["individual_scores"], note["manual_sum"]), ([6, 5, 3], 14)
        )
        self.assertEqual(note["verification_status"], "PASS")

    def test_a_total_only_edit_leaves_the_note_alone(self):
        self.patch_grade({"score": 20})
        self.assertEqual(
            self.row().feedback["score_calculation_verification"],
            FEEDBACK["score_calculation_verification"],
        )


class OldRows(ScoresBase):
    """Rule 10: a clean 400, never a 500 or a wrong total."""

    def refused_with(self, feedback, body=None):
        self.set_grade(feedback=feedback)
        self.assert_refused_and_nothing_changed(
            None, body or {"question_scores": {"1": 1}}
        )

    def test_no_question_evaluations(self):
        feedback = copy.deepcopy(FEEDBACK)
        del feedback["question_evaluations"]
        self.refused_with(feedback)

    def test_question_evaluations_that_are_not_a_list_of_objects(self):
        for bad in ({"1": 1}, [], [5, "x"], None):
            with self.subTest(bad=bad):
                feedback = copy.deepcopy(FEEDBACK)
                feedback["question_evaluations"] = bad
                self.refused_with(feedback)

    def test_a_missing_or_bad_max_points_on_the_touched_question(self):
        for bad in ("missing", None, "ten", True, -1):
            with self.subTest(bad=bad):
                feedback = copy.deepcopy(FEEDBACK)
                if bad == "missing":
                    del feedback["question_evaluations"][0]["max_points"]
                else:
                    feedback["question_evaluations"][0]["max_points"] = bad
                self.refused_with(feedback)

    def test_a_missing_max_points_on_an_untouched_question_does_not_matter(self):
        feedback = copy.deepcopy(FEEDBACK)
        del feedback["question_evaluations"][1]["max_points"]
        self.set_grade(feedback=feedback)
        response = self.patch_grade({"question_scores": {"1": 7}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(self.row().score, Decimal("14.00"))

    def test_repeated_question_numbers(self):
        feedback = copy.deepcopy(FEEDBACK)
        feedback["question_evaluations"].append(
            dict(feedback["question_evaluations"][0], question_number="1")
        )
        self.refused_with(feedback, {"question_scores": {"3": 1}})

    def test_a_question_with_no_score_or_a_bad_one_makes_the_total_unknowable(self):
        for bad in ("missing", None, "x"):
            with self.subTest(bad=bad):
                feedback = copy.deepcopy(FEEDBACK)
                if bad == "missing":
                    del feedback["question_evaluations"][2]["score_awarded"]
                else:
                    feedback["question_evaluations"][2]["score_awarded"] = bad
                self.refused_with(feedback, {"question_scores": {"1": 1}})

    def test_the_total_only_edit_still_works_on_such_a_row(self):
        feedback = copy.deepcopy(FEEDBACK)
        del feedback["question_evaluations"]
        self.set_grade(feedback=feedback)
        response = self.patch_grade({"score": 20})
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIs(self.row().feedback["manual_override"]["reconciled"], False)

    def test_an_ungraded_row_keeps_its_existing_refusal(self):
        self.set_grade(feedback=None)
        response = self.patch_grade({"question_scores": {"1": 1}})
        self.assertEqual(response.status_code, 400)


class WhatUpdateGradeAlreadyDoes(ScoresBase):
    """Rule 7: everything the route does now, for a question edit too."""

    def test_the_review_flag_clears_with_its_resolution(self):
        self.patch_grade({"question_scores": {"2": 9}})
        row = self.row()
        self.assertIs(row.needs_review, False)
        self.assertEqual(row.review_reasons[-1]["resolved"], "overridden")
        self.assertEqual(row.review_reasons[-1]["by"], str(self.teacher.id))
        self.assertIs(row.was_regraded, True)
        # Owner 2026-12-02: kept, not cleared (tests_hand_edit_no_ai_rerun).
        self.assertEqual(row.formatted_grade, "OLD FORMATTED GRADE")

    def test_one_notice_and_no_ai_per_save(self):
        # Owner 2026-12-02: no formatting task and no summary refresh.
        self.patch_grade({"question_scores": {"1": 7, "2": 5}})
        self.task.delay.assert_not_called()
        self.summary.delay.assert_not_called()
        self.notice.assert_called_once()
        self.assertIs(self.notice.call_args.kwargs["is_update"], True)

    def test_no_notice_while_unpublished(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            is_published=False
        )
        self.patch_grade({"question_scores": {"1": 7}})
        self.notice.assert_not_called()
        self.task.delay.assert_not_called()

    def test_the_answer_document_is_rebuilt(self):
        with patch(
            "students.views.student_submission_to_html", return_value="<p>REBUILT</p>"
        ) as build:
            self.patch_grade({"question_scores": {"1": 7}})
        build.assert_called_once()
        self.assertIn("REBUILT", self.row().raw_input)

    def test_a_held_regrade_is_released_and_the_edit_goes_on_top_of_it(self):
        held = copy.deepcopy(FEEDBACK)
        held["question_evaluations"][0]["score_awarded"] = 2  # the re-grade's mark
        held["question_evaluations"][0]["points_awarded"] = 2
        held["grading_summary"]["total_score"] = 9
        # The held result: the row's own released columns (the grade's
        # label columns are not null), with the re-grade's feedback and score.
        row = self.row()
        pending = {
            name: json.loads(json.dumps(getattr(row, name), default=str))
            for name in HELD_RESULT_FIELDS
        }
        pending.update(
            feedback=held,
            score="9.00",
            score_percentage="36.00",
            ai_score="9.00",
            needs_review=False,
            review_reasons=[],
        )
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            pending_result=pending, pending_graded_at=row.graded_at
        )
        response = self.patch_grade({"question_scores": {"3": 5}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = self.row()
        self.assertIsNone(row.pending_result)
        self.assertEqual(self.ev(1, row)["score_awarded"], 2)  # the released re-grade
        self.assertEqual(self.ev(3, row)["score_awarded"], 5)
        self.assertEqual(row.score, Decimal("11.00"))  # 2 + 4 + 5

    def test_two_saves_of_different_questions_both_survive(self):
        self.patch_grade({"question_scores": {"1": 9}})
        self.patch_grade({"question_scores": {"3": 4}})
        row = self.row()
        self.assertEqual(
            [e["score_awarded"] for e in row.feedback["question_evaluations"]],
            [9, 4, 4],
        )
        self.assertEqual(row.score, Decimal("17.00"))
        self.assertEqual(self.ev(1, row)["ai_score_awarded"], 6)


class TwoTeachersAtOnce(APITransactionTestCase):
    """Rule 7: the row lock. Two requests each change a different question;
    neither loses its change."""

    # The fixture and helpers of the other classes, borrowed (this class is
    # a TransactionTestCase, so its threads see committed rows).
    set_grade: Any = StudentFeedbackRoutesBase.set_grade
    url: Any = ScoresBase.url
    row: Any = ScoresBase.row
    teacher: Any

    def setUp(self):
        routes_setup: Any = StudentFeedbackRoutesBase.setUp
        routes_setup(self)
        give_credits(self.teacher)
        self.set_grade(
            feedback=copy.deepcopy(FEEDBACK),
            score=13,
            max_points=25,
            score_percentage=52.0,
        )

    def test_both_saves_survive(self):
        results = []
        barrier = threading.Barrier(2)

        def save(body):
            try:
                client = APIClient()
                client.force_authenticate(self.teacher)
                barrier.wait(timeout=10)
                with (
                    patch("students.views.formatted_grade_async") as task,
                    patch("students.services.student_summary_async"),
                    patch("students.views.notify_student_of_graded_submission"),
                ):
                    task.delay.return_value.id = f"t-{uuid.uuid4()}"
                    results.append(
                        client.patch(self.url(), body, format="json").status_code
                    )
            finally:
                connection.close()

        threads = [
            threading.Thread(target=save, args=({"question_scores": {"1": 9}},)),
            threading.Thread(target=save, args=({"question_scores": {"3": 4}},)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(sorted(results), [200, 200])
        # The paper is published, so both edits went into the one held
        # result, each under the row lock (owner, 2026-12-23).
        held = self.row().pending_result
        scores = [e["score_awarded"] for e in held["feedback"]["question_evaluations"]]
        self.assertEqual(scores, [9, 4, 4])
        self.assertEqual(Decimal(str(held["score"])), Decimal("17.00"))


class WhatTheTeacherIsSent(ScoresBase):
    """The detail serializer (the route's own reply and the detail page)."""

    def detail(self):
        return self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )

    def test_manual_override_is_null_before_any_manual_change(self):
        self.assertIsNone(self.detail().data["manual_override"])

    def test_the_reply_and_the_detail_carry_manual_override(self):
        response = self.patch_grade({"question_scores": {"1": 9}})
        expected = self.row().feedback["manual_override"]
        for label, body in (("reply", response.data), ("detail", self.detail().data)):
            with self.subTest(label):
                self.assertEqual(as_plain(body["manual_override"]), as_plain(expected))
                self.assertEqual(set(body["manual_override"]), set(expected))

    def test_the_total_only_marker_reaches_the_teacher(self):
        self.patch_grade({"score": 20})
        self.assertIs(self.detail().data["manual_override"]["reconciled"], False)

    def test_the_breakdown_carries_the_override_fields(self):
        self.patch_grade({"question_scores": {"1": 9}})
        first = self.detail().data["question_breakdown"][0]
        self.assertEqual(first["ai_score_awarded"], 6)
        self.assertIs(first["overridden_by_teacher"], True)
        self.assertEqual(first["overridden_by"], str(self.teacher.id))
        self.assertTrue(first["overridden_at"])

    def test_the_schema_documents_the_body_and_the_new_fields(self):
        from students.second_opinion_serializers import QuestionEvaluationSerializer
        from students.serializers import StudentSubmissionGradeUpdateSerializer

        fields = StudentSubmissionGradeUpdateSerializer().fields
        self.assertIn("question_scores", fields)
        self.assertFalse(fields["question_scores"].required)
        self.assertFalse(fields["score"].required)
        self.assertTrue(fields["question_scores"].help_text)
        for name in NEVER_FOR_A_STUDENT[:4]:
            self.assertIn(name, QuestionEvaluationSerializer().fields)


class NeverForAStudent(ScoresBase):
    """Rule 6: on every student route, and in what the formatter is sent."""

    def edit(self):
        response = self.patch_grade({"question_scores": {"1": 9}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.client.force_authenticate(self.student)

    def assert_clean(self, response):
        self.assertEqual(response.status_code, 200, response.content[:300])
        text = json.dumps(as_plain(response.data))
        for name in NEVER_FOR_A_STUDENT:
            self.assertNotIn(name, text)

    def test_every_student_route(self):
        self.edit()
        routes = (
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk}),
            reverse("student-submission-list"),
            reverse("assignment-detail", kwargs={"pk": self.assignment.pk}),
            reverse("student-assignments"),
        )
        for url in routes:
            with self.subTest(url=url):
                self.assert_clean(self.client.get(url))

    def test_the_student_still_sees_the_new_scores(self):
        self.edit()
        body = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        ).data
        self.assertEqual(
            body["feedback"]["question_evaluations"][0]["score_awarded"], 9
        )
        note = body["feedback"]["score_calculation_verification"]
        self.assertEqual(
            (note["individual_scores"], note["manual_sum"]), ([9, 4, 3], 16)
        )

    def test_the_formatter_is_not_sent_them_either(self):
        self.patch_grade({"question_scores": {"1": 9}})
        # What refresh-feedback sends (tests_hand_edit_no_ai_rerun.py posts it).
        edited = self.row().feedback
        projected = grading_result_for_formatter(edited)
        for name in NEVER_FOR_A_STUDENT:
            self.assertNotIn(name, json.dumps(projected))
        self.assertIn("manual_override", edited)  # the stored result is unchanged
        self.assertEqual(projected["question_evaluations"][0]["score_awarded"], 9)


class OtherReadersOfTheEvaluations(ScoresBase):
    """Rule 9: a teacher's change feeds no AI grading of other students."""

    def test_nothing_is_written_to_the_saved_answer_store(self):
        with patch("ai_processor.grading_cache.store_evaluation") as store:
            self.patch_grade({"question_scores": {"1": 9}})
        store.assert_not_called()

    def test_no_second_opinion_or_grading_is_started(self):
        with (
            patch("ai_processor.second_opinion.select_second_opinion_targets") as pick,
            patch("students.services.grade_engine") as engine,
        ):
            self.patch_grade({"question_scores": {"1": 9}})
        pick.assert_not_called()
        engine.assert_not_called()

    def test_the_difficulty_report_counts_a_reconciled_paper_not_a_total_only_one(self):
        def counted():
            row = self.row()
            return _marks_match_score(row, _evaluations(row))

        self.assertTrue(counted())
        self.patch_grade({"question_scores": {"1": 9}})
        self.assertTrue(counted())  # the marks are the grade the student holds
        self.patch_grade({"score": 20})
        self.assertFalse(counted())  # as before: marks no longer add up

    def test_the_formatted_grade_task_takes_the_teachers_marks(self):
        from assignments.tasks import _reconcile_formatted_grade_numbers

        self.patch_grade({"question_scores": {"1": 9}})
        formatted = {
            "question_by_question_breakdown": [
                {"question_number": 1, "score_awarded": 6, "max_score": 10}
            ]
        }
        fixed = _reconcile_formatted_grade_numbers(formatted, self.row())
        self.assertEqual(fixed["question_by_question_breakdown"][0]["score_awarded"], 9)


class AuditOfAMove(ScoresBase):
    """Rule 8 (owner 2026-12-02, Q4 = B): a save that changes a question
    score writes exactly ONE GRADE_CHANGE, whether or not the total moved.
    Its before/after carry the changed questions only, keyed by question
    number, numbers only; never feedback text."""

    def setUp(self):
        super().setUp()
        # No review flag to clear, so no other tracked column moves on its own.
        self.set_grade(
            feedback=copy.deepcopy(FEEDBACK),
            score=13,
            max_points=25,
            score_percentage=52.0,
            needs_review=False,
            review_reasons=None,
        )
        self.seen = set(self.grade_changes().values_list("pk", flat=True))

    def grade_changes(self):
        from audit.enums import AuditAction
        from audit.models import AuditEvent

        return AuditEvent.objects.filter(
            action=AuditAction.GRADE_CHANGE, target_id=self.submission.pk
        )

    def new_events(self):
        """The grade's own change. On a published paper (owner, 2026-12-23)
        the edit first waits (an ids-only event, left out here); its Publish
        writes the change, with the questions, as the edit's save did."""
        return [
            event
            for event in self.grade_changes().exclude(pk__in=self.seen)
            if (event.metadata or {}).get("source") != "held_grade_edited"
        ]

    def test_a_move_that_leaves_the_total_the_same_is_one_event(self):
        response = self.patch_grade({"question_scores": {"1": 7, "2": 3}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(self.row().score, Decimal("13.00"))
        [event] = self.new_events()
        self.assertEqual(event.before, {"question_scores": {"1": 6, "2": 4}})
        self.assertEqual(event.after, {"question_scores": {"1": 7, "2": 3}})
        self.assertEqual(event.metadata["changed_fields"], ["question_scores"])
        self.assertEqual(event.actor_id, self.teacher.id)

    def test_a_total_and_question_change_is_one_event_not_two(self):
        self.patch_grade({"question_scores": {"1": 9}})
        [event] = self.new_events()
        self.assertEqual(event.before["question_scores"], {"1": 6})
        self.assertEqual(event.after["question_scores"], {"1": 9})
        self.assertEqual(event.after["score"], "16.00")
        self.assertIn("score", event.metadata["changed_fields"])
        self.assertIn("question_scores", event.metadata["changed_fields"])

    def test_only_the_questions_that_changed_are_recorded(self):
        # Question 2 sent at its stored value, question 3 not sent.
        self.patch_grade({"question_scores": {"1": 9, "2": 4}})
        [event] = self.new_events()
        self.assertEqual(event.after["question_scores"], {"1": 9})

    def test_a_total_only_edit_is_as_before(self):
        self.patch_grade({"score": 20})
        [event] = self.new_events()
        self.assertNotIn("question_scores", event.before)
        self.assertNotIn("question_scores", event.after)
        self.assertEqual(event.after["score"], "20.00")

    def test_a_save_that_changes_nothing_sends_no_event(self):
        response = self.patch_grade({"question_scores": {"1": 6, "2": 4}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(self.new_events(), [])

    def test_a_refused_save_sends_no_event(self):
        response = self.patch_grade({"question_scores": {"1": 99}})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.new_events(), [])

    def test_no_text_rides_on_the_event(self):
        self.patch_grade({"question_scores": {"1": 7, "2": 3}})
        [event] = self.new_events()
        recorded = json.dumps([event.before, event.after, event.metadata])
        for text in ("RATIONALE", "Q1?", "One.", "fair", "ESSAY"):
            self.assertNotIn(text, recorded)

    def test_a_string_question_number_is_keyed_as_the_pipeline_keys_it(self):
        self.patch_grade({"question_scores": {" 2 ": 5, "3": 2}})
        [event] = self.new_events()
        self.assertEqual(event.after["question_scores"], {"2": 5, "3": 2})

    def test_the_grade_is_saved_when_the_audit_store_is_down(self):
        from audit.models import AuditEvent

        with patch.object(
            AuditEvent.objects, "create", side_effect=RuntimeError("down")
        ):
            response = self.patch_grade({"question_scores": {"1": 7, "2": 3}})
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(self.ev(1)["score_awarded"], 7)

    def test_a_student_sees_none_of_it(self):
        self.patch_grade({"question_scores": {"1": 7, "2": 3}})
        self.client.force_authenticate(self.student)
        for name in ("school-admin-audit-events", "super-admin-audit-events"):
            with self.subTest(route=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
        body = json.dumps(
            as_plain(
                self.client.get(
                    reverse(
                        "student-submission-detail", kwargs={"pk": self.submission.pk}
                    )
                ).data
            )
        )
        for name in ("GRADE_CHANGE", "changed_fields", "question_scores"):
            self.assertNotIn(name, body)


class TheNotGradedYetText(ScoresBase):
    """The owner fixed the typo "has not be graded" (2026-12-02); both routes
    that say it give the corrected text."""

    TEXT = "Submission has not been graded yet."

    def setUp(self):
        super().setUp()
        self.set_grade(feedback=None, score=None, formatted_grade=None)

    def test_update_grade(self):
        response = self.patch_grade({"score": 20})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["message"], self.TEXT)

    def test_teacher_feedback(self):
        url = reverse(
            "student-submission-teacher-feedback", kwargs={"pk": self.submission.pk}
        )
        response = self.client.get(url)
        self.assertEqual(response.json()["data"], self.TEXT)
