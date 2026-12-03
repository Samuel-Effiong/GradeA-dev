"""A duplicate typed assignment is refused with a coded 409 (owner ruling
2026-12-03 on bug 2).

QA on beta: a second create-async with the same course, title and text
(a resubmit after a failed draft, or a double POST) hit the database's
unique_assignment_per_course constraint and answered the generic 500
{"success": false, "message": "An unexpected error occurred...",
"error": {}}. Plain create did the same.

Now both refuse it before anything is saved, processed or charged, with
ASSIGNMENT_ALREADY_EXISTS in the house coded envelope. Two POSTs racing past
that check meet the constraint, and the IntegrityError is answered with the
same 409. Wording approved by the owner the same day.

    python manage.py test assignments.tests_typed_duplicate_refusal
"""

from unittest.mock import patch

from django.urls import reverse
from rest_framework import status

from assignments.models import Assignment
from assignments.tests_typed_assignment_format import (
    EXTRACT,
    TypedBase,
    give_credits,
    payload,
)
from classrooms.models import Course
from students.models import BackgroundProcessingTask

# Owner approved 2026-12-03.
MESSAGE = "This course already has an assignment with this title and text."
REMEDIATION = "Open that assignment, or change the title."

PRECHECK = "assignments.duplicates.already_exists"


class DuplicateBase(TypedBase):
    URL_NAME = ""

    def setUp(self):
        super().setUp()
        give_credits(self.teacher)

    def post(self, title="Same", text="same text", course=None):
        body = {"course": str((course or self.course).id), "raw_input": text}
        if title is not None:
            body["title"] = title
        with patch(EXTRACT, side_effect=lambda *a, **k: payload()) as ai:
            with patch("assignments.views.launch_processing_task") as launch:
                launch.return_value.id = "celery-id"
                response = self.client.post(reverse(self.URL_NAME), body, format="json")
        return response, ai, launch

    def assert_refused(self, response):
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        body = response.json()
        self.assertIs(body["success"], False)
        self.assertEqual(body["message"], MESSAGE)
        envelope = body["error"]["field_errors"]
        self.assertEqual(envelope["reason_code"], "ASSIGNMENT_ALREADY_EXISTS")
        self.assertEqual(envelope["error_class"], "USER")
        self.assertEqual(envelope["remediation"], REMEDIATION)
        self.assertIs(envelope["retryable"], False)
        self.assertIn("reference", envelope)

    def assert_nothing_started(self, ai, launch):
        ai.assert_not_called()
        launch.assert_not_called()


class CreateAsyncRefusesADuplicate(DuplicateBase):
    URL_NAME = "assignment-create-async"

    def test_a_second_post_is_a_coded_409(self):
        first, _, _ = self.post()
        self.assertEqual(first.status_code, status.HTTP_202_ACCEPTED)
        second, ai, launch = self.post()
        self.assert_refused(second)
        self.assert_nothing_started(ai, launch)
        self.assertEqual(Assignment.objects.filter(title="Same").count(), 1)
        self.assertEqual(BackgroundProcessingTask.objects.count(), 1)

    def test_a_race_past_the_check_is_the_same_409(self):
        self.post()
        with patch(PRECHECK, return_value=False):
            second, ai, launch = self.post()
        self.assert_refused(second)
        self.assert_nothing_started(ai, launch)
        self.assertEqual(BackgroundProcessingTask.objects.count(), 1)

    def test_a_different_title_or_course_is_not_a_duplicate(self):
        self.post()
        other_course = Course.objects.create(
            name="Other", teacher=self.teacher, session=self.course.session
        )
        for kwargs in ({"title": "Other"}, {"course": other_course}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                response, _, _ = self.post(**kwargs)
                self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

    def test_two_untitled_posts_are_not_duplicates(self):
        # The constraint treats a missing title as distinct, as before.
        for _ in range(2):
            response, _, _ = self.post(title=None)
            self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)


class CreateRefusesADuplicate(DuplicateBase):
    URL_NAME = "assignment-list"

    def test_a_second_post_is_a_coded_409(self):
        first, _, _ = self.post()
        self.assertEqual(first.status_code, status.HTTP_202_ACCEPTED)
        second, ai, launch = self.post()
        self.assert_refused(second)
        self.assert_nothing_started(ai, launch)
        self.assertEqual(Assignment.objects.filter(title="Same").count(), 1)

    def test_a_race_past_the_check_is_the_same_409(self):
        self.post()
        with patch(PRECHECK, return_value=False):
            second, ai, launch = self.post()
        self.assert_refused(second)
        self.assert_nothing_started(ai, launch)
