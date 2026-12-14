"""Typed assignments (create, create-async, PATCH, update-async): a failed AI
call is not charged (owner, 2026-12-13; NFR-CRD-04) and nothing a teacher sees
changes. A redelivery after success does nothing; a failed row that is run
again still runs."""

import json
import uuid
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from assignments.models import Assignment, AssignmentStatus
from assignments.tasks import (
    extract_assignment_background_task,
    update_assignment_background_task,
)
from assignments.tests_typed_assignment_format import payload, run_launched
from assignments.views import typed_extraction_content
from billing.testing.uncharged import UnchargedMixin, reply
from classrooms.models import Course, Session
from students.models import BackgroundProcessingTask, BackgroundTaskType
from students.task_tracking import cancel_processing_task, create_processing_task
from users.models import CustomUser, UserTypes

GOOD = json.dumps(payload())
TASKS = (extract_assignment_background_task, update_assignment_background_task)


def refused_by_the_save():
    answer = payload()
    answer["questions"][0]["points"] = answer["total_points"] = 0
    return json.dumps(answer)


def long_text():
    """Typed text over the chunking threshold: read in two parts."""
    words = "Explain how photosynthesis turns light into sugar. " * 130
    paragraph = {"type": "paragraph", "content": [{"type": "text", "text": words}]}
    return json.dumps({"type": "doc", "content": [paragraph] * 4})


class Typed(UnchargedMixin):
    def setUp(self):
        self.teacher = CustomUser.objects.create_user(
            email="ut.teacher@example.com",
            password="testpass123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            is_active=True,
        )
        self.fund(self.teacher)
        self.course = Course.objects.create(
            name="C",
            teacher=self.teacher,
            session=Session.objects.create(name="Term", teacher=self.teacher),
        )
        self.client.force_authenticate(user=self.teacher)

    def assignment(self):
        return Assignment.objects.create(
            title="Mine", course=self.course, status=AssignmentStatus.DRAFT
        )

    def create(self, *replies, text="Q1. Explain photosynthesis."):
        with self.provider(*replies):
            return self.client.post(
                reverse("assignment-list"),
                {"course": str(self.course.id), "raw_input": text, "title": "New"},
                format="json",
            )

    def edit(self, *replies):
        url = reverse("assignment-detail", args=[str(self.assignment().id)])
        with self.provider(*replies):
            return self.client.patch(url, {"raw_input": "Q1."}, format="json")

    def run_task(self, task, assignment, row, *replies):
        content = typed_extraction_content("Q1.")
        with self.provider(*replies):
            task.apply(
                args=(str(self.teacher.id), str(assignment.id), content),
                kwargs={"raw_input": "Q1.", "processing_task_id": str(row.pk)},
            )
        row.refresh_from_db()
        assignment.refresh_from_db()

    def new_row(self, assignment):
        return create_processing_task(
            requested_by=self.teacher,
            task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
            assignment=assignment,
        )

    # -- in the request ----------------------------------------------------------

    def test_a_failed_request_is_uncharged_and_answers_as_before(self):
        failures = {
            "no usable try": [reply("{", 100), reply("", 100), OSError()],
            "refused by the save": [reply(refused_by_the_save(), 100)],
        }
        for name, replies in failures.items():
            for route in (self.create, self.edit):
                with self.subTest(failure=name, route=route.__name__):
                    response = route(*replies)
                    self.assertEqual(response.status_code, 502)
                    self.assertIn("ASSIGNMENT_EXTRACTION_FAILED", str(response.json()))
                    self.assertSpent(self.teacher)
        # A create that fails leaves no assignment behind.
        self.assertFalse(Assignment.objects.filter(title="New").exists())

    def test_create_charges_only_the_try_that_works(self):
        """Create runs in one transaction: the failed try must not break it."""
        response = self.create(reply("{", 100), reply(GOOD, 700))
        self.assertEqual(response.status_code, 202, response.content[:300])
        self.assertTrue(Assignment.objects.get(title="New").questions)
        self.assertSpent(self.teacher, 700)

    def test_an_edit_charges_only_the_try_that_works(self):
        response = self.edit(reply("{", 100), reply(GOOD, 700))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertSpent(self.teacher, 700)

    def test_long_text_charges_each_part_once(self):
        parts = [reply(GOOD, 10), reply("{", 1_000), reply(GOOD, 20)]
        response = self.create(*parts, text=long_text())
        self.assertEqual(response.status_code, 202, response.content[:300])
        self.assertSpent(self.teacher, 10, 20)

    # -- in the background -------------------------------------------------------

    def test_a_failed_task_is_uncharged(self):
        for task in TASKS:
            for replies in (
                [reply("{", 100), reply("", 100), OSError()],
                [reply(refused_by_the_save(), 100)],
            ):
                with self.subTest(task=task.name, tries=len(replies)):
                    assignment = self.assignment()
                    row = self.new_row(assignment)
                    self.run_task(task, assignment, row, *replies)
                    self.assertEqual(
                        (row.status, row.reason_code),
                        ("FAILURE", "ASSIGNMENT_EXTRACTION_FAILED"),
                    )
                    self.assertSpent(self.teacher)

    def test_a_task_charges_only_the_try_that_works(self):
        for spent, task in ((700, TASKS[0]), (1_400, TASKS[1])):
            with self.subTest(task=task.name):
                assignment = self.assignment()
                row = self.new_row(assignment)
                self.run_task(task, assignment, row, reply("{", 100), reply(GOOD, 700))
                self.assertEqual(row.status, "SUCCESS")
                self.assertSpent(self.teacher, spent)

    def test_a_redelivery_after_success_changes_nothing(self):
        for spent, task in ((700, TASKS[0]), (1_400, TASKS[1])):
            with self.subTest(task=task.name):
                assignment = self.assignment()
                row = self.new_row(assignment)
                self.run_task(task, assignment, row, reply(GOOD, 700))
                rows = BackgroundProcessingTask.objects.filter(pk=row.pk).values()
                before = rows.get()
                self.run_task(task, assignment, row)
                self.assertEqual(rows.get(), before)
                self.assertSpent(self.teacher, spent)

    def test_a_failed_row_run_again_still_runs(self):
        for spent, task in ((700, TASKS[0]), (1_400, TASKS[1])):
            with self.subTest(task=task.name):
                assignment = self.assignment()
                row = self.new_row(assignment)
                self.run_task(task, assignment, row, reply(refused_by_the_save(), 100))
                self.run_task(task, assignment, row, reply(GOOD, 700))
                self.assertTrue(assignment.questions)
                self.assertSpent(self.teacher, spent)

    # -- create-async (owner, 2026-12-13: no assignment until it is ready) -------

    def create_async(self, *replies, while_reading=None):
        """Post it, deliver the message, and return its task row."""
        with patch("assignments.views.launch_processing_task") as launch:
            launch.return_value.id = str(uuid.uuid4())
            response = self.client.post(
                reverse("assignment-create-async"),
                {"course": str(self.course.id), "raw_input": "Q1.", "title": "New"},
                format="json",
            )
        self.assertEqual(response.status_code, 202, response.content[:300])
        row = BackgroundProcessingTask.objects.latest("created_at")
        with self.provider(*replies) as model:
            if while_reading is not None:
                answers = iter(replies)

                def read(*args, **kwargs):
                    while_reading(row)
                    return next(answers)

                model.side_effect = read
            run_launched(launch)
        row.refresh_from_db()
        return row

    def test_create_async_is_charged_when_its_assignment_is_made(self):
        row = self.create_async(reply("{", 100), reply(GOOD, 700))
        self.assertEqual((row.status, row.assignment.title), ("SUCCESS", "New"))
        self.assertSpent(self.teacher, 700)

    def test_create_async_that_makes_no_assignment_costs_only_a_cancel(self):
        def lose_the_course(row):
            Course.objects.filter(pk=self.course.pk).update(teacher=None)

        ends = {
            "refused": (None, refused_by_the_save(), "FAILURE", 0),
            # The AI had done its work (owner, 2026-12-13).
            "cancelled": (cancel_processing_task, GOOD, "CANCELLED", 100),
            "course lost": (lose_the_course, GOOD, "FAILURE", 0),
        }
        spent = 0
        for name, (during, answer, status, cost) in ends.items():
            spent += cost
            with self.subTest(name):
                row = self.create_async(reply(answer, 100), while_reading=during)
                self.assertEqual(row.status, status)
                self.assertFalse(Assignment.objects.exists())
                self.assertSpent(self.teacher, spent)


@override_settings(BILLING_HOLDS_ENABLED=True)
class TypedHoldsOn(Typed, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False)
class TypedHoldsOff(Typed, APITestCase):
    holds_on = False
