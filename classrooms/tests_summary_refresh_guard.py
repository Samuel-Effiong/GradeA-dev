"""One AI student summary at a time (owner, 2026-12-29).

GET courses/{id}/student-summary started a new paid AI task on every call,
and the dashboard kept showing the refresh button
(`ai_student_summary_out_of_date`) until the job saved, so a teacher could
click several times and pay several times. Now:

1. A request finds the caller's own summary task for the same student and
   course that is still waiting or running and younger than the run limit:
   nothing is started or charged, and the reply is today's (TaskInfo) with
   that task's id. Check and create are one step under a row lock on the
   enrollment.
2. While such a task runs, the API's out-of-date flags read false (the
   dashboard row and the stored-summary reply). Nothing is stored: when it
   ends, the flag is worked out as before, so a failure shows it again. The
   daily job still reads the real flag.
3. `ai_student_summary_refresh_in_progress` (dashboard rows) and
   `summary_refresh_in_progress` (stored-summary reply) say so.
"""

import importlib
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from AutoGrader.testing.concurrency import run_concurrently
from billing.models import CreditBucket, CreditBucketType, CreditWallet
from classrooms import summary_refresh
from classrooms.models import Course, EnrollmentStatusType, StudentCourse
from classrooms.summary_freshness import summary_out_of_date
from classrooms.tests_summary_out_of_date import SummaryOutOfDateBase
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    StudentSubmission,
)
from users.models import CustomUser, UserTypes

# Not built yet when the expectations are committed (red first).
summary_guard = importlib.import_module("classrooms.summary_guard")

RUNNING = (BackgroundTaskStatus.PENDING, BackgroundTaskStatus.STARTED)
ENDED = (
    BackgroundTaskStatus.SUCCESS,
    BackgroundTaskStatus.FAILURE,
    BackgroundTaskStatus.CANCELLED,
)


def fake_dispatch():
    """classrooms.views.student_summary_async with no broker: apply_async
    answers with the id it was given, as Celery does."""
    task = MagicMock()
    task.apply_async.side_effect = lambda *a, task_id=None, **k: SimpleNamespace(
        id=task_id
    )
    task.delay.side_effect = AssertionError("dispatched without a task id")
    return task


def summary_task(teacher, student, course, *, state, minutes_old=0):
    """A STUDENT_SUMMARY tracking row as the route writes it."""
    row = BackgroundProcessingTask.objects.create(
        requested_by=teacher,
        task_type=BackgroundTaskType.STUDENT_SUMMARY,
        status=state,
        celery_task_id=str(uuid.uuid4()),
        meta={"student_id": str(student.pk), "course_id": str(course.pk)},
    )
    if minutes_old:
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes_old)
        )
    return row


class GuardBase(SummaryOutOfDateBase):
    """A stored summary that is out of date: a grade landed after it."""

    def setUp(self):
        super().setUp()
        self.course = self.assignment.course
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            graded_at=timezone.now() + timedelta(minutes=5)
        )
        cache.clear()
        self.dispatch = fake_dispatch()
        patcher = patch("classrooms.views.student_summary_async", self.dispatch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, *, refresh=True, student=None):
        self.client.force_authenticate(self.teacher)
        params = {"student_id": str((student or self.student).pk)}
        if refresh:
            params["refresh"] = "true"
        response = self.client.get(
            reverse("course-student-summary", kwargs={"pk": self.course.pk}), params
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def summary_tasks(self):
        return BackgroundProcessingTask.objects.filter(
            task_type=BackgroundTaskType.STUDENT_SUMMARY
        )

    def running(self, *, state=BackgroundTaskStatus.STARTED, minutes_old=0, by=None):
        return summary_task(
            by or self.teacher,
            self.student,
            self.course,
            state=state,
            minutes_old=minutes_old,
        )

    def other_teacher(self):
        return CustomUser.objects.create_user(
            email="other-summary-teacher@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            is_active=True,
        )


class TheGuard(GuardBase):
    def test_a_second_refresh_gets_the_first_tasks_id_and_starts_nothing(self):
        first = self.ask()
        second = self.ask()

        self.assertEqual(self.summary_tasks().count(), 1)
        self.assertEqual(self.dispatch.apply_async.call_count, 1)
        task = self.summary_tasks().get()
        self.assertEqual(str(first["task_id"]), task.celery_task_id)
        self.assertEqual(str(second["task_id"]), task.celery_task_id)
        # Today's reply shape, word for word.
        self.assertEqual(set(second), {"file_name", "task_id"})
        self.assertEqual(second["file_name"], first["file_name"])

    def test_the_first_summary_is_guarded_too(self):
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary=None, ai_summary_generated_at=None
        )
        first = self.ask(refresh=False)
        second = self.ask(refresh=False)

        self.assertEqual(self.summary_tasks().count(), 1)
        self.assertEqual(self.dispatch.apply_async.call_count, 1)
        self.assertEqual(first["task_id"], second["task_id"])

    def test_a_task_that_ended_no_longer_blocks(self):
        for state in ENDED:
            with self.subTest(state=state):
                self.summary_tasks().delete()
                self.dispatch.reset_mock()
                ended = self.running(state=state)

                reply = self.ask()

                self.assertEqual(self.dispatch.apply_async.call_count, 1)
                self.assertEqual(self.summary_tasks().count(), 2)
                self.assertNotEqual(str(reply["task_id"]), ended.celery_task_id)

    def test_a_task_past_the_run_limit_no_longer_blocks(self):
        limit_minutes = summary_guard.run_limit().total_seconds() / 60
        stuck = self.running(minutes_old=int(limit_minutes) + 1)

        reply = self.ask()

        self.assertEqual(self.dispatch.apply_async.call_count, 1)
        self.assertNotEqual(str(reply["task_id"]), stuck.celery_task_id)

    def test_a_waiting_task_blocks_like_a_running_one(self):
        waiting = self.running(state=BackgroundTaskStatus.PENDING, minutes_old=5)

        reply = self.ask()

        self.dispatch.apply_async.assert_not_called()
        self.assertEqual(str(reply["task_id"]), waiting.celery_task_id)

    def test_another_students_task_does_not_block(self):
        other = CustomUser.objects.create_user(
            email="other-summary-student@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.STUDENT,
            is_active=True,
        )
        StudentCourse.objects.create(course=self.course, student=other)
        summary_task(
            self.teacher, other, self.course, state=BackgroundTaskStatus.STARTED
        )

        self.ask()

        self.assertEqual(self.dispatch.apply_async.call_count, 1)

    def test_only_the_callers_own_task_is_reused(self):
        """The poller serves a task to its owner only, so another teacher's
        task id would be useless to the caller (users.views.TaskViewSet)."""
        self.running(by=self.other_teacher())

        reply = self.ask()

        self.assertEqual(self.dispatch.apply_async.call_count, 1)
        mine = self.summary_tasks().get(requested_by=self.teacher)
        self.assertEqual(str(reply["task_id"]), mine.celery_task_id)

    def test_the_run_limit_follows_the_ai_call_timeout(self):
        tries = 3  # the SDK's max_retries=2 (ai_processor/services.py)
        one_call = settings.AI_PROVIDER_TIMEOUT_SECONDS + 10
        self.assertEqual(
            summary_guard.run_limit(),
            timedelta(seconds=tries * one_call) + summary_guard.RUN_LIMIT_MARGIN,
        )


class TheFlagWhileARefreshRuns(GuardBase):
    def stored_reply(self):
        data = self.ask(refresh=False)
        self.assertIs(data["cached"], True)
        return data["summary_out_of_date"], data["summary_refresh_in_progress"]

    def dashboard(self):
        self.client.force_authenticate(self.teacher)
        response = self.client.get(
            f"/api/v1/teacher-admin/dashboard/students/{self.course.pk}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (row,) = [
            row
            for row in response.data["results"]
            if str(row["student_id"]) == str(self.student.pk)
        ]
        return (
            row["ai_student_summary_out_of_date"],
            row["ai_student_summary_refresh_in_progress"],
        )

    def test_no_refresh_running_reads_as_today(self):
        self.assertEqual(self.stored_reply(), (True, False))
        self.assertEqual(self.dashboard(), (True, False))

    def test_a_running_refresh_reads_false_and_in_progress(self):
        for state in RUNNING:
            with self.subTest(state=state):
                self.summary_tasks().delete()
                self.running(state=state)
                self.assertEqual(self.stored_reply(), (False, True))
                self.assertEqual(self.dashboard(), (False, True))

    def test_a_failed_refresh_shows_the_button_again(self):
        task = self.running()
        self.assertEqual(self.dashboard(), (False, True))  # cached during the run

        BackgroundProcessingTask.objects.filter(pk=task.pk).update(
            status=BackgroundTaskStatus.FAILURE
        )

        self.assertEqual(self.dashboard(), (True, False))
        self.assertEqual(self.stored_reply(), (True, False))

    def test_a_refresh_started_after_a_cached_read_shows_at_once(self):
        self.assertEqual(self.dashboard(), (True, False))  # now cached

        self.ask()

        self.assertEqual(self.dashboard(), (False, True))

    def test_a_refresh_past_the_run_limit_reads_as_today(self):
        limit_minutes = summary_guard.run_limit().total_seconds() / 60
        self.running(minutes_old=int(limit_minutes) + 1)
        self.assertEqual(self.dashboard(), (True, False))
        self.assertEqual(self.stored_reply(), (True, False))

    def test_another_teachers_task_does_not_change_the_callers_flag(self):
        self.running(by=self.other_teacher())
        self.assertEqual(self.dashboard(), (True, False))
        self.assertEqual(self.stored_reply(), (True, False))

    def test_the_daily_job_still_sees_the_real_flag(self):
        self.running()
        self.assertIs(summary_out_of_date(self.enrollment_now()), True)

    def test_the_overview_reads_running_tasks_in_one_query(self):
        def queries():
            cache.clear()
            with CaptureQueriesContext(connection) as captured:
                self.dashboard()
            return len(captured)

        few = queries()
        for n in range(4):
            student = CustomUser.objects.create_user(
                email=f"extra-summary-student-{n}@example.com",
                password="password123",  # pragma: allowlist secret
                user_type=UserTypes.STUDENT,
                is_active=True,
            )
            StudentCourse.objects.create(course=self.course, student=student)
            summary_task(
                self.teacher, student, self.course, state=BackgroundTaskStatus.STARTED
            )
        self.running()
        self.assertEqual(queries(), few)

    def test_a_cached_overview_adds_one_query_at_most(self):
        cache.clear()
        self.dashboard()  # now cached
        with CaptureQueriesContext(connection) as captured:
            self.dashboard()
        task_reads = [
            q
            for q in captured.captured_queries
            if BackgroundProcessingTask._meta.db_table in q["sql"]
        ]
        self.assertEqual(len(task_reads), 1)


class TheDailyJob(GuardBase):
    """The daily refresh runs the summary with no tracking row; it now
    leaves an enrollment alone while the teacher's own refresh runs."""

    def setUp(self):
        super().setUp()
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary_generated_at=timezone.now() - timedelta(hours=48),
            enrollment_status=EnrollmentStatusType.ENROLLED,
        )
        access = patch(
            "classrooms.summary_refresh.can_user_access_ai", return_value=(True, "")
        )
        access.start()
        self.addCleanup(access.stop)

    def test_it_skips_while_the_teachers_refresh_runs(self):
        self.running()
        with patch("classrooms.tasks.ai_processor.generate_student_summary") as ai:
            outcome = summary_refresh.refresh_one(str(self.enrollment.pk))
        self.assertEqual(outcome, "skipped")
        ai.assert_not_called()

    def test_it_runs_once_the_refresh_has_ended(self):
        self.running(state=BackgroundTaskStatus.FAILURE)
        with patch(
            "classrooms.tasks.ai_processor.generate_student_summary",
            return_value="NEW AI SUMMARY",
        ) as ai:
            outcome = summary_refresh.refresh_one(str(self.enrollment.pk))
        self.assertEqual(outcome, "refreshed")
        ai.assert_called_once()


class TwoRequestsAtOnce(TransactionTestCase):
    """Real threads on real Postgres (tags/tests_concurrency.py pattern)."""

    ROUNDS = 20
    CALLERS = 2

    def setUp(self):
        self.teacher = CustomUser.objects.create_user(
            email="race-summary-teacher@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            is_active=True,
        )
        self.student = CustomUser.objects.create_user(
            email="race-summary-student@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.STUDENT,
            is_active=True,
        )
        self.course = Course.objects.create(name="Race 101", teacher=self.teacher)
        StudentCourse.objects.create(course=self.course, student=self.student)
        wallet, _ = CreditWallet.objects.get_or_create(user=self.teacher)
        CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=100_000,
            used_credits=0,
            expires_at=timezone.now() + timedelta(days=30),
        )
        self.url = reverse("course-student-summary", kwargs={"pk": self.course.pk})

    def test_two_requests_at_the_same_instant_start_one_task(self):
        dispatch = fake_dispatch()
        with patch("classrooms.views.student_summary_async", dispatch):
            for round_number in range(self.ROUNDS):
                BackgroundProcessingTask.objects.all().delete()
                dispatch.reset_mock()

                def worker(i):
                    client = APIClient()
                    client.force_authenticate(self.teacher)
                    response = client.get(
                        self.url,
                        {"student_id": str(self.student.pk), "refresh": "true"},
                    )
                    return response.status_code, str(response.data["task_id"])

                results, errors = run_concurrently(worker, self.CALLERS, test=self)
                self.assertEqual(errors, [], f"round {round_number}")
                self.assertEqual(
                    BackgroundProcessingTask.objects.count(), 1, f"round {round_number}"
                )
                task = BackgroundProcessingTask.objects.get()
                self.assertEqual(
                    results,
                    [(status.HTTP_200_OK, task.celery_task_id)] * self.CALLERS,
                    f"round {round_number}",
                )
                self.assertEqual(
                    dispatch.apply_async.call_count, 1, f"round {round_number}"
                )
