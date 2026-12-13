"""The student summary: a failed AI call is not charged (owner, 2026-12-13;
NFR-CRD-04), a redelivery after success does nothing, and a failed row that is
run again still runs."""

from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from billing.testing.uncharged import UnchargedMixin, reply
from classrooms.models import Course, StudentCourse
from classrooms.tasks import student_summary_async
from students.models import BackgroundProcessingTask, BackgroundTaskType
from students.task_tracking import create_processing_task
from users.models import CustomUser, UserTypes


class Summary(UnchargedMixin):
    def setUp(self):
        self.teacher, self.student = (
            CustomUser.objects.create_user(
                email=f"us.{kind}@example.com".lower(),
                password="testpass123",  # pragma: allowlist secret
                user_type=kind,
                is_active=True,
            )
            for kind in (UserTypes.TEACHER, UserTypes.STUDENT)
        )
        self.fund(self.teacher)
        self.course = Course.objects.create(name="C", teacher=self.teacher)
        self.enrollment = StudentCourse.objects.create(
            course=self.course, student=self.student
        )
        self.row = create_processing_task(
            requested_by=self.teacher, task_type=BackgroundTaskType.STUDENT_SUMMARY
        )

    def run_task(self, *replies, tracked=True):
        people = (self.student, self.teacher, self.course)
        with self.provider(*replies):
            student_summary_async.apply(
                args=tuple(str(x.pk) for x in people),
                kwargs={"processing_task_id": str(self.row.pk) if tracked else None},
            )
        self.enrollment.refresh_from_db()

    def test_an_empty_summary_is_uncharged(self):
        for tracked in (True, False):
            with self.subTest(tracked=tracked):
                self.run_task(reply("", 100), tracked=tracked)
                self.assertSpent(self.teacher)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "FAILURE")

    def test_a_summary_we_fail_to_save_is_uncharged(self):
        with patch.object(StudentCourse, "save", side_effect=RuntimeError("down")):
            self.run_task(reply("Good.", 100))
        self.assertSpent(self.teacher)

    def test_a_summary_costs_what_it_did(self):
        for spent, tracked in ((100, True), (200, False)):
            with self.subTest(tracked=tracked):
                self.run_task(reply("Good.", 100), tracked=tracked)
                self.assertEqual(self.enrollment.ai_summary, "Good.")
                self.assertSpent(self.teacher, spent)

    def test_a_redelivery_after_success_changes_nothing(self):
        self.run_task(reply("Good.", 100))
        before = BackgroundProcessingTask.objects.filter(pk=self.row.pk).values().get()
        self.run_task()
        self.assertEqual(
            BackgroundProcessingTask.objects.filter(pk=self.row.pk).values().get(),
            before,
        )
        self.assertSpent(self.teacher, 100)

    def test_a_failed_row_run_again_still_runs(self):
        self.run_task(reply("", 100))
        self.run_task(reply("Good.", 300))
        self.assertEqual(self.enrollment.ai_summary, "Good.")
        self.assertSpent(self.teacher, 300)


@override_settings(BILLING_HOLDS_ENABLED=True)
class SummaryHoldsOn(Summary, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False)
class SummaryHoldsOff(Summary, APITestCase):
    holds_on = False
