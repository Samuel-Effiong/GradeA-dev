"""An edit that sends new text with a due date or the auto-grade switch saves
them too (owner, 2026-12-13). PATCH dropped both without a word; update-async
and a PATCH without text already saved them. The schedules follow the new
date, null clears it, and a PATCH that fails changes nothing."""

from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django_celery_beat.models import PeriodicTask
from rest_framework.test import APITestCase

from assignments.signals import assignment_due_reminder_task_name
from assignments.tasks import update_assignment_background_task
from assignments.tests_typed_assignment_format import EXTRACT, TYPED, payload
from classrooms.grade_categories import missing_work_task_name
from classrooms.tests_e2_fixtures import (
    categories_on,
    fund_wallet,
    future,
    make_assignment,
    make_course,
    make_teacher,
)

ROUTES = ("assignment-detail", "assignment-update-async")


@categories_on
class DatesWithNewText(APITestCase):
    def setUp(self):
        self.teacher = make_teacher()
        self.course = make_course(self.teacher)
        self.client.force_authenticate(self.teacher)
        self.before, self.after = future(days=5), future(days=9)

    def edit(self, route, assignment, **body):
        """The request, and the background task when the route queues one."""
        with patch("assignments.views.launch_processing_task") as launch:
            launch.return_value.id = "task"
            response = self.client.patch(
                reverse(route, kwargs={"pk": assignment.pk}),
                {"raw_input": TYPED, **body},
                format="json",
            )
        if launch.called:
            update_assignment_background_task.apply(
                args=list(launch.call_args.args[2:]), kwargs=launch.call_args.kwargs
            ).get()
        return response

    def make(self):
        return make_assignment(
            self.course, due_date=self.before, auto_grade_on_due_date=True
        )

    def assert_dates(self, assignment, due, auto_grade):
        """The saved values, and every schedule that follows them."""
        assignment.refresh_from_db()
        self.assertEqual(assignment.due_date, due)
        self.assertEqual(assignment.auto_grade_on_due_date, auto_grade)
        expected = {}
        if due:
            expected = {
                assignment_due_reminder_task_name(assignment.pk, hours): due
                - timedelta(hours=hours)
                for hours in (24, 1)
            }
            expected[missing_work_task_name(assignment.pk)] = due
        if due and auto_grade:
            expected[f"auto-grade-assignment-{assignment.pk}"] = due
        self.assertEqual(
            {
                task.name: task.clocked.clocked_time
                for task in PeriodicTask.objects.filter(
                    name__contains=str(assignment.pk)
                )
            },
            expected,
        )

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_the_dates_and_schedules_are_saved(self, _ai):
        fund_wallet(self.teacher)
        new = self.after.isoformat()
        cases = {
            "a new date": ({"due_date": new}, self.after, True),
            "auto-grade off": ({"auto_grade_on_due_date": False}, self.before, False),
            "both": (
                {"due_date": new, "auto_grade_on_due_date": False},
                self.after,
                False,
            ),
            "null clears the date": ({"due_date": None}, None, True),
            "text alone": ({}, self.before, True),
        }
        for route in ROUTES:
            for name, (body, due, auto_grade) in cases.items():
                with self.subTest(route=route, case=name):
                    assignment = self.make()
                    response = self.edit(route, assignment, **body)
                    self.assertIn(
                        response.status_code, (200, 202), response.content[:300]
                    )
                    self.assert_dates(assignment, due, auto_grade)
                    self.assertEqual(assignment.question_count, 1)

    def test_a_patch_that_fails_changes_nothing(self):
        """No credits, then an AI answer that can't be saved."""
        unusable = payload()
        unusable["questions"][0]["points"] = unusable["total_points"] = 0
        for status in (402, 502):
            with self.subTest(status=status), patch(EXTRACT, return_value=unusable):
                assignment = self.make()
                response = self.edit(
                    "assignment-detail",
                    assignment,
                    due_date=None,
                    auto_grade_on_due_date=False,
                )
                self.assertEqual(response.status_code, status, response.content[:300])
                self.assert_dates(assignment, self.before, True)
            fund_wallet(self.teacher)
