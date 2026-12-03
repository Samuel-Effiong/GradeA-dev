"""Typed-path failures answer in the house coded envelope (owner,
2026-12-03: "ensure that the error responses are in the proper format";
wording approved the same day).

* ASSIGNMENT_EXTRACTION_FAILED (PROVIDER, 502, retryable): the AI could not
  turn the teacher's text into an assignment, or the save refused what it
  returned. Plain create and PATCH answer it; create-async's and
  update-async's tasks store it as the task's reason_code and error.
* An unclassified fault in create-async's task stores the typed sentence,
  not the upload one ("...from your file...").
* PATCH with text and no credits is the coded INSUFFICIENT_CREDITS refusal.
* Uploads keep their own errors: the typed code is never raised for them.

    python manage.py test assignments.tests_typed_error_format
"""

from unittest.mock import patch

from django.urls import reverse
from rest_framework import status

from assignments.exceptions import AssignmentExtractionFailedError
from assignments.models import Assignment
from assignments.services import AssignmentProcessingService
from assignments.tasks import (
    extract_assignment_background_task,
    update_assignment_background_task,
)
from assignments.tests_typed_assignment_format import (
    EXTRACT,
    TypedBase,
    give_credits,
    payload,
)
from students.models import BackgroundTaskStatus

MESSAGE = "We couldn't turn this text into an assignment."
REMEDIATION = (
    "Try again. If it keeps happening, contact support and quote the reference."
)
TYPED_FALLBACK = (
    "We couldn't extract the assignment content from your text. Please check "
    "the text and try again, or contact support if this continues."
)
AI_GAVE_UP = Exception("All 3 attempts failed. Last error: boom")


def unusable_reply(*args, **kwargs):
    """A reply the save refuses: no points anywhere (total_points must be
    greater than 0)."""
    r = payload()
    r["questions"][0]["points"] = 0
    r["total_points"] = 0
    return r


class ErrorFormatBase(TypedBase):
    def setUp(self):
        super().setUp()
        give_credits(self.teacher)

    def assert_extraction_failed(self, response):
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        body = response.json()
        self.assertIs(body["success"], False)
        self.assertEqual(body["message"], MESSAGE)
        envelope = body["error"]["field_errors"]
        self.assertEqual(envelope["reason_code"], "ASSIGNMENT_EXTRACTION_FAILED")
        self.assertEqual(envelope["error_class"], "PROVIDER")
        self.assertEqual(envelope["remediation"], REMEDIATION)
        self.assertIs(envelope["retryable"], True)
        self.assertIn("reference", envelope)


class SyncPathsAnswerA502(ErrorFormatBase):
    def create(self):
        return self.client.post(
            reverse("assignment-list"),
            {"course": str(self.course.id), "raw_input": "typed", "title": "C"},
            format="json",
        )

    def patch_text(self, assignment):
        return self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"raw_input": "typed"},
            format="json",
        )

    def test_create_when_the_ai_gives_up(self):
        with patch(EXTRACT, side_effect=AI_GAVE_UP):
            response = self.create()
        self.assert_extraction_failed(response)
        self.assertFalse(Assignment.objects.filter(title="C").exists())

    def test_create_when_the_save_refuses_the_reply(self):
        with patch(EXTRACT, side_effect=unusable_reply):
            response = self.create()
        self.assert_extraction_failed(response)

    def test_patch_when_the_ai_gives_up(self):
        assignment = self.make_assignment()
        with patch(EXTRACT, side_effect=AI_GAVE_UP):
            response = self.patch_text(assignment)
        self.assert_extraction_failed(response)

    def test_patch_when_the_save_refuses_the_reply(self):
        assignment = self.make_assignment()
        with patch(EXTRACT, side_effect=unusable_reply):
            response = self.patch_text(assignment)
        self.assert_extraction_failed(response)

    def test_patch_without_credits_is_the_coded_refusal(self):
        assignment = self.make_assignment()
        with patch(
            "assignments.views.HasCreditBalance.has_permission", return_value=False
        ):
            response = self.patch_text(assignment)
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data["code"], "insufficient_credits")
        envelope = response.json()["error"]["field_errors"]
        self.assertEqual(envelope["reason_code"], "INSUFFICIENT_CREDITS")


class TasksStoreTheCode(ErrorFormatBase):
    def launched(self, url_name, method="post", **url_kwargs):
        body = {"raw_input": "typed", "title": "T"}
        if method == "post":
            body["course"] = str(self.course.id)
        with patch("assignments.views.launch_processing_task") as launch:
            launch.return_value.id = "celery-id"
            response = getattr(self.client, method)(
                reverse(url_name, kwargs=url_kwargs or None), body, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        return launch

    def run_task(self, task, launch, side_effect):
        processing_task = launch.call_args.args[1]
        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        kwargs = {**kwargs, "processing_task_id": str(processing_task.id)}
        with patch(EXTRACT, side_effect=side_effect):
            task.apply(args=list(args), kwargs=kwargs)
        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.FAILURE)
        return processing_task

    def test_create_async_task_when_the_ai_gives_up(self):
        launch = self.launched("assignment-create-async")
        task = self.run_task(extract_assignment_background_task, launch, AI_GAVE_UP)
        self.assertEqual(task.reason_code, "ASSIGNMENT_EXTRACTION_FAILED")
        self.assertEqual(task.error, MESSAGE)

    def test_create_async_task_when_the_save_refuses_the_reply(self):
        launch = self.launched("assignment-create-async")
        task = self.run_task(extract_assignment_background_task, launch, unusable_reply)
        self.assertEqual(task.reason_code, "ASSIGNMENT_EXTRACTION_FAILED")

    def test_update_async_task_when_the_ai_gives_up(self):
        assignment = self.make_assignment()
        launch = self.launched(
            "assignment-update-async", method="patch", pk=assignment.id
        )
        task = self.run_task(update_assignment_background_task, launch, AI_GAVE_UP)
        self.assertEqual(task.reason_code, "ASSIGNMENT_EXTRACTION_FAILED")

    def test_an_unclassified_fault_stores_the_typed_sentence(self):
        launch = self.launched("assignment-create-async")
        with patch.object(
            AssignmentProcessingService,
            "update_assignment_from_extraction",
            side_effect=RuntimeError("unexpected"),
        ):
            task = self.run_task(extract_assignment_background_task, launch, None)
        self.assertEqual(task.reason_code, "")
        self.assertEqual(task.error, TYPED_FALLBACK)


class UploadsKeepTheirOwnErrors(ErrorFormatBase):
    def test_the_typed_code_is_not_raised_for_an_upload(self):
        with patch(EXTRACT, side_effect=AI_GAVE_UP):
            with self.assertRaises(Exception) as raised:
                AssignmentProcessingService.extract_assignment_data(
                    self.teacher, [], course=self.course, upload=True
                )
        self.assertNotIsInstance(raised.exception, AssignmentExtractionFailedError)
