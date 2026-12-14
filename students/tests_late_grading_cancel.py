"""Once a paper's grade is saved, a cancel is too late (owner, 2026-12-13): the
grade and its charge stay, and the task and the batch result end as SUCCESS. A
cancel before the save still stops the paper.

The worker saved the grade and marked its task SUCCESS later. A cancel in
between left a graded, charged paper whose task said CANCELLED. Now the grade,
the task's SUCCESS and the batch result are one transaction.

Only the provider, the Celery messages and the follow-up tasks are replaced.
Run with holds on and off.
"""

import threading
import time
from contextlib import contextmanager
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from ai_processor.services import AIProcessor, ai_processor
from assignments import tasks
from assignments.models import Assignment
from assignments.tests_upload_batch_billing import charges
from audit.models import AuditEvent
from billing.holds import Unit, check_invariants, sweep_stale_holds
from billing.models import CreditWallet
from billing.testing.holds import ai_response, real_billed_call
from billing.tests.test_batch_queue import BatchBase
from students import services
from students.models import (
    BackgroundProcessingTask,
    BatchUploadSession,
    StudentSubmission,
)
from students.task_tracking import TASK_STOPPED_MESSAGE, mark_processing_task_failure

ACTUAL = 900
FINISHED = "This task had already finished before the cancellation request reached it"


class WorkerKilled(BaseException):
    """The worker process ends here: no handler of the task runs."""


class _Grading(BatchBase):
    holds_on = True

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(BILLING_HOLDS_ENABLED=self.holds_on))
        self.revoke = self.enterContext(
            patch("students.task_tracking.celery_app.control.revoke")
        )
        self.enterContext(patch("students.services._formatted_grade_task"))
        self.enterContext(patch("students.services.student_summary_async"))
        self.during_the_call = lambda: None
        self.calls = 0

        def provider(*args, **kwargs):
            self.calls += 1
            self.during_the_call()
            return ai_response(ACTUAL)

        def graded(*args, **kwargs):
            real_billed_call(self.teacher)
            return {
                "grading_summary": {
                    "total_score": 8,
                    "max_total_points": 10,
                    "percentage": 80.0,
                },
                "grading_confidence": 90,
                "question_evaluations": [],
            }

        self.enterContext(
            patch.object(AIProcessor, "_AIProcessor__ai_model", side_effect=provider)
        )
        self.enterContext(
            patch.object(
                type(ai_processor), "extract_grade_with_retry", side_effect=graded
            )
        )

    # -- the routes, the worker and the cancel -------------------------------

    def papers(self, count):
        self.classroom(10_000_000, count, ai_ready=True)
        Assignment.objects.filter(pk=self.assignment.pk).update(
            questions=[
                {
                    "question_number": 1,
                    "question_text": "Q1?",
                    "points": 10,
                    "model_answer": "4",
                }
            ]
        )
        StudentSubmission.objects.filter(assignment=self.assignment).update(
            answers=[{"question_number": 1, "answer_html": "x"}]
        )
        self.assignment.refresh_from_db()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def batch(self, count=1, **kwargs):
        self.papers(count)
        self.dispatch(**kwargs)
        return self.tracked()

    def tracked(self):
        return list(
            BackgroundProcessingTask.objects.filter(
                submission__assignment=self.assignment
            ).order_by("item_index", "created_at")
        )

    def single(self):
        """The teacher's own "grade this paper"."""
        response = self.client.post(
            reverse(
                "student-submission-grade-async",
                kwargs={"pk": self.assignment.submissions.get().pk},
            )
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return self.tracked()[-1]

    def work(self, message=-1):
        """Deliver the message. Returns the error the task ended with."""
        args, kwargs = self.messages[message]
        result = tasks.grade_engine_async.apply(args=args, kwargs=kwargs)
        return result.result if isinstance(result.result, Exception) else None

    def cancel(self, row):
        celery_id = BackgroundProcessingTask.objects.get(pk=row.pk).celery_task_id
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        response = client.post(reverse("task-cancel", kwargs={"task_id": celery_id}))
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()["data"]

    @contextmanager
    def after_the_save(self, act):
        """Run `act` once the paper's grade is saved and billed, before the
        task does anything else."""
        real = tasks.grade_engine

        def wrapped(*args, **kwargs):
            submission = real(*args, **kwargs)
            act()
            return submission

        with patch("assignments.tasks.grade_engine", wrapped):
            yield

    @contextmanager
    def before_the_charge_settles(self, act):
        real = Unit.settle_root

        def wrapped(unit):
            act()
            return real(unit)

        with patch.object(Unit, "settle_root", wrapped):
            yield

    # -- what must be true at the end ----------------------------------------

    def events(self, action):
        return AuditEvent.objects.filter(action=action)

    def results(self, row):
        session = BatchUploadSession.objects.get(id=row.batch_session_id)
        return [(r["status"], r["file_name"]) for r in session.results]

    def assert_books(self, *charged):
        self.assertEqual(charges(self.teacher)[0], sorted(charged))
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assertEqual(check_invariants(wallet), [])

    def assert_kept(self, row, *, charged=(ACTUAL,), events=1):
        row.refresh_from_db()
        paper = row.submission
        self.assertIsNotNone(paper.graded_at)
        self.assertEqual((paper.score, paper.grading_state), (8, "DONE"))
        self.assertEqual((row.status, row.error, row.reason_code), ("SUCCESS", "", ""))
        self.assertIsNotNone(row.finished_at)
        self.assertEqual(row.meta["step"], "Completed")
        self.assertEqual(row.meta["submission_id"], str(paper.pk))
        if row.batch_session_id:
            self.assertEqual(self.results(row), [("SUCCESS", row.file_name)])
        self.assert_books(*charged)
        self.assertEqual(self.events("GRADING_COMPLETED").count(), events)
        self.assertFalse(self.events("GRADING_FAILED").exists())
        self.revoke.assert_not_called()

    def assert_too_late(self, answer):
        self.assertEqual(answer["status"], "completed")
        self.assertIn(FINISHED, answer["message"])

    def late_cancel(self, row):
        answers = []
        with self.after_the_save(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work())
        self.assert_too_late(answers[0])


class LateGradingCancelTests(_Grading):
    # -- a cancel after the save ---------------------------------------------

    def test_a_batch_paper_keeps_its_grade(self):
        (row,) = self.batch()
        self.late_cancel(row)
        self.assert_kept(row)
        (event,) = self.events("GRADING_COMPLETED")
        self.assertEqual(float(event.before["score"]), 0)
        self.assertEqual(float(event.after["score"]), 8)

    def test_an_automatic_paper_keeps_its_grade(self):
        # The scheduled batch and the due-date grading send this message.
        (row,) = self.batch(only_if_ungraded=True)
        self.assertTrue(self.messages[0][1]["only_if_ungraded"])
        self.late_cancel(row)
        self.assert_kept(row)

    def test_a_single_paper_keeps_its_grade(self):
        self.papers(1)
        row = self.single()
        self.assertIsNone(row.batch_session_id)
        self.late_cancel(row)
        self.assert_kept(row)

    def test_a_regrade_of_a_released_grade_is_held_and_the_grade_untouched(self):
        self.papers(1)
        before = timezone.now()
        StudentSubmission.objects.filter(assignment=self.assignment).update(
            score=5, graded_at=before, grading_state="DONE", is_published=True
        )
        row = self.single()
        self.late_cancel(row)
        row.refresh_from_db()
        paper = row.submission
        self.assertEqual((paper.score, paper.graded_at), (5, before))
        self.assertTrue(paper.is_published)
        self.assertEqual(float(paper.pending_result["score"]), 8)
        self.assertEqual((row.status, paper.grading_state), ("SUCCESS", "DONE"))
        self.assert_books(ACTUAL)
        (event,) = self.events("GRADING_COMPLETED")
        self.assertTrue(event.metadata["held_for_approval"])
        self.revoke.assert_not_called()

    def test_a_cancel_that_waits_for_the_save_is_told_it_finished(self):
        # Two connections: the request read the row as still running, then
        # waits for the lock the save holds.
        (row,) = self.batch()
        real, answers, threads = vars(services)["_hold_if_released"], [], []

        def cancel():
            try:
                answers.append(self.cancel(row))
            finally:
                connection.close()

        def saving(submission):
            threads.append(threading.Thread(target=cancel))
            threads[0].start()
            time.sleep(0.7)
            self.assertEqual(answers, [], "the cancel didn't wait for the save")
            return real(submission)

        with patch.object(services, "_hold_if_released", saving):
            self.assertIsNone(self.work())
        threads[0].join(30)
        self.assert_too_late(answers[0])
        self.assert_kept(row)

    def test_cancelling_the_batch_late_stops_only_what_is_not_saved(self):
        first, second = self.batch(2)
        answers = []

        def cancel_session():
            response = self.client.post(
                reverse(
                    "task-cancel-session",
                    kwargs={"session_id": first.batch_session_id},
                )
            )
            answers.append(response.json()["data"]["cancelled_count"])

        with self.after_the_save(cancel_session):
            self.assertIsNone(self.work(0))
        self.assertEqual(answers, [1])
        self.assertEqual(type(self.work(1)).__name__, "TaskCancelledError")
        second.refresh_from_db()
        self.assertEqual(second.status, "CANCELLED")
        self.assertIsNone(second.submission.graded_at)
        self.revoke.reset_mock()
        self.assert_kept(first)
        self.assertEqual(self.calls, 1)

    # -- a cancel before the save --------------------------------------------

    def test_a_cancel_before_the_save_grades_nothing_and_charges_the_call(self):
        (row,) = self.batch()
        answers = []
        self.during_the_call = lambda: answers.append(self.cancel(row))
        self.assertIsNotNone(self.work())
        self.assertEqual(answers[0]["status"], "cancelled")
        row.refresh_from_db()
        self.assertEqual(row.status, "CANCELLED")
        self.assertIsNone(row.submission.graded_at)
        self.assertEqual(row.submission.grading_state, "FAILED")  # can be regraded
        self.assertEqual(self.results(row), [])
        self.assert_books(ACTUAL)  # the AI's work (owner, 2026-12-13)
        self.assertFalse(self.events("GRADING_COMPLETED").exists())

    # -- the save and the end of the task are one ----------------------------

    def test_the_result_and_the_grade_are_saved_together_or_not_at_all(self):
        (row,) = self.batch()
        real = BatchUploadSession.update_result

        def once(session, name, status, **kwargs):
            if status == "SUCCESS":
                raise ValueError("the batch result could not be saved")
            return real(session, name, status, **kwargs)

        with patch.object(BatchUploadSession, "update_result", once):
            self.assertIsInstance(self.work(), ValueError)
        row.refresh_from_db()
        self.assertEqual((row.status, row.submission.graded_at), ("FAILURE", None))
        self.assertEqual(row.submission.grading_state, "FAILED")
        self.assertEqual([status for status, _ in self.results(row)], ["FAILED"])
        self.assert_books()
        self.assertFalse(self.events("GRADING_COMPLETED").exists())

    def test_an_error_after_the_save_does_not_turn_it_into_a_failure(self):
        (row,) = self.batch()

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.after_the_save(broken):
            with self.assertLogs("assignments.tasks", "ERROR") as logs:
                self.assertIsInstance(self.work(), ValueError)
        self.assert_kept(row)
        self.assertNotIn("PRIVATE-TEXT", "".join(logs.output))

    def test_a_worker_killed_after_the_save_leaves_a_graded_paper(self):
        (row,) = self.batch()

        def killed():
            raise WorkerKilled

        with self.after_the_save(killed), self.assertRaises(WorkerKilled):
            self.work()
        self.assert_kept(row, events=0)
        # The message comes again: no second grading, result or charge.
        self.assertIsNone(self.work())
        self.assert_kept(row, events=0)
        self.assertEqual(self.calls, 1)

    def test_a_paper_marked_failed_while_it_was_graded_ends_as_finished(self):
        (row,) = self.batch()
        self.during_the_call = lambda: mark_processing_task_failure(
            row.id, None, fallback_message=TASK_STOPPED_MESSAGE
        )
        self.assertIsNone(self.work())
        self.assert_kept(row)
        if self.holds_on:
            job = row.job
            self.assertEqual(
                (job.completed_items, job.failed_items, job.status), (1, 0, "SETTLED")
            )


class LateGradingCancelWithHoldsOffTests(LateGradingCancelTests):
    holds_on = False


class LateGradingCancelAtTheChargeTests(_Grading):
    """Holds on: the grade is saved, its charge hasn't settled yet."""

    def test_a_cancel_still_settles_the_charge_once(self):
        (row,) = self.batch()
        answers = []
        with self.before_the_charge_settles(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work())
        self.assert_too_late(answers[0])
        self.assert_kept(row)

    def test_a_failed_charge_leaves_a_graded_paper(self):
        (row,) = self.batch()

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.before_the_charge_settles(broken):
            self.assertIsInstance(self.work(), ValueError)
        sweep_stale_holds(force=True)
        self.assert_kept(row, charged=())


del BatchBase
