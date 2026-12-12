"""Formatted feedback: a failed AI call is not charged (owner, 2026-12-13;
NFR-CRD-04), a redelivery after success does nothing, and a failed row that is
run again still runs. The teacher pays; the caller is the student."""

import json
from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from assignments.tasks import format_grade, formatted_grade_async
from billing.testing.uncharged import UnchargedMixin, reply
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskType,
    StudentSubmission,
)
from students.task_tracking import create_processing_task
from students.tests_formatter_input import grading_result, make_people_and_submission

GOOD = json.dumps({"overall_performance_summary": {"score_statement": "Well done."}})


class Formatted(UnchargedMixin):
    def setUp(self):
        self.teacher, self.submission = make_people_and_submission(
            feedback=grading_result()
        )
        self.fund(self.teacher)
        access = patch(
            "ai_processor.services.can_ai_be_used_for_assignment",
            return_value=(True, ""),
        )
        access.start()
        self.addCleanup(access.stop)

    def new_row(self):
        return create_processing_task(
            requested_by=self.teacher,
            task_type=BackgroundTaskType.FORMATTED_GRADE,
            submission=self.submission,
        )

    def run_task(self, task, row, *replies):
        with self.provider(*replies), patch.object(format_grade, "update_state"):
            task.apply(
                args=(str(self.submission.pk), "a prompt"),
                kwargs={"processing_task_id": str(row.pk)},
            )
        row.refresh_from_db()
        return StudentSubmission.objects.get(pk=self.submission.pk).formatted_grade

    def test_a_failed_reply_is_uncharged(self):
        for task in (formatted_grade_async, format_grade):
            for content in ("", "not json"):
                with self.subTest(task=task.name, content=content):
                    row = self.new_row()
                    self.run_task(task, row, reply(content, 100))
                    self.assertEqual(row.status, "FAILURE")
                    self.assertSpent(self.teacher)

    def test_formatted_feedback_costs_what_it_did(self):
        for spent, task in ((100, formatted_grade_async), (200, format_grade)):
            with self.subTest(task=task.name):
                row = self.new_row()
                self.assertTrue(self.run_task(task, row, reply(GOOD, 100)))
                self.assertEqual(row.status, "SUCCESS")
                self.assertSpent(self.teacher, spent)

    def test_a_redelivery_after_success_changes_nothing(self):
        for spent, task in ((100, formatted_grade_async), (200, format_grade)):
            with self.subTest(task=task.name):
                row = self.new_row()
                self.run_task(task, row, reply(GOOD, 100))
                rows = BackgroundProcessingTask.objects.filter(pk=row.pk).values()
                before = rows.get()
                self.run_task(task, row)
                self.assertEqual(rows.get(), before)
                self.assertSpent(self.teacher, spent)

    def test_a_failed_row_run_again_still_runs(self):
        row = self.new_row()
        self.run_task(formatted_grade_async, row, reply("", 100))
        self.assertTrue(self.run_task(formatted_grade_async, row, reply(GOOD, 300)))
        self.assertSpent(self.teacher, 300)


@override_settings(BILLING_HOLDS_ENABLED=True)
class FormattedHoldsOn(Formatted, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False)
class FormattedHoldsOff(Formatted, APITestCase):
    holds_on = False
