"""
A teacher changes ONLY the overall score (owner, 2026-12-28).

An overall-only edit leaves the question scores as the AI marked them
(manual_override.reconciled false), so they no longer add up to the total.
No AI runs on a hand edit (owner, 2026-12-03). Two things explain the gap:

1. POST refresh-feedback: the formatter is told, in a plain line, that the
   teacher adjusted the overall grade (never who, when or any id).
2. The student is shown a plain note, written without AI, beside the
   grading summary (grade_adjustment_note), worked out from the RELEASED
   grade: a held edit changes nothing the student is shown until Publish.

Both hold only while the edit is the teacher's and the numbers still differ:
a question-score edit (reconciled true), an overall edit equal to the sum,
or the AI's own arithmetic slip (no marker) shows nothing.
"""

import copy
import json

from django.core.cache import cache
from django.urls import reverse
from rest_framework import status

from students.feedback_projection import (
    adjusted_overall,
    formatter_adjustment_line,
    student_safe_feedback,
)
from students.models import StudentSubmission
from students.tests_hand_edit_no_ai_rerun import RefreshFeedbackBase
from students.tests_question_scores import FEEDBACK, NEVER_FOR_A_STUDENT
from students.tests_student_feedback_routes import as_plain

TEACHER_NAME = ("Zebedee", "Quornsworth")
FACT = "Teacher adjustment:"
NOTE = "grade_adjustment_note"


class OverallAdjustBase(RefreshFeedbackBase):
    def setUp(self):
        super().setUp()
        self.teacher.first_name, self.teacher.last_name = TEACHER_NAME
        self.teacher.save(update_fields=["first_name", "last_name"])

    def prompt(self):
        response = self.refresh()
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        return self.task.delay.call_args[0][1]

    def student_feedback(self):
        cache.clear()
        self.client.force_authenticate(self.student)
        response = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.client.force_authenticate(self.teacher)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["feedback"]


class TheRefreshPrompt(OverallAdjustBase):
    def test_an_overall_only_edit_sends_the_fact(self):
        self.hand_edit({"score": 10})
        prompt = self.prompt()
        self.assertIn(FACT, prompt)
        self.assertIn("the teacher adjusted the overall grade to 10 out of 25", prompt)
        self.assertIn("add up to 13", prompt)
        self.assertIn("say plainly that the final grade was adjusted", prompt)
        self.assertIn("do not invent a reason", prompt)

    def test_a_question_edit_sends_no_fact(self):
        self.hand_edit({"question_scores": {"1": 7}})
        self.assertNotIn(FACT, self.prompt())

    def test_a_question_edit_after_an_overall_one_sends_no_fact(self):
        self.hand_edit({"score": 10})
        self.hand_edit({"question_scores": {"1": 7}})
        self.assertNotIn(FACT, self.prompt())

    def test_an_overall_edit_equal_to_the_sum_sends_no_fact(self):
        self.hand_edit({"score": 13})
        self.assertNotIn(FACT, self.prompt())

    def test_no_edit_sends_no_fact(self):
        self.assertNotIn(FACT, self.prompt())

    def test_nothing_of_the_teacher_reaches_the_prompt(self):
        self.hand_edit({"score": 10})
        marker = self.row().feedback["manual_override"]
        prompt = self.prompt()
        for text in (
            *TEACHER_NAME,
            self.teacher.email,
            str(self.teacher.pk),
            marker["at"],
            "manual_override",
            "reconciled",
        ):
            with self.subTest(text=text):
                self.assertNotIn(text, prompt)


class TheStudentNote(OverallAdjustBase):
    def test_an_overall_only_edit_shows_the_note(self):
        self.hand_edit({"score": 10})
        feedback = self.student_feedback()
        self.assertEqual(
            feedback[NOTE],
            "Your teacher adjusted your overall grade to 10 out of 25. The "
            "question scores show how each answer was marked, so they may "
            "not add up to this grade.",
        )

    def test_and_no_override_field_on_any_student_route(self):
        self.hand_edit({"score": 10})
        cache.clear()
        self.client.force_authenticate(self.student)
        # (url, whether it carries the feedback). The list carries no
        # feedback at all; student-assignments names the course's teacher
        # by design, so the name is checked in the prompt only.
        routes = (
            (
                reverse("student-submission-detail", kwargs={"pk": self.submission.pk}),
                True,
            ),
            (reverse("student-submission-list"), False),
            (reverse("assignment-detail", kwargs={"pk": self.assignment.pk}), True),
            (reverse("student-assignments"), True),
        )
        for url, carries_feedback in routes:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                text = json.dumps(as_plain(response.data))
                if carries_feedback:
                    self.assertIn(NOTE, text)
                for name in (*NEVER_FOR_A_STUDENT, "reconciled"):
                    self.assertNotIn(name, text)

    def test_a_question_edit_shows_no_note(self):
        self.hand_edit({"question_scores": {"1": 7}})
        self.assertNotIn(NOTE, self.student_feedback())

    def test_an_overall_edit_equal_to_the_sum_shows_no_note(self):
        self.hand_edit({"score": 13})
        self.assertNotIn(NOTE, self.student_feedback())

    def test_a_question_edit_after_an_overall_one_clears_the_note(self):
        self.hand_edit({"score": 10})
        self.hand_edit({"question_scores": {"1": 7}})
        self.assertNotIn(NOTE, self.student_feedback())


class AHeldEdit(OverallAdjustBase):
    """A published paper's edit waits for Publish (owner, 2026-12-23): the
    note and the fact follow the released grade."""

    publish_edits = False

    def held_edit(self, body):
        self.client.force_authenticate(self.teacher)
        response = self.patch_grade(body)
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIsNotNone(self.row().pending_result)

    def test_a_held_overall_edit_shows_no_note_until_published(self):
        self.held_edit({"score": 10})
        self.assertNotIn(NOTE, self.student_feedback())
        response = self.client.post(
            reverse(
                "student-submission-publish-grade", kwargs={"pk": self.submission.pk}
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(NOTE, self.student_feedback())

    def test_a_held_question_edit_keeps_a_released_note(self):
        self.hand_edit({"score": 10})
        self.held_edit({"question_scores": {"1": 7}})
        self.assertIn("10 out of 25", self.student_feedback()[NOTE])

    def test_refresh_is_still_refused_while_an_edit_waits(self):
        self.held_edit({"score": 10})
        response = self.refresh()
        self.assertNotEqual(response.status_code, status.HTTP_202_ACCEPTED)


class TheRule(OverallAdjustBase):
    """adjusted_overall, on results built by hand."""

    def result(self, total, marker):
        feedback = copy.deepcopy(FEEDBACK)
        feedback["grading_summary"]["total_score"] = total
        if marker is not None:
            feedback["manual_override"] = marker
        return feedback

    def test_the_ai_s_own_slip_is_not_an_adjustment(self):
        feedback = self.result(11, None)
        self.assertIsNone(adjusted_overall(feedback))
        self.assertEqual(formatter_adjustment_line(feedback), "")
        self.assertNotIn(NOTE, student_safe_feedback(feedback))

    def test_a_reconciled_marker_is_not_an_adjustment(self):
        feedback = self.result(11, {"total_score": 11, "reconciled": True})
        self.assertIsNone(adjusted_overall(feedback))

    def test_an_unreconciled_marker_that_differs_is(self):
        feedback = self.result(12.5, {"total_score": 12.5, "reconciled": False})
        self.assertEqual(adjusted_overall(feedback), ("12.5", "25", "13"))

    def test_damaged_results_show_nothing(self):
        for feedback in (
            None,
            "text",
            {"manual_override": {"reconciled": False}},
            self.result("not a number", {"reconciled": False}),
            self.result(10, "not a dict"),
        ):
            with self.subTest(feedback=feedback):
                self.assertIsNone(adjusted_overall(feedback))
                self.assertEqual(formatter_adjustment_line(feedback), "")

    def test_the_saved_row_is_not_changed(self):
        self.hand_edit({"score": 10})
        before = self.row().feedback
        self.prompt()
        self.student_feedback()
        self.assertEqual(
            StudentSubmission.objects.get(pk=self.submission.pk).feedback, before
        )
