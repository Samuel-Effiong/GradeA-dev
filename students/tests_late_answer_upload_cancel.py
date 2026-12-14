"""Once an upload's answers are saved, a cancel is too late (owner, 2026-12-13):
the answers and their charge stay, and the task and the batch result end as
SUCCESS. A cancel before the save still stops the upload, and no cancel ever
touches the answers an earlier upload left.

The worker saved the answers and marked its task SUCCESS later. A cancel in
between left saved, charged answers whose task said CANCELLED. Now the answers,
the task's SUCCESS and the batch result are one transaction.

Only the provider and the Celery messages are replaced. Run with holds on and
off.
"""

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from ai_processor.services import AIProcessor, ai_processor
from assignments import tasks
from assignments.tests_upload_batch_billing import charges, upload_file
from billing.holds import Unit, check_invariants, sweep_stale_holds
from billing.models import CreditWallet
from billing.testing.holds import ai_response, real_billed_call
from billing.tests.test_batch_queue import BatchBase
from students.item_retry import _claim
from students.models import (
    BackgroundProcessingTask,
    BatchUploadSession,
    StudentSubmission,
)
from students.task_tracking import TASK_STOPPED_MESSAGE, mark_processing_task_failure

ACTUAL = 900
FINISHED = "This task had already finished before the cancellation request reached it"
OLD = [{"question_number": 1, "answer_html": "OLD"}]


class WorkerKilled(BaseException):
    """The worker process ends here: no handler of the task runs."""


class _Uploads(BatchBase):
    holds_on = True

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(BILLING_HOLDS_ENABLED=self.holds_on))
        self.revoke = self.enterContext(
            patch("students.task_tracking.celery_app.control.revoke")
        )
        self.enterContext(
            patch("assignments.upload_door._estimate_for", return_value=5_000)
        )
        self.notify = self.enterContext(
            patch("students.services.notify_teacher_of_student_submission")
        )
        self.during_the_call = lambda: None
        self.calls = 0
        self.launched = []

        def provider(*args, **kwargs):
            self.calls += 1
            self.during_the_call()
            return ai_response(ACTUAL)

        def read(*args, **kwargs):
            # The student of the file being read: one file each, in order.
            real_billed_call(self.teacher)
            return {
                "student_name": f"S {self.reading}",
                "answers": [{"question_number": 1, "answer_html": "READ"}],
                "extraction_confidence": 90,
            }

        self.reading = 0
        self.enterContext(
            patch.object(AIProcessor, "_AIProcessor__ai_model", side_effect=provider)
        )
        self.enterContext(
            patch.object(
                type(ai_processor), "extract_answer_with_retry", side_effect=read
            )
        )

        def apply_async(args=(), kwargs=None, task_id=None, **options):
            self.launched.append((args, kwargs or {}))
            return SimpleNamespace(id=task_id or f"celery-{len(self.launched)}")

        task = tasks.upload_answers_engine_async
        self.enterContext(patch.object(task, "apply_async", apply_async))
        self.enterContext(
            patch.object(
                task, "delay", lambda *args, **kwargs: apply_async(args, kwargs)
            )
        )

    # -- the routes, the worker and the cancel -------------------------------

    def course_of(self, students, *, uploaded=False):
        """`uploaded`: each student has answers from an earlier upload."""
        self.classroom(10_000_000, students, ai_ready=True)
        papers = StudentSubmission.objects.filter(assignment=self.assignment)
        self.students = [
            paper.student for paper in papers.order_by("student__last_name")
        ]
        if uploaded:
            papers.update(answers=OLD, attempt_count=1, raw_input="OLD")
        else:
            papers.delete()

    def as_user(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def batch(self, count=1, **kwargs):
        """The teacher's batch upload, one file for each student."""
        self.course_of(count, **kwargs)
        self.owner = self.teacher
        response = self.as_user(self.teacher).post(
            reverse(
                "student-submission-batch-upload",
                kwargs={"assignment_id": self.assignment.pk},
            ),
            {"answers": [upload_file(f"{'ac'[i]}.png") for i in range(count)]},
            format="multipart",
        )
        self.assertEqual(response.status_code, 202, response.content[:300])
        return list(
            BackgroundProcessingTask.objects.filter(
                task_type="batch_answer_upload"
            ).order_by("item_index")
        )

    def single(self, **kwargs):
        """The student's own upload."""
        self.course_of(1, **kwargs)
        self.owner = self.students[0]
        response = self.as_user(self.owner).post(
            reverse(
                "student-submission-upload-async",
                kwargs={"assignment_id": self.assignment.pk},
            ),
            {"answer": upload_file("a.png")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return BackgroundProcessingTask.objects.get(task_type="answer_extraction")

    def work(self, message=-1):
        """Deliver the message. Returns the error the task ended with."""
        args, kwargs = self.launched[message]
        self.reading = message if message >= 0 else len(self.launched) - 1
        result = tasks.upload_answers_engine_async.apply(args=args, kwargs=kwargs)
        return result.result if isinstance(result.result, Exception) else None

    def cancel(self, row):
        celery_id = BackgroundProcessingTask.objects.get(pk=row.pk).celery_task_id
        response = self.as_user(self.owner).post(
            reverse("task-cancel", kwargs={"task_id": celery_id})
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()["data"]

    @contextmanager
    def after_the_save(self, act):
        """Run `act` once the answers are saved and billed, before the task
        does anything else."""
        real = tasks.upload_answers_engine

        def wrapped(*args, **kwargs):
            submission = real(*args, **kwargs)
            act()
            return submission

        with patch("assignments.tasks.upload_answers_engine", wrapped):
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

    def results(self, row):
        session = BatchUploadSession.objects.get(id=row.batch_session_id)
        return [(r["status"], r.get("submission_id")) for r in session.results]

    def assert_books(self, *charged):
        self.assertEqual(charges(self.teacher)[0], sorted(charged))
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assertEqual(check_invariants(wallet), [])

    def assert_kept(self, row, *, charged=(ACTUAL,), replaced=False, attempts=0):
        paper = StudentSubmission.objects.get(assignment=self.assignment)
        self.assertEqual(paper.answers[0]["answer_html"], "READ")
        self.assertEqual(paper.attempt_count, attempts)
        row.refresh_from_db()
        self.assertEqual((row.status, row.error, row.reason_code), ("SUCCESS", "", ""))
        self.assertIsNotNone(row.finished_at)
        self.assertEqual(row.meta["step"], "Answers extracted successfully")
        self.assertEqual(row.meta["submission_id"], str(paper.pk))
        self.assertEqual(row.meta["assignment_id"], str(self.assignment.pk))
        self.assertIs(row.meta["replaced_existing"], replaced)
        if row.batch_session_id:
            self.assertEqual(self.results(row), [("SUCCESS", str(paper.pk))])
        self.assert_books(*charged)
        self.revoke.assert_not_called()

    def assert_untouched(self):
        paper = StudentSubmission.objects.get(assignment=self.assignment)
        self.assertEqual(paper.answers, OLD)
        self.assertEqual((paper.attempt_count, paper.raw_input), (1, "OLD"))

    def assert_too_late(self, answer):
        self.assertEqual(answer["status"], "completed")
        self.assertIn(FINISHED, answer["message"])

    def late_cancel(self, row):
        answers = []
        with self.after_the_save(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work())
        self.assert_too_late(answers[0])


class LateAnswerUploadCancelTests(_Uploads):
    # -- a cancel after the save ---------------------------------------------

    def test_a_batch_file_keeps_its_answers(self):
        (row,) = self.batch()
        self.late_cancel(row)
        self.assert_kept(row)

    def test_a_students_own_upload_keeps_its_answers(self):
        row = self.single()
        self.late_cancel(row)
        self.assert_kept(row, attempts=1)
        self.notify.assert_called_once()

    def test_a_batch_file_that_replaced_answers_keeps_the_new_ones(self):
        (row,) = self.batch(uploaded=True)
        self.late_cancel(row)
        self.assert_kept(row, replaced=True, attempts=1)

    def test_a_student_who_uploads_again_keeps_the_new_answers(self):
        row = self.single(uploaded=True)
        self.late_cancel(row)
        self.assert_kept(row, replaced=True, attempts=2)

    def test_a_cancel_that_waits_for_the_save_is_told_it_finished(self):
        # Two connections: the request read the row as still running, then
        # waits for the lock the save holds.
        (row,) = self.batch()
        real, answers, threads = StudentSubmission.save, [], []

        def cancel():
            try:
                answers.append(self.cancel(row))
            finally:
                connection.close()

        def saving(submission, *args, **kwargs):
            threads.append(threading.Thread(target=cancel))
            threads[0].start()
            time.sleep(0.7)
            self.assertEqual(answers, [], "the cancel didn't wait for the save")
            return real(submission, *args, **kwargs)

        with patch.object(StudentSubmission, "save", saving):
            self.assertIsNone(self.work())
        threads[0].join(30)
        self.assert_too_late(answers[0])
        self.assert_kept(row)

    def test_cancelling_the_batch_late_stops_only_what_is_not_saved(self):
        first, second = self.batch(2)
        answers = []

        def cancel_session():
            response = self.as_user(self.teacher).post(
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
        first.refresh_from_db()
        self.assertEqual(first.status, "SUCCESS")
        paper = StudentSubmission.objects.get(assignment=self.assignment)
        self.assertEqual(
            self.results(first), [("SUCCESS", str(paper.pk)), ("CANCELLED", None)]
        )
        self.assert_books(ACTUAL)
        self.assertEqual(self.calls, 1)

    # -- a cancel before the save --------------------------------------------

    def cancel_during_the_call(self, row):
        answers = []
        self.during_the_call = lambda: answers.append(self.cancel(row))
        self.assertEqual(type(self.work()).__name__, "TaskCancelledError")
        self.assertEqual(answers[0]["status"], "cancelled")
        row.refresh_from_db()
        self.assertEqual(row.status, "CANCELLED")
        self.assert_books(ACTUAL)  # the AI's work (owner, 2026-12-13)

    def test_a_cancel_before_the_save_saves_nothing_and_charges_the_call(self):
        (row,) = self.batch()
        self.cancel_during_the_call(row)
        self.assertFalse(
            StudentSubmission.objects.filter(assignment=self.assignment).exists()
        )
        self.assertEqual(self.results(row), [("CANCELLED", None)])

    def test_a_cancel_before_the_save_leaves_the_earlier_answers(self):
        (row,) = self.batch(uploaded=True)
        self.cancel_during_the_call(row)
        self.assert_untouched()

    def test_a_student_who_cancels_in_time_keeps_the_earlier_answers(self):
        self.cancel_during_the_call(self.single(uploaded=True))
        self.assert_untouched()

    def test_cancelling_a_retry_leaves_what_the_first_run_saved(self):
        # A row from before such a save ended as SUCCESS: marked failed, with
        # its answers saved. The teacher retries, then cancels the retry.
        (row,) = self.batch()
        self.assertIsNone(self.work())
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            status="FAILURE", error=TASK_STOPPED_MESSAGE
        )
        row.refresh_from_db()
        _claim(row, self.teacher)
        self.assertEqual(self.cancel(row)["status"], "cancelled")
        self.assertEqual(type(self.work()).__name__, "TaskCancelledError")
        paper = StudentSubmission.objects.get(assignment=self.assignment)
        self.assertEqual(paper.answers[0]["answer_html"], "READ")
        self.assert_books(ACTUAL)
        self.assertEqual(self.calls, 1)

    # -- the save and the end of the task are one ----------------------------

    def test_the_result_and_the_answers_are_saved_together_or_not_at_all(self):
        (row,) = self.batch(uploaded=True)
        real = BatchUploadSession.update_result

        def once(session, name, status, **kwargs):
            if status == "SUCCESS":
                raise ValueError("the batch result could not be saved")
            return real(session, name, status, **kwargs)

        with (
            patch.object(BatchUploadSession, "update_result", once),
            patch.object(tasks.upload_answers_engine_async, "max_retries", 0),
        ):
            self.assertIsInstance(self.work(), ValueError)
        row.refresh_from_db()
        self.assertEqual(row.status, "FAILURE")
        self.assert_untouched()
        self.assertEqual(self.results(row), [("FAILED", None)])
        self.assert_books()

    def test_an_error_after_the_save_is_not_a_failure_or_a_second_reading(self):
        row = self.single()
        self.notify.side_effect = ValueError("PRIVATE-TEXT")
        with self.assertLogs("assignments.tasks", "ERROR") as logs:
            self.assertIsInstance(self.work(), ValueError)
        self.assert_kept(row, attempts=1)
        self.assertEqual(self.calls, 1)
        self.assertNotIn("PRIVATE-TEXT", "".join(logs.output))

    def test_a_worker_killed_after_the_save_leaves_a_finished_upload(self):
        row = self.single()

        def killed():
            raise WorkerKilled

        with self.after_the_save(killed), self.assertRaises(WorkerKilled):
            self.work()
        self.assert_kept(row, attempts=1)
        # The message comes again: no second reading, attempt or charge.
        self.assertIsNone(self.work())
        self.assert_kept(row, attempts=1)
        self.assertEqual(self.calls, 1)

    def test_an_upload_marked_failed_while_it_was_read_ends_as_finished(self):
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


class LateAnswerUploadCancelWithHoldsOffTests(LateAnswerUploadCancelTests):
    holds_on = False


class LateAnswerUploadCancelAtTheChargeTests(_Uploads):
    """Holds on: the answers are saved, their charge hasn't settled yet."""

    def test_a_cancel_still_settles_the_charge_once(self):
        (row,) = self.batch()
        answers = []
        with self.before_the_charge_settles(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work())
        self.assert_too_late(answers[0])
        self.assert_kept(row)

    def test_a_failed_charge_leaves_the_answers_and_reads_nothing_again(self):
        (row,) = self.batch()

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.before_the_charge_settles(broken):
            self.assertIsInstance(self.work(), ValueError)
        sweep_stale_holds(force=True)
        self.assert_kept(row, charged=())
        self.assertEqual(self.calls, 1)


del BatchBase
