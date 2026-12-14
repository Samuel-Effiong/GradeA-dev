"""A cancel or a retry takes the billing locks in the same order as the
worker: the wallet, then the job, then the task row (owner GO, 2026-12-13).

The cancel took the task row first. Against a worker that held the wallet and
wanted the row, Postgres stopped one of them: the teacher got an error, or a
graded paper was never charged. Two real connections; each case is run twice,
so that either side could be the one Postgres stops.
"""

import sys
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest import TestCase
from unittest.mock import patch

from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from assignments import tasks
from assignments.models import Assignment
from assignments.tests_late_upload_cancel import _Base as UploadBase
from assignments.tests_upload_batch_billing import GOOD_FILES, TOKENS
from assignments.tests_upload_batch_billing import ai_response as upload_response
from assignments.tests_upload_batch_billing import charges, upload_file
from billing import holds
from billing.models import CreditWallet
from billing.testing.holds import ai_response, real_billed_call
from billing.tests.test_batch_queue import BatchBase
from students import item_retry
from students.exceptions import TaskCancelledError
from students.models import BackgroundProcessingTask, StudentSubmission

#: Postgres looks for a deadlock after one second: the side that has waited
#: that long when the circle closes is the one it stops.
SHORT, LONG = 0.3, 1.6
ACTUAL = 900


def provider_down(width):
    raise ConnectionError("provider unreachable")


def in_a_thread(work, out):
    def run():
        try:
            out.append(work())
        except Exception as exc:  # asserted by the test
            out.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


class AtTheLocks:
    """The worker holds the wallet and is about to lock the rows inside `at`:
    `act` starts on another connection, and the worker goes on `delay`
    seconds later."""

    def __init__(self, at, delay, act):
        self.at, self.delay, self.act = at, delay, act
        self.answers: list = []
        self.thread = None

    def __enter__(self):
        real, worker = holds._lock_rows, threading.get_ident()

        def lock(job, item):
            if (
                self.thread is None
                and threading.get_ident() == worker
                and sys._getframe(1).f_code.co_name == self.at
            ):
                self.thread = in_a_thread(self.act, self.answers)
                time.sleep(self.delay)
            return real(job, item)

        self.patch = patch.object(holds, "_lock_rows", lock)
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        self.wait()

    def wait(self):
        if self.thread is not None:
            self.thread.join(30)


def cancel(user, row):
    celery_id = BackgroundProcessingTask.objects.get(pk=row.pk).celery_task_id
    client = APIClient(raise_request_exception=False)
    client.force_authenticate(user=user)
    return client.post(reverse("task-cancel", kwargs={"task_id": celery_id}))


if TYPE_CHECKING:
    _Mixin = TestCase
else:
    _Mixin = object


class _Checks(_Mixin):
    def assert_answered(self, at):
        (answer,) = at.answers
        self.assertEqual(getattr(answer, "status_code", answer), 200)

    def assert_books(self, user, charged):
        self.assertEqual(charges(user)[0], charged)
        wallet = CreditWallet.objects.get(user=user)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assertEqual(holds.check_invariants(wallet), [])


class CancelAgainstGradingTests(_Checks, BatchBase):
    def grade(self, at, delay):
        from ai_processor.services import AIProcessor, ai_processor

        self.classroom(10_000_000, 1, ai_ready=True, tag=f"{at[:6]}{int(delay * 10)}")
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
        self.messages.clear()
        self.dispatch()
        (row,) = self.rows()
        locks = AtTheLocks(at, delay, lambda: cancel(self.teacher, row))

        def graded(*args, **kwargs):
            real_billed_call(self.teacher)
            from students.task_tracking import ensure_task_not_cancelled

            ensure_task_not_cancelled(row.pk)
            return {
                "grading_summary": {
                    "total_score": 8,
                    "max_total_points": 10,
                    "percentage": 80.0,
                },
                "grading_confidence": 90,
                "question_evaluations": [],
            }

        def provider(*args, **kwargs):
            locks.wait()
            return ai_response(ACTUAL)

        args, kwargs = self.messages[0]
        with (
            patch.object(
                type(ai_processor), "extract_grade_with_retry", side_effect=graded
            ),
            patch.object(AIProcessor, "_AIProcessor__ai_model", side_effect=provider),
            patch("students.task_tracking.celery_app.control.revoke"),
            patch("students.services._formatted_grade_task"),
            patch("students.services.student_summary_async"),
            locks,
        ):
            tasks.grade_engine_async.apply(args=args, kwargs=kwargs)
        row.refresh_from_db()
        self.assert_answered(locks)
        self.assertEqual(row.hold_state, "RETURNED")
        return row

    def at_the_charge(self, delay):
        # The paper is graded and saved by now, so it is charged, once.
        row = self.grade("settle", delay)
        self.assertEqual(row.status, "SUCCESS")
        self.assertIsNotNone(row.submission.graded_at)
        self.assertEqual(row.submission.score, 8)
        self.assert_books(self.teacher, [ACTUAL])

    def test_a_cancel_at_the_charge_leaves_one_charge(self):
        self.at_the_charge(SHORT)

    def test_a_cancel_at_the_charge_leaves_one_charge_after_a_long_wait(self):
        self.at_the_charge(LONG)

    def at_the_credit_check(self, delay):
        row = self.grade("ensure_call_fits", delay)
        self.assertEqual(row.status, "CANCELLED")
        self.assertIsNone(row.submission.graded_at)
        # The call that was starting is paid for (owner, 2026-12-13).
        self.assert_books(self.teacher, [ACTUAL])

    def test_a_cancel_at_the_credit_check_charges_that_call(self):
        self.at_the_credit_check(SHORT)

    def test_a_cancel_at_the_credit_check_charges_that_call_after_a_long_wait(self):
        self.at_the_credit_check(LONG)


class CancelAgainstUploadTests(_Checks, UploadBase):
    holds_on = True

    def at_the_credit_check(self, delay):
        (row,) = self.send("a.png")
        locks = AtTheLocks("ensure_call_fits", delay, lambda: cancel(self.teacher, row))

        def provider(width):
            locks.wait()
            return upload_response(TOKENS[width])

        self.provider.behaviour[GOOD_FILES["a.png"]] = provider
        with locks:
            error = self.work()
        self.assert_answered(locks)
        self.assertIsInstance(error, TaskCancelledError)
        row.refresh_from_db()
        self.assertEqual((row.status, row.hold_state), ("CANCELLED", "RETURNED"))
        self.assertEqual(self.results(row), [("CANCELLED", None)])
        self.assertFalse(Assignment.objects.exists())
        self.assert_books(self.teacher, [TOKENS[GOOD_FILES["a.png"]]])

    def test_a_cancel_at_the_credit_check_stops_the_upload(self):
        self.at_the_credit_check(SHORT)

    def test_a_cancel_at_the_credit_check_stops_the_upload_after_a_long_wait(self):
        self.at_the_credit_check(LONG)


class CancelAgainstAnswerUploadTests(_Checks, BatchBase):
    """The answers are saved, and the worker is about to charge for them."""

    def at_the_charge(self, delay):
        from ai_processor.services import AIProcessor, ai_processor

        self.classroom(10_000_000, 1, ai_ready=True, tag=f"answers{int(delay * 10)}")
        launched = []

        def apply_async(args=(), kwargs=None, task_id=None, **options):
            launched.append((args, kwargs))
            return SimpleNamespace(id=task_id or "celery-answers")

        task = tasks.upload_answers_engine_async
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        with (
            patch("assignments.upload_door._estimate_for", return_value=5_000),
            patch.object(task, "apply_async", apply_async),
            patch.object(
                task, "delay", lambda *args, **kwargs: apply_async(args, kwargs)
            ),
        ):
            response = client.post(
                reverse(
                    "student-submission-batch-upload",
                    kwargs={"assignment_id": self.assignment.pk},
                ),
                {"answers": [upload_file("a.png")]},
                format="multipart",
            )
        self.assertEqual(response.status_code, 202, response.content[:300])
        row = BackgroundProcessingTask.objects.get(task_type="batch_answer_upload")
        self.assertEqual(row.hold_state, "HELD")

        def read(*args, **kwargs):
            real_billed_call(self.teacher)
            return {
                "student_name": "S 0",
                "answers": [{"question_number": 1, "answer_html": "READ"}],
                "extraction_confidence": 90,
            }

        locks = AtTheLocks("settle", delay, lambda: cancel(self.teacher, row))
        args, kwargs = launched[0]
        with (
            patch.object(
                type(ai_processor), "extract_answer_with_retry", side_effect=read
            ),
            patch.object(
                AIProcessor,
                "_AIProcessor__ai_model",
                side_effect=lambda *a, **k: ai_response(ACTUAL),
            ),
            patch("students.task_tracking.celery_app.control.revoke"),
            locks,
        ):
            task.apply(args=args, kwargs=kwargs)
        self.assert_answered(locks)
        row.refresh_from_db()
        self.assertEqual(row.hold_state, "RETURNED")
        paper = StudentSubmission.objects.get(assignment=self.assignment)
        self.assertEqual(paper.answers[0]["answer_html"], "READ")
        # Saved, so charged, once.
        self.assert_books(self.teacher, [ACTUAL])

    def test_a_cancel_at_the_charge_leaves_one_charge(self):
        self.at_the_charge(SHORT)

    def test_a_cancel_at_the_charge_leaves_one_charge_after_a_long_wait(self):
        self.at_the_charge(LONG)


class CancelWhoseJobChangedTests(_Checks, UploadBase):
    holds_on = True

    def test_a_cancel_locks_the_job_the_file_is_in_now(self):
        """The cancel read the row before a retry moved it to a new job."""
        (row,) = self.send("a.png")
        read_before = BackgroundProcessingTask.objects.get(pk=row.pk)
        read_before.job_id = None
        from billing import batch_queue
        from students.task_tracking import cancel_processing_task

        with patch.object(
            batch_queue,
            "lock_wallet_before_item",
            wraps=batch_queue.lock_wallet_before_item,
        ) as lock:
            done = cancel_processing_task(read_before)
        self.assertEqual(
            [call.args[0] for call in lock.call_args_list], [None, done.job_id]
        )
        self.assertEqual((done.status, done.job_id), ("CANCELLED", row.job_id))
        self.revoke.assert_called_once()
        self.assert_books(self.teacher, [])


class RetryAgainstTheLastFileTests(_Checks, UploadBase):
    """A failed file is retried while the last running file of the same batch
    settles and closes their job."""

    holds_on = True

    def retried(self, delay):
        failed, last = self.send("a.png", "c.png")
        self.provider.behaviour[GOOD_FILES["a.png"]] = provider_down
        self.work(0)
        failed.refresh_from_db()
        self.assertEqual((failed.status, failed.hold_state), ("FAILURE", "RETURNED"))

        real: Any = vars(item_retry)["_claim"]
        done: list = []
        threads = []

        def claim(*args):
            real(*args)
            threads.append(in_a_thread(lambda: self.work(1), done))
            time.sleep(delay)

        with (
            patch.object(item_retry, "refusal_for", return_value=None),
            patch.object(item_retry, "_kept_estimate", return_value=5_000),
            patch.object(item_retry, "_claim", claim),
            patch.object(item_retry, "_relaunch_upload"),
        ):
            item_retry.retry_item(failed, self.teacher)
        threads[0].join(30)
        self.assertEqual(done, [None])
        last.refresh_from_db()
        failed.refresh_from_db()
        self.assertEqual((last.status, last.hold_state), ("SUCCESS", "RETURNED"))
        self.assertEqual((failed.status, failed.hold_state), ("PENDING", "HELD"))
        self.assertEqual(charges(self.teacher)[0], [TOKENS[GOOD_FILES["c.png"]]])
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 5_000)
        self.assertEqual(holds.check_invariants(wallet), [])

    def test_both_go_through(self):
        self.retried(SHORT)

    def test_both_go_through_after_a_long_wait(self):
        self.retried(LONG)


del BatchBase, UploadBase
