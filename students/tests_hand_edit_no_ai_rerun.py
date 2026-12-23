"""A teacher's hand edit runs no AI (owner, 2026-12-02).

PATCH submissions/{id}/update-grade, with `score` or with
`question_scores`, saves the teacher's grade and nothing more:

1. The formatted grade (the AI's worded feedback a student reads) is kept.
   It is not cleared and the formatter is not queued again. Its numbers -
   the score sentence and each question's score and maximum - are brought
   up to date from the saved grade in the same save, without AI. A row with
   no formatted grade, or one whose text cannot be read, is left as it is.
2. The teacher's AI student summary is not refreshed. (AI grading and the
   approval of a held re-grade still refresh it: their own tests.)

POST submissions/{id}/refresh-feedback/ is how a teacher asks for the
feedback to be worded again: the formatter, queued as a tracked task and
charged as before, for the course's teacher only, never while a re-grade
waits for approval. The current feedback stays until the new one lands.

Reverses the owner's ruling of 2026-11-03 (H-279: a hand edit refreshes
the summary) and the SM's of 2026-10-06 (H-144: a hand edit clears the
formatted grade until the formatter has worded the new result).
"""

import ast
import copy
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db.models import F
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from billing.models import CreditWallet
from students import question_scores_docs as docs
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskType,
    StudentSubmission,
)
from students.tests_question_scores import FEEDBACK, ScoresBase, give_credits
from users.models import CustomUser, UserTypes

FORMATTED: dict = {
    "overall_performance_summary": {
        "score_statement": (
            "You scored 13 out of 25 points, giving you a final grade of 52.00%."
        ),
        "performance_narrative": "AI WORDS: HOW IT WENT",
        "grade_tier_context": "AI WORDS: WHAT THE TIER MEANS",
    },
    "strengths": ["AI WORDS: A STRENGTH"],
    "areas_for_improvement": ["AI WORDS: A GAP"],
    "question_by_question_breakdown": [
        {
            "question_number": 1,
            "question_text": "Q1?",
            "max_score": 10,
            "score_awarded": 6,
            "narrative": "AI WORDS: ONE",
            "feedback_for_student": "AI WORDS: TO YOU ON ONE",
        },
        {
            "question_number": 2,
            "question_text": "Q2?",
            "max_score": 10,
            "score_awarded": 4,
            "narrative": "AI WORDS: TWO",
            "feedback_for_student": "AI WORDS: TO YOU ON TWO",
        },
        {
            "question_number": 3,
            "question_text": "Q3?",
            "max_score": 5,
            "score_awarded": 3,
            "narrative": "AI WORDS: THREE",
            "feedback_for_student": "AI WORDS: TO YOU ON THREE",
        },
    ],
    "final_recommendations": {
        "for_student": ["AI WORDS: DO THIS NEXT"],
        "for_teacher": ["AI WORDS: FOR THE TEACHER"],
        "follow_up_actions": ["AI WORDS: FOLLOW UP"],
    },
}


def words_of(formatted):
    """Every piece of text the AI wrote, by where it is."""
    summary = formatted["overall_performance_summary"]
    return {
        "narrative": summary["performance_narrative"],
        "tier": summary["grade_tier_context"],
        "strengths": formatted["strengths"],
        "gaps": formatted["areas_for_improvement"],
        "questions": [
            (item["narrative"], item["feedback_for_student"])
            for item in formatted["question_by_question_breakdown"]
        ],
        "for_student": formatted["final_recommendations"]["for_student"],
    }


def numbers_of(formatted):
    return {
        str(item["question_number"]): (item["score_awarded"], item["max_score"])
        for item in formatted["question_by_question_breakdown"]
    }


class HandEditBase(ScoresBase):
    def setUp(self):
        super().setUp()
        self.set_grade(
            feedback=copy.deepcopy(FEEDBACK),
            score=13,
            max_points=25,
            score_percentage=52.0,
            is_published=True,
            formatted_grade=str(FORMATTED),
        )

    def hand_edit(self, body):
        """The PATCH with its after-commit work run, every task dispatch
        replaced and counted."""
        with (
            patch("students.views.launch_processing_task") as launch,
            patch("students.services.student_summary_async") as summary,
            patch("students.views.notify_student_of_graded_submission"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            launch.return_value.id = "fake-task-id"
            response = self.client.patch(self.url(), body, format="json")
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            # On a published paper the edit waits for Publish (owner,
            # 2026-12-23; students/tests_held_hand_edits.py): published here,
            # and Publish's answer read, as the paper with the edit.
            response = self.client.post(
                reverse(
                    "student-submission-publish-grade",
                    kwargs={"pk": self.submission.pk},
                )
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.launch, self.summary = launch, summary
        return response

    def stored(self):
        return ast.literal_eval(self.row().formatted_grade)

    def student_reads(self):
        cache.clear()
        self.client.force_authenticate(self.student)
        response = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.client.force_authenticate(self.teacher)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return ast.literal_eval(response.data["formatted_grade"])


class AHandEditRunsNoAI(HandEditBase):
    def assert_no_ai(self):
        self.launch.assert_not_called()
        self.summary.delay.assert_not_called()
        self.assertFalse(
            BackgroundProcessingTask.objects.filter(
                submission=self.submission,
                task_type=BackgroundTaskType.FORMATTED_GRADE,
            ).exists()
        )

    def test_a_question_edit_queues_no_formatter_and_no_summary(self):
        self.hand_edit({"question_scores": {"3": 5}})
        self.assert_no_ai()

    def test_a_total_only_edit_queues_no_formatter_and_no_summary(self):
        self.hand_edit({"score": 20})
        self.assert_no_ai()

    def test_nor_does_an_edit_of_an_unpublished_row(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            is_published=False
        )
        self.hand_edit({"question_scores": {"1": 9}})
        self.assert_no_ai()


class TheNumbersComeUpToDate(HandEditBase):
    def test_a_question_edit_restates_the_score_and_that_question(self):
        response = self.hand_edit({"question_scores": {"3": 5}})

        for formatted in (
            self.stored(),
            self.student_reads(),
            ast.literal_eval(response.data["formatted_grade"]),
        ):
            self.assertEqual(
                formatted["overall_performance_summary"]["score_statement"],
                "You scored 15 out of 25 points, giving you a final grade of 60.00%.",
            )
            self.assertEqual(
                numbers_of(formatted), {"1": (6, 10), "2": (4, 10), "3": (5, 5)}
            )

    def test_a_total_only_edit_restates_the_score_and_keeps_the_questions(self):
        # A total-only edit leaves the questions as the AI scored them
        # (manual_override.reconciled is false); so does their feedback.
        self.hand_edit({"score": 20})

        formatted = self.student_reads()
        self.assertEqual(
            formatted["overall_performance_summary"]["score_statement"],
            "You scored 20 out of 25 points, giving you a final grade of 80.00%.",
        )
        self.assertEqual(
            numbers_of(formatted), {"1": (6, 10), "2": (4, 10), "3": (3, 5)}
        )
        self.assertIs(self.row().feedback["manual_override"]["reconciled"], False)

    def test_the_numbers_beside_it_agree(self):
        self.hand_edit({"question_scores": {"1": 10, "3": 5}})

        row = self.row()
        self.assertEqual(
            (float(row.score), float(row.score_percentage), row.max_points),
            (19.0, 76.0, 25),
        )
        summary = row.feedback["grading_summary"]
        self.assertEqual((summary["total_score"], summary["percentage"]), (19, 76.0))
        note = row.feedback["score_calculation_verification"]
        self.assertEqual(
            (note["individual_scores"], note["manual_sum"]), ([10, 4, 5], 19)
        )


class TheAIsWordsStay(HandEditBase):
    def test_a_question_edit_changes_no_word(self):
        self.hand_edit({"question_scores": {"1": 2, "2": 10}})
        self.assertEqual(words_of(self.stored()), words_of(FORMATTED))
        teacher_only = self.stored()["final_recommendations"]
        self.assertEqual(teacher_only, FORMATTED["final_recommendations"])

    def test_a_total_only_edit_changes_no_word(self):
        self.hand_edit({"score": 1})
        self.assertEqual(words_of(self.stored()), words_of(FORMATTED))

    def test_the_student_reads_the_same_words(self):
        self.hand_edit({"question_scores": {"2": 9}})
        self.assertEqual(words_of(self.student_reads()), words_of(FORMATTED))


class AHandEditNeedsNoCredits(HandEditBase):
    """Owner ruling 5A (2026-12-03): a hand grade edit spends nothing, so it
    no longer needs a credit balance (IsAuthenticated and IsTeacher only)."""

    def test_a_teacher_with_no_wallet_can_change_a_grade(self):
        CreditWallet.objects.filter(user=self.teacher).delete()
        response = self.hand_edit({"question_scores": {"3": 5}})
        self.assertEqual(self.row().score, response.data["score"])

    def test_a_teacher_with_an_empty_wallet_can_change_a_grade(self):
        wallet = CreditWallet.objects.get(user=self.teacher)
        wallet.buckets.update(used_credits=F("total_credits"))
        before = list(wallet.buckets.values_list("used_credits", flat=True))
        self.hand_edit({"score": 20})
        self.assertEqual(self.row().score, 20)
        after = list(wallet.buckets.values_list("used_credits", flat=True))
        self.assertEqual(after, before)

    def test_a_student_is_still_refused(self):
        self.client.force_authenticate(self.student)
        response = self.client.patch(self.url(), {"score": 20}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class WhatIsLeftAsItIs(HandEditBase):
    def test_a_row_with_no_formatted_grade_stays_without_one(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            formatted_grade=None
        )
        self.hand_edit({"question_scores": {"3": 5}})
        self.assertIsNone(self.row().formatted_grade)
        self.launch.assert_not_called()

    def test_text_that_cannot_be_read_is_left_alone(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            formatted_grade="OLD FORMATTED GRADE"
        )
        self.hand_edit({"score": 20})
        self.assertEqual(self.row().formatted_grade, "OLD FORMATTED GRADE")

    def test_a_refused_edit_changes_nothing(self):
        before = self.row().formatted_grade
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(self.url(), {"score": 99}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.row().formatted_grade, before)


# ---------------------------------------------------------------------------
# POST submissions/{id}/refresh-feedback/
# ---------------------------------------------------------------------------


class RefreshFeedbackBase(HandEditBase):
    def refresh_url(self, pk=None):
        return reverse(
            "student-submission-refresh-feedback",
            kwargs={"pk": pk or self.submission.pk},
        )

    def refresh(self, user=None):
        self.client.force_authenticate(user or self.teacher)
        with patch("students.views.formatted_grade_async") as task:
            task.delay.return_value.id = "refresh-task-id"
            response = self.client.post(self.refresh_url())
        self.task = task
        return response


class RefreshFeedbackQueuesTheFormatter(RefreshFeedbackBase):
    def test_the_teacher_gets_a_tracked_task(self):
        response = self.refresh()

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertEqual(str(response.data["task_id"]), "refresh-task-id")
        self.assertEqual(str(response.data["submission_id"]), str(self.submission.pk))
        tracked = BackgroundProcessingTask.objects.get(
            submission=self.submission, task_type=BackgroundTaskType.FORMATTED_GRADE
        )
        self.assertEqual(tracked.requested_by, self.teacher)
        self.assertEqual(tracked.celery_task_id, "refresh-task-id")

    def test_the_formatter_is_sent_the_grade_as_it_is_now(self):
        self.hand_edit({"question_scores": {"1": 7}})
        self.refresh()

        args, kwargs = self.task.delay.call_args
        self.assertEqual(args[0], str(self.submission.pk))
        self.assertIn('"score_awarded": 7', args[1].replace("'", '"'))
        self.assertIsNotNone(kwargs["result_stamp"])

    def test_the_current_feedback_stays_until_the_new_one_lands(self):
        before = self.row().formatted_grade
        self.refresh()
        self.assertEqual(self.row().formatted_grade, before)

    def test_the_new_wording_lands_on_the_row(self):
        from assignments.tasks import formatted_grade_async

        self.refresh()
        args, kwargs = self.task.delay.call_args
        new = copy.deepcopy(FORMATTED)
        new["overall_performance_summary"]["performance_narrative"] = "NEW WORDS"
        with patch("assignments.tasks.ai_processor.formatted_grade", return_value=new):
            formatted_grade_async(*args, **{**kwargs, "processing_task_id": None})
        stored = self.stored()
        self.assertEqual(
            stored["overall_performance_summary"]["performance_narrative"], "NEW WORDS"
        )


class WhoMayRefreshFeedback(RefreshFeedbackBase):
    def test_another_teacher_gets_not_found(self):
        stranger = CustomUser.objects.create_user(
            email="refresh-stranger@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            is_active=True,
        )
        give_credits(stranger)
        response = self.refresh(stranger)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.task.delay.assert_not_called()

    def test_the_student_is_refused(self):
        response = self.refresh(self.student)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.task.delay.assert_not_called()

    def test_a_teacher_with_no_credits_is_refused(self):
        CreditWallet.objects.filter(user=self.teacher).delete()
        response = self.refresh()
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        # Owner 5A (2026-12-03): refresh-feedback keeps the credit check,
        # and its refusal is the coded one.
        coded = response.json()["error"]["field_errors"]
        self.assertEqual(coded["reason_code"], "INSUFFICIENT_CREDITS")
        self.task.delay.assert_not_called()

    def test_a_get_is_not_allowed(self):
        self.client.force_authenticate(self.teacher)
        response = self.client.get(self.refresh_url())
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)


class WhatRefreshFeedbackRefuses(RefreshFeedbackBase):
    """SM review 2026-12-03 (the owner: error responses in the proper
    format): both refusals answer in the house coded envelope."""

    def assert_coded(self, response, reason_code, sentence, remediation):
        body = response.json()
        self.assertIs(body["success"], False)
        self.assertEqual(body["message"], sentence)
        # The renderer carries the coded body under error.field_errors, as
        # every other coded refusal.
        error = body["error"]["field_errors"]
        self.assertEqual(error["error"], sentence)
        self.assertEqual(error["reason_code"], reason_code)
        self.assertEqual(error["error_class"], "USER")
        self.assertEqual(error["remediation"], remediation)
        self.assertIs(error["retryable"], False)
        self.assertEqual(error["params"], {})
        self.assertIn("reference", error)

    def test_an_ungraded_row_is_refused_with_the_house_text(self):
        self.set_grade(feedback=None, graded_at=None, formatted_grade=None)
        response = self.refresh()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_coded(
            response,
            "SUBMISSION_NOT_GRADED",
            "Submission has not been graded yet.",
            "Grade it first, then refresh the feedback.",
        )
        self.task.delay.assert_not_called()

    def test_a_row_holding_a_re_grade_for_approval_is_refused(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            pending_result={"score": "3"},
            pending_graded_at=timezone.now() + timedelta(minutes=1),
        )
        before = self.row().formatted_grade
        response = self.refresh()
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        # Owner-approved D1, word for word: the sentence, then what to do.
        self.assert_coded(
            response,
            "REGRADE_AWAITING_APPROVAL",
            "This submission has a re-grade waiting for your approval.",
            "Publish it or discard it, then refresh the feedback.",
        )
        self.task.delay.assert_not_called()
        self.assertEqual(self.row().formatted_grade, before)
        self.assertFalse(
            BackgroundProcessingTask.objects.filter(submission=self.submission).exists()
        )


class TheSwaggerExamplesAreTheRealReplies(RefreshFeedbackBase):
    def example(self, code):
        responses = docs.refresh_feedback_responses(None)
        return responses[code].examples[0].value

    def test_started(self):
        real = self.refresh().json()
        expected = copy.deepcopy(self.example(202))
        expected["data"]["submission_id"] = str(self.submission.pk)
        expected["data"]["task_id"] = "refresh-task-id"
        self.assertEqual(real, expected)

    def coded(self, response):
        """The real body, its per-request reference set to the example's."""
        body = response.json()
        self.assertTrue(body["error"]["field_errors"]["reference"])
        body["error"]["field_errors"]["reference"] = docs.EXAMPLE_REFERENCE
        return body

    def test_not_graded(self):
        self.set_grade(feedback=None, graded_at=None, formatted_grade=None)
        self.assertEqual(self.coded(self.refresh()), self.example(400))

    def test_held(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            pending_result={"score": "3"}, pending_graded_at=timezone.now()
        )
        self.assertEqual(self.coded(self.refresh()), self.example(409))


# ---------------------------------------------------------------------------
# feedback_out_of_date (owner, 2026-12-02, 1B): teacher only
# ---------------------------------------------------------------------------


class FeedbackOutOfDate(RefreshFeedbackBase):
    """True once a hand edit is newer than the formatter's last wording of
    the feedback (the `formatted_at` stamp it writes into the formatted
    grade); a row worded before the stamp existed counts as worded before
    any edit. False with no hand edit, and with no formatted grade."""

    def teacher_detail(self):
        cache.clear()
        self.client.force_authenticate(self.teacher)
        response = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["feedback_out_of_date"]

    def let_the_refresh_land(self):
        from assignments.tasks import formatted_grade_async

        self.refresh()
        args, kwargs = self.task.delay.call_args
        with patch(
            "assignments.tasks.ai_processor.formatted_grade",
            return_value=copy.deepcopy(FORMATTED),
        ):
            formatted_grade_async(*args, **{**kwargs, "processing_task_id": None})

    def test_no_hand_edit_is_not_out_of_date(self):
        self.assertIs(self.teacher_detail(), False)

    def test_a_question_edit_makes_it_out_of_date(self):
        response = self.hand_edit({"question_scores": {"3": 5}})
        self.assertIs(response.data["feedback_out_of_date"], True)
        self.assertIs(self.teacher_detail(), True)

    def test_a_total_only_edit_makes_it_out_of_date(self):
        self.hand_edit({"score": 20})
        self.assertIs(self.teacher_detail(), True)

    def test_the_refreshed_feedback_landing_makes_it_up_to_date(self):
        self.hand_edit({"question_scores": {"3": 5}})

        self.let_the_refresh_land()

        self.assertIn("formatted_at", self.stored())
        self.assertIs(self.teacher_detail(), False)

    def test_an_edit_after_the_refresh_makes_it_out_of_date_again(self):
        self.hand_edit({"question_scores": {"3": 5}})
        self.let_the_refresh_land()

        self.hand_edit({"question_scores": {"3": 4}})

        self.assertIs(self.teacher_detail(), True)

    def test_no_formatted_grade_is_not_out_of_date(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            formatted_grade=None
        )
        self.hand_edit({"score": 20})
        self.assertIs(self.teacher_detail(), False)

    def test_the_student_is_never_sent_it(self):
        self.hand_edit({"question_scores": {"3": 5}})
        self.let_the_refresh_land()
        self.hand_edit({"score": 20})

        cache.clear()
        self.client.force_authenticate(self.student)
        response = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        text = str(response.data)
        self.assertNotIn("feedback_out_of_date", text)
        self.assertNotIn("formatted_at", text)

    def test_nor_is_the_formatter(self):
        from students.feedback_projection import grading_result_for_formatter

        self.hand_edit({"question_scores": {"3": 5}})
        self.refresh()
        sent = self.task.delay.call_args.args[1]
        self.assertNotIn("feedback_out_of_date", sent)
        self.assertNotIn("formatted_at", sent)
        self.assertNotIn(
            "formatted_at", str(grading_result_for_formatter(self.row().feedback))
        )


BROKER_SAID = "the-broker-said-this"


class WhenRefreshFeedbackCannotBeQueued(RefreshFeedbackBase):
    """SM review 2026-12-03: refresh-feedback is the one route here that
    queues, so a failure to queue answers in the house format (a clean 503
    with the approved "temporarily unavailable" sentence, as grade-async),
    never a bare 500. The feedback and the flag stay as they were, and the
    log names the submission and the error's class only: no student name,
    no email, no broker text."""

    def setUp(self):
        super().setUp()
        # A named student: with an empty name, "the name is not in the log"
        # could neither pass nor catch anything. The prompt the route builds
        # for the task holds this name.
        self.student.first_name = "Adaeze"
        self.student.last_name = "Okonkwo"
        self.student.save(update_fields=["first_name", "last_name"])
        self.hand_edit({"question_scores": {"3": 5}})

    def refused(self, error):
        self.client.force_authenticate(self.teacher)
        with patch("students.views.formatted_grade_async") as task:
            task.delay.side_effect = error
            with self.assertLogs("students.views", level="ERROR") as logs:
                response = self.client.post(self.refresh_url())
        return response, "\n".join(logs.output)

    def assert_a_clean_refusal(self, response):
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        body = response.json()
        self.assertIs(body["success"], False)
        self.assertIn("temporarily unavailable", body["message"].lower())
        self.assertTrue(body["error"])
        self.assertNotIn(BROKER_SAID, str(body))

    def assert_nothing_changed(self, before):
        self.assertEqual(self.row().formatted_grade, before)
        self.client.force_authenticate(self.teacher)
        cache.clear()
        detail = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.assertIs(detail.data["feedback_out_of_date"], True)
        tracked = BackgroundProcessingTask.objects.get(
            submission=self.submission, task_type=BackgroundTaskType.FORMATTED_GRADE
        )
        self.assertEqual(tracked.status, "FAILURE")

    def assert_logged_by_id_only(self, logged, error_class):
        self.assertIn(str(self.submission.pk), logged)
        self.assertIn(error_class, logged)
        self.assertNotIn(BROKER_SAID, logged)
        # Each value is shown to be something before it is looked for.
        email, name = self.student.email, self.student.get_full_name()
        self.assertTrue(email)
        self.assertEqual(name, "Adaeze Okonkwo")
        self.assertNotIn(email, logged)
        self.assertNotIn(name, logged)
        self.assertNotIn(self.student.last_name, logged)

    def test_an_unreachable_broker(self):
        from kombu.exceptions import OperationalError

        before = self.row().formatted_grade
        response, logged = self.refused(OperationalError(BROKER_SAID))

        self.assert_a_clean_refusal(response)
        self.assert_nothing_changed(before)
        self.assert_logged_by_id_only(logged, "OperationalError")

    def test_any_other_failure_to_queue(self):
        before = self.row().formatted_grade
        response, logged = self.refused(RuntimeError(BROKER_SAID))

        self.assert_a_clean_refusal(response)
        self.assert_nothing_changed(before)
        self.assert_logged_by_id_only(logged, "RuntimeError")
