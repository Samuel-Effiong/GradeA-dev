"""One writer per summary, whoever started it (owner, 2026-12-29).

For one student in one course at most one AI summary is written at a time:
a teacher's click, the daily refresh and the refresh after a grade all take
the same lease (classrooms/summary_writer.py, a Redis key that expires after
summary_guard.run_limit()). The automatic runs get no tracking row.

- A click while another run writes waits (a Celery retry, no worker slot,
  no hold, no charge). If that run saved a summary meanwhile, the click
  finishes with it, no AI call; if not, the click writes it itself.
- The refresh after a grade that finds a writer waits too, then writes only
  if the summary is still out of date. The daily refresh just skips.
- While any run holds the lease the API's out-of-date flags read false and
  the in-progress fields true.
- A cache fault never blocks a summary or breaks a reply: it fails open.
"""

import importlib
import logging
from datetime import timedelta
from unittest.mock import patch

from celery.exceptions import Retry
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing.models import CreditUsageLog
from classrooms import summary_guard, summary_refresh
from classrooms.models import EnrollmentStatusType, StudentCourse
from classrooms.summary_freshness import summary_out_of_date
from classrooms.tasks import student_summary_async
from classrooms.tests_summary_refresh_guard import GuardBase, summary_task
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    StudentSubmission,
)
from students.task_tracking import get_processing_task_by_id

# Not built yet when the expectations are committed (red first).
summary_writer = importlib.import_module("classrooms.summary_writer")

NEW = "NEW AI SUMMARY"
#: The keys of a finished summary task's result, as the poller shows them.
RESULT_KEYS = {
    "student_id",
    "student_name",
    "course",
    "ai_summary",
    "generated_at",
    "summary_out_of_date",
    "summary_refresh_in_progress",
}


class WriterBase(GuardBase):
    """Out of date, with the grade in the past: a summary written now is up
    to date again."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary_generated_at=now - timedelta(hours=2)
        )
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            graded_at=now - timedelta(hours=1)
        )
        cache.clear()
        self.free()
        self.addCleanup(self.free)

    # --- the lease, as another run holds it -----------------------------

    def held_by_another(self):
        self.other = summary_writer.take(self.student.pk, self.course.pk)
        self.assertIsNotNone(self.other)
        return self.other

    def free(self):
        summary_writer._redis().delete(
            summary_writer.lease_key(self.student.pk, self.course.pk)
        )

    def writing(self):
        return summary_writer.is_writing(self.student.pk, self.course.pk)

    # --- running the task -----------------------------------------------

    def click_row(self, **meta):
        row = summary_task(
            self.teacher, self.student, self.course, state=BackgroundTaskStatus.PENDING
        )
        row.meta = {
            **row.meta,
            "step": "Queued for student summary",
            "summary_seen_at": self.seen_at(),
            **meta,
        }
        row.save(update_fields=["meta"])
        return row

    def seen_at(self):
        written = self.enrollment_now().ai_summary_generated_at
        return written.isoformat() if written else None

    def attempt(self, *, row=None, retries=0, ai=NEW, if_busy=None, during=None):
        """One attempt of student_summary_async (Celery's eager apply), its
        AI call replaced; a wait is recorded, not slept. Returns (result,
        ai_mock, waited)."""
        kwargs = {"processing_task_id": str(row.pk) if row else None}
        if if_busy:
            kwargs["if_busy"] = if_busy

        def answer(**_):
            if during:
                during()
            if isinstance(ai, Exception):
                raise ai
            return ai

        with (
            patch(
                "classrooms.tasks.ai_processor.generate_student_summary",
                side_effect=answer,
            ) as generate,
            patch("classrooms.summary_writer.wait_again", side_effect=Retry()) as wait,
        ):
            outcome = student_summary_async.apply(
                args=(str(self.student.pk), str(self.teacher.pk), str(self.course.pk)),
                kwargs=kwargs,
                retries=retries,
            )
        return outcome, generate, wait.called

    def row_now(self, row):
        return get_processing_task_by_id(row.pk)

    def stored_reply(self):
        data = self.ask(refresh=False)
        return data["summary_out_of_date"], data["summary_refresh_in_progress"]

    def dashboard(self):
        self.client.force_authenticate(self.teacher)
        response = self.client.get(
            f"/api/v1/teacher-admin/dashboard/students/{self.course.pk}"
        )
        self.assertEqual(response.status_code, 200, response.data)
        (row,) = [
            row
            for row in response.data["results"]
            if str(row["student_id"]) == str(self.student.pk)
        ]
        return (
            row["ai_student_summary_out_of_date"],
            row["ai_student_summary_refresh_in_progress"],
        )


class TheLease(WriterBase):
    def test_a_run_holds_it_while_writing_and_lets_it_go(self):
        seen = []
        _, generate, _ = self.attempt(during=lambda: seen.append(self.writing()))
        generate.assert_called_once()
        self.assertEqual(seen, [True])
        self.assertFalse(self.writing())

    def test_a_failed_run_lets_it_go(self):
        self.attempt(ai=RuntimeError("provider down"))
        self.assertFalse(self.writing())

    def test_a_cancelled_run_lets_it_go(self):
        row = self.click_row()

        def cancel():
            BackgroundProcessingTask.objects.filter(pk=row.pk).update(
                status=BackgroundTaskStatus.CANCELLED
            )

        self.attempt(row=row, during=cancel)
        self.assertEqual(self.row_now(row).status, BackgroundTaskStatus.CANCELLED)
        self.assertFalse(self.writing())

    def test_it_expires_after_the_run_limit(self):
        self.held_by_another()
        ttl_ms = summary_writer._redis().pttl(
            summary_writer.lease_key(self.student.pk, self.course.pk)
        )
        limit_ms = summary_guard.run_limit().total_seconds() * 1000
        self.assertGreater(ttl_ms, limit_ms - 5000)
        self.assertLessEqual(ttl_ms, limit_ms)

    def test_a_holder_past_its_expiry_cannot_free_the_next_holders_lease(self):
        late = self.held_by_another()
        self.free()  # its key expired
        nxt = summary_writer.take(self.student.pk, self.course.pk)
        self.assertIsNotNone(nxt)

        summary_writer.release(late)

        self.assertTrue(self.writing())
        summary_writer.release(nxt)
        self.assertFalse(self.writing())

    def test_a_second_take_fails_while_held(self):
        self.held_by_another()
        self.assertIsNone(summary_writer.take(self.student.pk, self.course.pk))


class AClickWhileAnotherRunWrites(WriterBase):
    def test_it_waits_with_no_ai_call_hold_or_charge(self):
        self.held_by_another()
        row = self.click_row()

        _, generate, waited = self.attempt(row=row)

        self.assertTrue(waited)
        generate.assert_not_called()
        now = self.row_now(row)
        # What the teacher's task shows meanwhile: unchanged from a queued one.
        self.assertEqual(now.status, BackgroundTaskStatus.PENDING)
        self.assertEqual(now.meta["step"], "Queued for student summary")
        self.assertIsNone(now.hold_state)
        self.assertFalse(CreditUsageLog.objects.exists())
        self.assertTrue(self.writing())  # the other run's lease is untouched

    def test_it_finishes_with_the_other_runs_summary(self):
        row = self.click_row()
        # The other run saved a summary while the click waited.
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary="WRITTEN BY THE DAILY RUN",
            ai_summary_generated_at=timezone.now() + timedelta(minutes=10),
        )

        _, generate, waited = self.attempt(row=row, retries=1)

        self.assertFalse(waited)
        generate.assert_not_called()
        now = self.row_now(row)
        self.assertEqual(now.status, BackgroundTaskStatus.SUCCESS)
        self.assertEqual(now.meta["ai_summary"], "WRITTEN BY THE DAILY RUN")
        self.assertIs(now.meta["summary_out_of_date"], False)
        self.assertIs(now.meta["summary_refresh_in_progress"], False)
        self.assertTrue(RESULT_KEYS <= set(now.meta))
        self.assertFalse(self.writing())

    def test_the_result_has_the_shape_of_a_normal_one(self):
        normal = self.click_row()
        self.attempt(row=normal)
        covered = self.click_row()
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary_generated_at=timezone.now() + timedelta(minutes=10)
        )
        self.attempt(row=covered, retries=1)

        self.assertEqual(
            set(self.row_now(normal).meta), set(self.row_now(covered).meta)
        )

    def test_a_grade_that_landed_mid_run_still_reads_out_of_date(self):
        row = self.click_row()
        # The other run's summary is stamped with its START; a grade landed
        # after that, while it wrote.
        started = timezone.now() + timedelta(minutes=10)
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary_generated_at=started
        )
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            graded_at=started + timedelta(minutes=1)
        )

        self.attempt(row=row, retries=1)

        self.assertIs(self.row_now(row).meta["summary_out_of_date"], True)

    def test_it_writes_itself_when_the_other_run_failed(self):
        row = self.click_row()  # nothing was saved while it waited

        _, generate, _ = self.attempt(row=row, retries=1)

        generate.assert_called_once()
        self.assertEqual(generate.call_args.kwargs["teacher"], self.teacher)
        self.assertEqual(self.row_now(row).status, BackgroundTaskStatus.SUCCESS)
        self.assertEqual(self.enrollment_now().ai_summary, NEW)

    def test_the_wait_is_capped_then_it_writes_itself(self):
        self.held_by_another()
        row = self.click_row()

        _, generate, waited = self.attempt(row=row, retries=summary_writer.max_waits())

        self.assertFalse(waited)
        generate.assert_called_once()
        self.assertEqual(self.enrollment_now().ai_summary, NEW)
        self.assertTrue(self.writing())  # never the other run's lease

    def test_the_waits_add_up_to_the_run_limit(self):
        self.assertGreaterEqual(
            summary_writer.max_waits() * summary_writer.WAIT_SECONDS,
            summary_guard.run_limit().total_seconds(),
        )
        self.assertLess(
            (summary_writer.max_waits() - 1) * summary_writer.WAIT_SECONDS,
            summary_guard.run_limit().total_seconds(),
        )

    def test_cancelling_a_waiting_click_ends_it_cleanly(self):
        self.held_by_another()
        row = self.click_row()
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            status=BackgroundTaskStatus.CANCELLED
        )

        _, generate, waited = self.attempt(row=row, retries=1)

        self.assertFalse(waited)
        generate.assert_not_called()
        self.assertEqual(self.row_now(row).status, BackgroundTaskStatus.CANCELLED)
        self.assertFalse(CreditUsageLog.objects.exists())
        self.assertTrue(self.writing())  # the other run's lease is untouched

    def test_the_route_records_the_summary_it_saw(self):
        self.ask()
        row = self.summary_tasks().get()
        self.assertEqual(row.meta["summary_seen_at"], self.seen_at())


class TheRefreshAfterAGrade(WriterBase):
    """students.services dispatches it with .delay and no tracking row."""

    def test_it_waits_while_another_run_writes(self):
        self.held_by_another()
        _, generate, waited = self.attempt()
        self.assertTrue(waited)
        generate.assert_not_called()

    def test_after_waiting_it_writes_if_still_out_of_date(self):
        _, generate, _ = self.attempt(retries=1)
        generate.assert_called_once()
        self.assertEqual(generate.call_args.kwargs["teacher"], self.teacher)
        self.assertEqual(self.enrollment_now().ai_summary, NEW)

    def test_after_waiting_it_skips_if_the_other_run_covered_it(self):
        StudentCourse.objects.filter(pk=self.enrollment.pk).update(
            ai_summary="UP TO DATE",
            ai_summary_generated_at=timezone.now() + timedelta(minutes=10),
        )
        _, generate, _ = self.attempt(retries=1)
        generate.assert_not_called()
        self.assertEqual(self.enrollment_now().ai_summary, "UP TO DATE")
        self.assertFalse(self.writing())

    def test_a_grade_landing_mid_run_is_written_by_the_follow_up(self):
        def grade_lands():
            # After the click's start stamp, before the follow-up's.
            StudentSubmission.objects.filter(pk=self.submission.pk).update(
                graded_at=timezone.now()
            )

        # A click writes; a grade lands while it does, and its follow-up
        # refresh finds the writer and waits.
        self.attempt(row=self.click_row(), during=grade_lands)
        self.assertIs(summary_out_of_date(self.enrollment_now()), True)

        _, generate, _ = self.attempt(retries=1)

        generate.assert_called_once()
        self.assertIs(summary_out_of_date(self.enrollment_now()), False)

    def test_several_waiting_follow_ups_write_once(self):
        _, first, _ = self.attempt(retries=1)
        _, second, _ = self.attempt(retries=1)
        first.assert_called_once()
        second.assert_not_called()


class TheDailyRefresh(WriterBase):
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

    def test_it_skips_while_any_run_writes(self):
        self.held_by_another()
        with patch("classrooms.tasks.ai_processor.generate_student_summary") as ai:
            outcome = summary_refresh.refresh_one(str(self.enrollment.pk))
        self.assertEqual(outcome, "skipped")
        ai.assert_not_called()
        self.assertTrue(self.writing())

    def test_it_runs_when_nobody_writes(self):
        with patch(
            "classrooms.tasks.ai_processor.generate_student_summary", return_value=NEW
        ):
            outcome = summary_refresh.refresh_one(str(self.enrollment.pk))
        self.assertEqual(outcome, "refreshed")
        self.assertFalse(self.writing())


class TheFlagsWhileAnAutomaticRunWrites(WriterBase):
    def test_they_read_false_and_in_progress_and_come_back_after(self):
        self.assertEqual(self.dashboard(), (True, False))  # now cached
        lease = self.held_by_another()

        self.assertEqual(self.dashboard(), (False, True))
        self.assertEqual(self.stored_reply(), (False, True))

        summary_writer.release(lease)

        self.assertEqual(self.dashboard(), (True, False))
        self.assertEqual(self.stored_reply(), (True, False))

    def test_the_overview_runs_no_extra_query_for_them(self):
        def queries():
            cache.clear()
            with CaptureQueriesContext(connection) as captured:
                self.dashboard()
            return len(captured)

        without = queries()
        self.held_by_another()
        self.assertEqual(queries(), without)


class ACacheFaultFailsOpen(WriterBase):
    def broken(self):
        return patch(
            "classrooms.summary_writer._redis", side_effect=ConnectionError("down")
        )

    def test_a_summary_is_still_written(self):
        with self.broken():
            _, generate, waited = self.attempt(row=self.click_row())
        self.assertFalse(waited)
        generate.assert_called_once()
        self.assertEqual(self.enrollment_now().ai_summary, NEW)

    def test_the_replies_still_answer_with_the_real_flags(self):
        with self.broken():
            self.assertEqual(self.dashboard(), (True, False))
            self.assertEqual(self.stored_reply(), (True, False))

    def test_it_is_logged_once(self):
        summary_writer._reset_fault_log()
        with (
            self.broken(),
            self.assertLogs("classrooms.summary_writer", logging.WARNING) as logs,
        ):
            summary_writer.is_writing(self.student.pk, self.course.pk)
            summary_writer.is_writing(self.student.pk, self.course.pk)
            summary_writer.take(self.student.pk, self.course.pk)
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn(str(self.student.pk), logs.output[0])
