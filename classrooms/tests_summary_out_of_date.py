"""The AI student summary's out-of-date flag (owner, 2026-12-02).

A hand edit no longer refreshes the teacher's AI summary of a student
(students/tests_hand_edit_no_ai_rerun.py). The teacher is told instead:

- GET courses/{id}/student-summary carries `summary_out_of_date`, in the
  stored summary's reply and in the refresh task's result;
- the teacher dashboard's student analytics list carries
  `ai_student_summary_out_of_date` beside `ai_student_summary`.

True when one of the student's grades in the course changed after the
summary was written (a grading or a hand edit after
ai_summary_generated_at); false with no summary at all. The dashboard's
15-minute cache never hides the change: every grade save and every summary
save already moves the teacher's cache generation.
"""

from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from classrooms.models import StudentCourse
from classrooms.tasks import student_summary_async
from students.models import StudentSubmission
from students.tests_hand_edit_no_ai_rerun import HandEditBase


class SummaryOutOfDateBase(HandEditBase):
    def setUp(self):
        super().setUp()
        self.enrollment = StudentCourse.objects.get(
            student=self.student, course=self.assignment.course
        )
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary="AI SUMMARY",
            ai_summary_generated_at=timezone.now() + timedelta(seconds=1),
        )

    def summary_reply(self):
        self.client.force_authenticate(self.teacher)
        response = self.client.get(
            reverse("course-student-summary", kwargs={"pk": self.assignment.course_id}),
            {"student_id": str(self.student.pk)},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIs(response.data["cached"], True)
        return response.data["summary_out_of_date"]

    def dashboard_row(self):
        self.client.force_authenticate(self.teacher)
        response = self.client.get(
            f"/api/v1/teacher-admin/dashboard/students/{self.assignment.course_id}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (row,) = [
            row
            for row in response.data["results"]
            if str(row["student_id"]) == str(self.student.pk)
        ]
        self.assertEqual(row["ai_student_summary"], self.enrollment_now().ai_summary)
        return row["ai_student_summary_out_of_date"]

    def enrollment_now(self):
        return StudentCourse.objects.get(pk=self.enrollment.pk)

    def refresh_summary(self):
        """The summary task, its AI call replaced."""
        with patch(
            "classrooms.tasks.ai_processor.generate_student_summary",
            return_value="NEW AI SUMMARY",
        ):
            return student_summary_async(
                str(self.student.pk),
                str(self.teacher.pk),
                str(self.assignment.course_id),
            )


class TheFlag(SummaryOutOfDateBase):
    def test_a_summary_written_after_every_grade_is_up_to_date(self):
        self.assertIs(self.summary_reply(), False)
        self.assertIs(self.dashboard_row(), False)

    def test_a_question_edit_makes_it_out_of_date(self):
        self.hand_edit({"question_scores": {"3": 5}})

        self.assertIs(self.summary_reply(), True)
        self.assertIs(self.dashboard_row(), True)

    def test_a_total_only_edit_makes_it_out_of_date(self):
        self.hand_edit({"score": 20})

        self.assertIs(self.summary_reply(), True)
        self.assertIs(self.dashboard_row(), True)

    def test_an_ai_grading_after_the_summary_counts_too(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            graded_at=timezone.now() + timedelta(minutes=5)
        )
        self.assertIs(self.summary_reply(), True)

    def test_a_refresh_makes_it_up_to_date_again(self):
        self.hand_edit({"question_scores": {"3": 5}})

        result = self.refresh_summary()

        self.assertIs(result["summary_out_of_date"], False)
        self.assertIs(self.summary_reply(), False)
        self.assertIs(self.dashboard_row(), False)

    def test_no_summary_is_not_out_of_date(self):
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary=None, ai_summary_generated_at=None
        )
        self.hand_edit({"score": 20})
        self.assertIs(self.dashboard_row(), False)


class TheDashboardCacheDoesNotHideIt(SummaryOutOfDateBase):
    def test_an_edit_shows_at_once_after_a_cached_read(self):
        self.assertIs(self.dashboard_row(), False)  # now cached

        self.hand_edit({"question_scores": {"1": 9}})

        self.assertIs(self.dashboard_row(), True)

    def test_a_refresh_shows_at_once_after_a_cached_read(self):
        self.hand_edit({"question_scores": {"1": 9}})
        self.assertIs(self.dashboard_row(), True)  # now cached

        self.refresh_summary()

        self.assertIs(self.dashboard_row(), False)
