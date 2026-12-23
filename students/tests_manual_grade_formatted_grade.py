"""The formatted grade after a teacher's manual grade.

The formatted grade is the worded version of a grading result that a
student reads. Its first sentence states the score.

H-144 (SM, 2026-10-06) cleared it in the same save as a manual grade and
queued the formatter to word the new result. The owner reversed that on
2026-12-02: a manual grade runs no AI. The formatted grade is kept, and its
numbers - the score sentence first - are restated from the saved grade in
the same save, so the old score never stands beside the new one. The
teacher asks for new wording with refresh-feedback
(tests_hand_edit_no_ai_rerun).
"""

from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from rest_framework import status

from students.models import StudentSubmission
from students.tests_answer_document_before_release import AnswerDocumentBase

OLD_STATEMENT = "You scored 7 out of 10 points, giving you a final grade of 70.00%."
OLD_FORMATTED = {"overall_performance_summary": {"score_statement": OLD_STATEMENT}}
#: what the formatter returns; the task rewrites the statement from the row
FROM_THE_FORMATTER = {"overall_performance_summary": {"score_statement": "anything"}}
NEW_STATEMENT = "You scored 9 out of 10 points, giving you a final grade of 90.00%."


class ManualGradeBase(AnswerDocumentBase):
    released = True

    def setUp(self):
        super().setUp()
        self.grade_by_ai(self.submission, 7)
        # As the formatting task leaves it: the dictionary assigned to a
        # text column, which stores its text form.
        row = StudentSubmission.objects.get(pk=self.submission.pk)
        row.formatted_grade = str(OLD_FORMATTED)
        row.save(update_fields=["formatted_grade"])
        if self.released:
            self.release()

    def stored_formatted(self):
        return StudentSubmission.objects.get(pk=self.submission.pk).formatted_grade

    def patch_grade(self, score=9):
        self.client.force_authenticate(self.teacher)
        return self.client.patch(
            reverse(
                "student-submission-update-grade", kwargs={"pk": self.submission.pk}
            ),
            {"score": score},
            format="json",
        )

    def override(self, score=9):
        """The manual grade, with any task launch replaced and counted."""
        with patch("students.views.launch_processing_task") as launch:
            response = self.patch_grade(score)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            if self.released:
                # On a published paper the edit waits for Publish (owner,
                # 2026-12-23; students/tests_held_hand_edits.py): published here, and
                # Publish's answer (the paper with the edit) returned.
                response = self.client.post(
                    reverse(
                        "student-submission-publish-grade",
                        kwargs={"pk": self.submission.pk},
                    )
                )
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
        launch.assert_not_called()
        return response

    def student_reads(self):
        self.client.force_authenticate(self.student)
        response = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data


class TheStatementFollowsTheNewScore(ManualGradeBase):
    def test_before_the_manual_grade_the_student_reads_the_old_statement(self):
        """The control: the fixture's text does reach the student."""
        self.assertIn(OLD_STATEMENT, str(self.student_reads()["formatted_grade"]))

    def test_the_route_keeps_the_formatted_grade_with_the_new_statement(self):
        self.override()

        self.assertIn(NEW_STATEMENT, self.stored_formatted())
        self.assertNotIn(OLD_STATEMENT, self.stored_formatted())

    def test_the_routes_own_answer_has_the_new_score_and_statement(self):
        response = self.override()

        self.assertEqual(Decimal(str(response.data["score"])), Decimal("9"))
        self.assertIn(NEW_STATEMENT, str(response.data["formatted_grade"]))

    def test_a_released_student_reads_the_new_score_and_statement(self):
        self.student_reads()  # cached, as a student who had the page open

        self.override()

        after = self.student_reads()
        self.assertEqual(Decimal(str(after["score"])), Decimal("9"))
        self.assertIn(NEW_STATEMENT, str(after["formatted_grade"]))
        self.assertNotIn(OLD_STATEMENT, str(after["formatted_grade"]))

    def test_the_notice_is_still_sent_and_nothing_is_queued(self):
        # The notice now goes at Publish (owner, 2026-12-23), from the
        # release of the held edit, after its commit.
        with (
            patch("students.services.notify_student_of_graded_submission") as notice,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.override()

        notice.assert_called_once()


class BeforeReleaseItFollowsToo(ManualGradeBase):
    """A student reads no formatted grade before release whatever is
    stored. The teacher does, and the old score is as wrong for them."""

    released = False

    def test_the_route_restates_the_stored_formatted_grade(self):
        response = self.override()

        self.assertIn(NEW_STATEMENT, self.stored_formatted())
        self.assertIn(NEW_STATEMENT, str(response.data["formatted_grade"]))
