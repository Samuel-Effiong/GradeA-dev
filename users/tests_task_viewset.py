import uuid
from unittest.mock import patch

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from assignments.models import Assignment
from classrooms.models import Course
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    BatchUploadSession,
)
from users.models import CustomUser, UserTypes


class TaskViewSetTest(APITestCase):
    def setUp(self):
        self.teacher = CustomUser.objects.create_user(
            email="tasks-teacher@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            first_name="Task",
            last_name="Teacher",
        )
        self.other_teacher = CustomUser.objects.create_user(
            email="other-tasks-teacher@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            first_name="Other",
            last_name="Teacher",
        )
        self.client.force_authenticate(user=self.teacher)
        self.course = Course.objects.create(
            name="Task Cleanup 101",
            teacher=self.teacher,
            description="A course for task cleanup tests.",
        )

    # cancel_processing_task revokes a task no worker has started, exactly
    # once and without killing anything, through app.control.revoke;
    # AsyncResult.revoke (which is that same call) is no longer invoked as
    # well, so its mock must stay untouched (section 7 pass, R-8).
    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_endpoint_marks_tracked_task_cancelled(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.PENDING,
            file_name="assignment-1.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        mock_async_revoke.assert_not_called()
        mock_control_revoke.assert_called_once_with(task_id)

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_endpoint_reports_true_status_for_already_succeeded_task(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            status=BackgroundTaskStatus.SUCCESS,
            file_name="submission.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "completed")
        self.assertNotEqual(response.data["status"], "cancelled")
        self.assertIn("already finished", response.data["message"])

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.SUCCESS)
        mock_async_revoke.assert_not_called()
        mock_control_revoke.assert_not_called()

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_endpoint_reports_true_status_for_already_failed_task(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            status=BackgroundTaskStatus.FAILURE,
            file_name="submission.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "failed")
        self.assertNotEqual(response.data["status"], "cancelled")
        self.assertIn("already finished", response.data["message"])

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.FAILURE)
        mock_async_revoke.assert_not_called()
        mock_control_revoke.assert_not_called()

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_endpoint_reports_true_status_for_already_cancelled_task(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            status=BackgroundTaskStatus.CANCELLED,
            file_name="submission.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "cancelled")
        self.assertIn("already finished", response.data["message"])

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        mock_async_revoke.assert_not_called()
        mock_control_revoke.assert_not_called()

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_endpoint_reports_cancelled_for_pending_task(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            status=BackgroundTaskStatus.PENDING,
            file_name="submission.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "cancelled")
        self.assertEqual(
            response.data["message"],
            "Background task cancellation requested successfully.",
        )

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        mock_async_revoke.assert_not_called()
        mock_control_revoke.assert_called_once()

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_endpoint_reports_cancelled_for_started_task(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            status=BackgroundTaskStatus.STARTED,
            file_name="submission.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "cancelled")
        self.assertEqual(
            response.data["message"],
            "Background task cancellation requested successfully.",
        )

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        mock_async_revoke.assert_not_called()
        # A started task is left to finish its AI call (owner, 2026-12-13).
        mock_control_revoke.assert_not_called()

    def test_task_status_returns_cancelled_for_tracked_cancelled_task(self):
        task_id = str(uuid.uuid4())
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            status=BackgroundTaskStatus.CANCELLED,
            file_name="submission.pdf",
        )

        url = reverse("task-task-status", kwargs={"task_id": task_id})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "cancelled")

    def test_session_results_uses_tracked_processing_tasks(self):
        session = BatchUploadSession.objects.create(
            teacher=self.teacher,
            task_type="assignment",
            total_files=3,
        )
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=str(uuid.uuid4()),
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.SUCCESS,
            file_name="assignment-a.pdf",
        )
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=str(uuid.uuid4()),
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.CANCELLED,
            file_name="assignment-b.pdf",
        )
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=str(uuid.uuid4()),
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.STARTED,
            file_name="assignment-c.pdf",
        )

        url = reverse("task-session-results", kwargs={"session_id": session.id})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["success_count"], 1)
        self.assertEqual(response.data["failure_count"], 0)
        self.assertEqual(response.data["cancelled_count"], 1)
        self.assertEqual(response.data["pending_count"], 1)
        self.assertFalse(response.data["is_complete"])

    def test_cancel_endpoint_rejects_task_owned_by_another_user(self):
        task_id = str(uuid.uuid4())
        BackgroundProcessingTask.objects.create(
            requested_by=self.other_teacher,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.PENDING,
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_session_cancels_only_remaining_tasks(
        self, mock_async_revoke, mock_control_revoke
    ):
        session = BatchUploadSession.objects.create(
            teacher=self.teacher,
            task_type="assignment",
            total_files=4,
        )
        pending_task_id = str(uuid.uuid4())
        started_task_id = str(uuid.uuid4())
        cancelled_task_id = str(uuid.uuid4())
        success_task_id = str(uuid.uuid4())

        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=pending_task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.PENDING,
            file_name="pending.pdf",
        )
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=started_task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.STARTED,
            file_name="started.pdf",
        )
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=cancelled_task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.CANCELLED,
            file_name="cancelled.pdf",
        )
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            celery_task_id=success_task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.SUCCESS,
            file_name="success.pdf",
        )

        url = reverse("task-cancel-session", kwargs={"session_id": session.id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["cancelled_count"], 2)

        remaining_statuses = {
            task.file_name: task.status
            for task in BackgroundProcessingTask.objects.filter(batch_session=session)
        }
        self.assertEqual(
            remaining_statuses["pending.pdf"], BackgroundTaskStatus.CANCELLED
        )
        self.assertEqual(
            remaining_statuses["started.pdf"], BackgroundTaskStatus.CANCELLED
        )
        self.assertEqual(
            remaining_statuses["cancelled.pdf"], BackgroundTaskStatus.CANCELLED
        )
        self.assertEqual(
            remaining_statuses["success.pdf"], BackgroundTaskStatus.SUCCESS
        )

        self.assertEqual(mock_async_revoke.call_count, 0)
        # Only the one no worker had started.
        self.assertEqual(mock_control_revoke.call_count, 1)

    def test_cancel_session_rejects_other_users_session(self):
        session = BatchUploadSession.objects.create(
            teacher=self.other_teacher,
            task_type="assignment",
            total_files=1,
        )

        url = reverse("task-cancel-session", kwargs={"session_id": session.id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_assignment_extraction_deletes_placeholder_assignment(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        assignment = Assignment.objects.create(
            course=self.course,
            title="Ghost assignment",
            raw_input="Unprocessed uploaded text",
        )
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            assignment=assignment,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
            status=BackgroundTaskStatus.STARTED,
            file_name="manual-assignment.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Assignment.objects.filter(id=assignment.id).exists())

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        self.assertIsNone(processing_task.assignment_id)
        self.assertTrue(processing_task.meta["cancelled_assignment_deleted"])
        self.assertEqual(
            processing_task.meta["deleted_assignment_id"], str(assignment.id)
        )
        mock_async_revoke.assert_not_called()
        # A started task is left to finish its AI call (owner, 2026-12-13).
        mock_control_revoke.assert_not_called()

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_assignment_reextraction_keeps_existing_assignment(
        self, mock_async_revoke, mock_control_revoke
    ):
        task_id = str(uuid.uuid4())
        assignment = Assignment.objects.create(
            course=self.course,
            title="Existing assignment",
            questions=[{"question_number": 1, "question_text": "Keep me"}],
        )
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            assignment=assignment,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.ASSIGNMENT_REEXTRACTION,
            status=BackgroundTaskStatus.STARTED,
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(Assignment.objects.filter(id=assignment.id).exists())

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        self.assertEqual(processing_task.assignment_id, assignment.id)
        mock_async_revoke.assert_not_called()
        # A started task is left to finish its AI call (owner, 2026-12-13).
        mock_control_revoke.assert_not_called()

    @patch("students.task_tracking.celery_app.control.revoke")
    @patch("students.task_tracking.AsyncResult.revoke")
    def test_cancel_batch_assignment_upload_keeps_the_saved_assignment(
        self, mock_async_revoke, mock_control_revoke
    ):
        session = BatchUploadSession.objects.create(
            teacher=self.teacher,
            course=self.course,
            task_type="assignment",
            total_files=1,
        )
        task_id = str(uuid.uuid4())
        assignment = Assignment.objects.create(
            course=self.course,
            title="Uploaded assignment artifact",
            questions=[{"question_number": 1, "question_text": "Keep me"}],
        )
        processing_task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            batch_session=session,
            assignment=assignment,
            celery_task_id=task_id,
            task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
            status=BackgroundTaskStatus.STARTED,
            file_name="uploaded-assignment.pdf",
        )

        url = reverse("task-cancel", kwargs={"task_id": task_id})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Owner, 2026-12-13: a saved upload is the teacher's, however it ended.
        self.assertTrue(Assignment.objects.filter(id=assignment.id).exists())

        processing_task.refresh_from_db()
        self.assertEqual(processing_task.status, BackgroundTaskStatus.CANCELLED)
        self.assertEqual(processing_task.assignment_id, assignment.id)
        mock_async_revoke.assert_not_called()
        # A started task is left to finish its AI call (owner, 2026-12-13).
        mock_control_revoke.assert_not_called()
