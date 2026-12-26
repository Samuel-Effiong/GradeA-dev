"""Every "quote the reference" failure gives a reference a super admin can find
(owner OK, 2026-12-26).

A failed item's `reference` is its stored trace_id (students.item_results).
These tests pin that:
- tasks/status returns it too (F1);
- the worker runs under it, however the item was launched (F2);
- the background failures that wrote no event now write one under it
  (SUBMISSION_UPLOAD, ASSIGNMENT_CREATE / ASSIGNMENT_UPDATE, the backstop's
  CREDIT_HOLD_SWEPT);
- the stale-hold sweep's event carries it (F3);
- the sweep and the backstop store PROVIDER_FAILURE's own text (F4).
A super admin finds each event by filtering the activity log on trace_id.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from ai_processor.exceptions import NOT_CHARGED, ProviderFailureError
from assignments.exceptions import AssignmentExtractionFailedError
from audit.models import AuditEvent
from AutoGrader.request_context import get_request_id, reset_request_id, set_request_id
from billing.testing.holds import (
    ai_ready_teacher,
    fresh,
    funded_wallet,
    holds,
    make_item,
    make_job,
)
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    StudentSubmission,
)
from students.task_tracking import launch_processing_task
from students.tests_upload_credit_door import RICH, _classroom
from users.models import CustomUser, UserTypes

#: PROVIDER_FAILURE's spec message with its default clause, word for word.
PROVIDER_TEXT = (
    "The grading service couldn't finish this item. No credits were charged."
)


def provider_failure():
    return ProviderFailureError(params={"credit_clause": NOT_CHARGED})


def events(trace_id, action):
    return list(AuditEvent.objects.filter(trace_id=trace_id, action=action))


def super_admin_finds(test, trace_id, action):
    """The activity log, as a super admin searches it by the reference."""
    admin = CustomUser.objects.create_user(
        email=f"ref-admin-{uuid4().hex[:8]}@example.com",
        password="testpass123",  # pragma: allowlist secret  # nosec B106
        user_type=UserTypes.SUPER_ADMIN,
        is_staff=True,
        is_superuser=True,
    )
    client = APIClient()
    client.force_authenticate(user=admin)
    response = client.get(
        reverse("super-admin-audit-events"), {"trace_id": str(trace_id)}
    )
    test.assertEqual(response.status_code, 200, response.content[:300])
    # {"success", "message", "data"}; a page puts the rows under results.
    rows = response.json()["data"]
    rows = rows["results"] if isinstance(rows, dict) else rows
    test.assertIn(action, [row["action"] for row in rows])


class TaskStatusReferenceTests(TestCase):
    """F1: the single-task poll returns the item's reference."""

    def setUp(self):
        self.teacher, _, _, self.assignment = _classroom("ref-status", RICH)

    def poll(self, task):
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        return client.get(f"/api/v1/tasks/status/{task.celery_task_id}")

    def tracked(self, **over):
        fields = {
            "requested_by": self.teacher,
            "task_type": BackgroundTaskType.ASSIGNMENT_EXTRACTION,
            "assignment": self.assignment,
            "celery_task_id": str(uuid4()),
            "trace_id": uuid4(),
        }
        fields.update(over)
        return BackgroundProcessingTask.objects.create(**fields)

    def test_a_failed_task_returns_its_stored_reference(self):
        task = self.tracked(
            status=BackgroundTaskStatus.FAILURE,
            reason_code="PROVIDER_FAILURE",
            error=PROVIDER_TEXT,
        )
        response = self.poll(task)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["reference"], str(task.trace_id))

    def test_the_reference_is_the_stored_one_not_the_polling_request(self):
        task = self.tracked(status=BackgroundTaskStatus.FAILURE)
        response = self.poll(task)
        self.assertNotEqual(response["X-Request-ID"], str(task.trace_id))
        self.assertEqual(response.data["reference"], str(task.trace_id))

    def test_an_old_row_with_no_trace_answers_null(self):
        task = self.tracked(trace_id=None)
        self.assertIsNone(self.poll(task).data["reference"])


class _FakeTask:
    """A Celery task whose delay() records the request id it was sent
    under: the id `celery_signals` stamps on the message."""

    def __init__(self):
        self.sent_under = []

    def delay(self, *args, **kwargs):
        self.sent_under.append(get_request_id())
        return SimpleNamespace(id=str(uuid4()))


class LaunchUnderItsTraceTests(TestCase):
    """F2: a launch sends the item under its own stored trace, so the
    worker's events and logs carry the reference the item shows."""

    def setUp(self):
        self.teacher, _, _, self.assignment = _classroom("ref-launch", RICH)

    def item(self, trace_id):
        return BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            task_type=BackgroundTaskType.BATCH_SUBMISSION_GRADING,
            assignment=self.assignment,
            trace_id=trace_id,
        )

    def test_a_launch_from_another_request_or_task_uses_the_items_trace(self):
        # Queue promotion: promote_wallet runs in a task with its own id.
        item, fake = self.item(uuid4()), _FakeTask()
        token = set_request_id(str(uuid4()))
        try:
            promoter = get_request_id()
            launch_processing_task(fake, item)
            self.assertEqual(fake.sent_under, [str(item.trace_id)])
            self.assertEqual(get_request_id(), promoter, "the promoter's id is back")
        finally:
            reset_request_id(token)

    def test_a_launch_from_beat_with_no_id_uses_the_items_trace(self):
        item, fake = self.item(uuid4()), _FakeTask()
        self.assertIsNone(get_request_id())
        launch_processing_task(fake, item)
        self.assertEqual(fake.sent_under, [str(item.trace_id)])
        self.assertIsNone(get_request_id())

    def test_an_old_row_with_no_trace_keeps_the_current_id(self):
        item, fake = self.item(None), _FakeTask()
        token = set_request_id(str(uuid4()))
        try:
            current = get_request_id()
            launch_processing_task(fake, item)
            self.assertEqual(fake.sent_under, [current])
        finally:
            reset_request_id(token)


class SweepAndBackstopTests(TestCase):
    """F3, F4 and the backstop's event."""

    def setUp(self):
        self.wallet = funded_wallet("ref.sweep@example.com", 500)
        self.job = make_job(
            self.wallet, "BATCH_GRADING", total_items=2, status="RUNNING"
        )

    def held_item(self, **over):
        item = make_item(self.job, trace_id=uuid4(), **over)
        holds().reserve(self.wallet, 80, self.job, item=item)
        return fresh(item)

    def test_the_sweep_records_under_the_items_trace_and_stores_the_text(self):
        started = timezone.now() - holds().item_sweep_window() - timedelta(minutes=1)
        item = self.held_item(started_at=started)
        self.assertEqual(holds().sweep_stale_holds()["items_swept"], 1)
        item = fresh(item)
        self.assertEqual(item.reason_code, "PROVIDER_FAILURE")
        self.assertEqual(item.error, PROVIDER_TEXT)
        swept = events(item.trace_id, "CREDIT_HOLD_SWEPT")
        self.assertEqual(len(swept), 1)
        self.assertEqual(swept[0].metadata.get("reason_label"), "stale")
        super_admin_finds(self, item.trace_id, "CREDIT_HOLD_SWEPT")

    def test_the_backstop_records_a_failure_under_the_items_trace(self):
        from billing import batch_queue

        item = self.held_item()
        self.assertTrue(
            batch_queue._backstop_item(self.job, item.pk, "PROVIDER_FAILURE")
        )
        item = fresh(item)
        self.assertEqual(item.status, BackgroundTaskStatus.FAILURE)
        self.assertEqual(item.error, PROVIDER_TEXT)
        swept = events(item.trace_id, "CREDIT_HOLD_SWEPT")
        self.assertEqual(len(swept), 1)
        event = swept[0]
        self.assertEqual(event.outcome, "FAILURE")
        self.assertEqual(event.reason_code, "PROVIDER_FAILURE")
        self.assertEqual(event.error_class, "PROVIDER")
        self.assertEqual(event.metadata.get("reason_label"), "backstop")
        self.assertEqual(event.metadata.get("item_id"), str(item.pk))
        super_admin_finds(self, item.trace_id, "CREDIT_HOLD_SWEPT")


def _run(task, *args, **kwargs):
    """Run a Celery task in this process, whatever its final raise."""
    try:
        return task.apply(args=args, kwargs=kwargs)
    except Exception:  # noqa: BLE001 - eager propagation, if it is on
        return None


class BackgroundFailureEventTests(TestCase):
    """The background failures that wrote no event now write one, outcome
    FAILURE, under the item's stored trace."""

    def setUp(self):
        self.teacher, self.student, _, self.assignment = _classroom("ref-bg", RICH)

    def tracked(self, task_type, **over):
        fields = {
            "requested_by": self.teacher,
            "task_type": task_type,
            "assignment": self.assignment,
            "celery_task_id": str(uuid4()),
            "trace_id": uuid4(),
        }
        fields.update(over)
        return BackgroundProcessingTask.objects.create(**fields)

    def assert_failure_event(self, task, action, reason_code, error_class):
        task.refresh_from_db()
        self.assertEqual(task.status, BackgroundTaskStatus.FAILURE)
        found = events(task.trace_id, action)
        self.assertEqual(len(found), 1, [e.action for e in found])
        event = found[0]
        self.assertEqual(event.outcome, "FAILURE")
        self.assertEqual(event.reason_code, reason_code)
        self.assertEqual(event.error_class, error_class)
        self.assertEqual(event.actor_id, task.requested_by_id)
        super_admin_finds(self, task.trace_id, action)
        return event

    def test_an_answer_upload_that_fails_records_submission_upload(self):
        from assignments import tasks

        task = self.tracked(BackgroundTaskType.ANSWER_EXTRACTION)
        with (
            patch.object(tasks, "is_kept", return_value=False),
            patch.object(
                tasks.AssignmentProcessingService,
                "rebuild_uploaded_file",
                return_value=SimpleNamespace(name="a.png"),
            ),
            patch.object(
                tasks.AssignmentProcessingService,
                "prepare_ai_content",
                return_value="content",
            ),
            patch.object(tasks, "ensure_batch_has_credits"),
            patch.object(
                tasks, "upload_answers_engine", side_effect=provider_failure()
            ),
        ):
            _run(
                tasks.upload_answers_engine_async,
                str(self.assignment.id),
                {"name": "a.png"},
                "prompt",
                str(self.teacher.id),
                processing_task_id=str(task.id),
            )
        event = self.assert_failure_event(
            task, "SUBMISSION_UPLOAD", "PROVIDER_FAILURE", "PROVIDER"
        )
        self.assertEqual(event.metadata.get("assignment_id"), str(self.assignment.id))

    def test_an_answer_edit_that_fails_records_submission_upload(self):
        from assignments import tasks

        submission = StudentSubmission.objects.create(
            assignment=self.assignment,
            student=self.student,
            answers=[{"question_number": 1, "answer_html": "An answer."}],
        )
        task = self.tracked(BackgroundTaskType.ANSWER_EXTRACTION, submission=submission)
        with patch.object(
            tasks, "update_submission_from_raw_text", side_effect=provider_failure()
        ):
            _run(
                tasks.extract_answer_background_task,
                str(submission.id),
                "edited text",
                str(self.teacher.id),
                processing_task_id=str(task.id),
            )
        event = self.assert_failure_event(
            task, "SUBMISSION_UPLOAD", "PROVIDER_FAILURE", "PROVIDER"
        )
        self.assertEqual(event.target_id, submission.id)

    def test_a_typed_create_that_fails_records_assignment_create(self):
        from assignments import tasks

        task = self.tracked(BackgroundTaskType.ASSIGNMENT_EXTRACTION)
        with (
            patch.object(tasks.pending, "load", return_value=self.assignment),
            patch.object(
                tasks.AssignmentProcessingService,
                "update_assignment_from_extraction",
                side_effect=AssignmentExtractionFailedError(),
            ),
        ):
            _run(
                tasks.extract_assignment_background_task,
                str(self.teacher.id),
                str(self.assignment.id),
                "typed text",
                processing_task_id=str(task.id),
            )
        event = self.assert_failure_event(
            task, "ASSIGNMENT_CREATE", "ASSIGNMENT_EXTRACTION_FAILED", "PROVIDER"
        )
        self.assertEqual(event.target_id, self.assignment.id)

    def test_an_update_that_fails_records_assignment_update(self):
        from assignments import tasks

        task = self.tracked(BackgroundTaskType.ASSIGNMENT_EXTRACTION)
        with patch.object(
            tasks.AssignmentProcessingService,
            "update_assignment_from_extraction",
            side_effect=provider_failure(),
        ):
            _run(
                tasks.update_assignment_background_task,
                str(self.teacher.id),
                str(self.assignment.id),
                "new text",
                processing_task_id=str(task.id),
            )
        self.assert_failure_event(
            task, "ASSIGNMENT_UPDATE", "PROVIDER_FAILURE", "PROVIDER"
        )

    def test_an_uncoded_fault_records_a_system_failure_with_no_code(self):
        from assignments import tasks

        task = self.tracked(BackgroundTaskType.ASSIGNMENT_EXTRACTION)
        with patch.object(
            tasks.AssignmentProcessingService,
            "update_assignment_from_extraction",
            side_effect=RuntimeError("boom"),
        ):
            _run(
                tasks.update_assignment_background_task,
                str(self.teacher.id),
                str(self.assignment.id),
                "new text",
                processing_task_id=str(task.id),
            )
        event = self.assert_failure_event(task, "ASSIGNMENT_UPDATE", None, "SYSTEM")
        self.assertNotIn("boom", str(event.metadata))


class AssistantReasonCodeTests(APITestCase):
    """The assistant's 502 event names ASSISTANT_ANSWER_FAILED, under the
    reference its body gives."""

    def setUp(self):
        cache.clear()
        self.teacher = ai_ready_teacher("ref.assistant@example.com", 100_000)

    def test_the_event_carries_the_code_and_the_reference(self):
        from ai_processor.exceptions import AssistantNoAnswerError
        from dashboard import views

        self.client.force_authenticate(user=self.teacher)
        with patch.object(
            views.ai_processor,
            "custom_ai_prompt_retry",
            side_effect=AssistantNoAnswerError(),
        ):
            response = self.client.post(
                reverse("teacher-admin-custom-ai-prompt"),
                {"prompt": "How is it going?"},
                format="json",
            )
        self.assertEqual(response.status_code, 502, response.content[:300])
        body = response.json()["error"]["field_errors"]
        reference = body["reference"]
        self.assertTrue(reference)
        found = list(AuditEvent.objects.filter(trace_id=uuid.UUID(reference)))
        self.assertTrue(found)
        self.assertIn("ASSISTANT_ANSWER_FAILED", [e.reason_code for e in found])
