"""Once an AI lesson is saved, a cancel is too late (owner, 2026-12-13): the
lesson and its charge stay and the task ends as SUCCESS. A cancel before the
save leaves no lesson and no version, also when the AI had already answered.
What such a cancel costs is a rule of its own, not tested here. Nobody is
charged twice.

Before: with holds on, nothing looked for a cancel at the save, so a cancelled
run still made a lesson and charged it; a second delivery made a second lesson
with holds off; and an error after the save left the task at STARTED.

Only the provider and the Celery message are replaced. Run with holds on and
off.
"""

import json
import threading
import time
import uuid
from contextlib import contextmanager
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from assignments.tests_upload_batch_billing import charges
from audit.models import AuditEvent
from billing.holds import Unit, check_invariants, sweep_stale_holds
from billing.models import CreditWallet
from billing.testing.holds import ai_ready_teacher, fund
from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from lessons import generation, service
from lessons.models import Lesson, LessonVersion
from lessons.tasks import generate_lesson_async
from lessons.tests_s4_generate import TOKENS, FakeProvider, client, form, good_answer
from students.models import BackgroundProcessingTask
from students.task_tracking import TASK_STOPPED_MESSAGE, mark_processing_task_failure

FINISHED = "This task had already finished before the cancellation request reached it"


class WorkerKilled(BaseException):
    """The worker process ends here: no handler of the task runs."""


class _Lessons(TransactionTestCase):
    holds_on = True

    def setUp(self):
        self.enterContext(
            override_settings(
                LESSONS_ENABLED=True,
                DEPARTMENTS_ENABLED=True,
                BILLING_HOLDS_ENABLED=self.holds_on,
            )
        )
        self.revoke = self.enterContext(
            patch("students.task_tracking.celery_app.control.revoke")
        )
        self.teacher = ai_ready_teacher(f"lc-{uuid.uuid4().hex[:8]}@t.test", 500_000)
        self.during_the_call = lambda: None
        self.calls = 0

        def provider(*args, **kwargs):
            self.calls += 1
            self.during_the_call()
            return FakeProvider(json.dumps(good_answer()))()

        self.enterContext(
            patch(
                "ai_processor.services.AIProcessor._AIProcessor__ai_model",
                side_effect=provider,
            )
        )

    # -- the route, the worker and the cancel --------------------------------

    def start(self, **over):
        with patch.object(generate_lesson_async, "delay") as delay:
            delay.return_value.id = f"celery-{uuid.uuid4()}"
            response = client(self.teacher).post(
                reverse("lesson-generate"), form(**over), format="json"
            )
        self.assertEqual(response.status_code, 202, response.content[:300])
        return BackgroundProcessingTask.objects.latest("created_at")

    def work(self, row):
        """Deliver the message. Returns the error the task ended with."""
        result = generate_lesson_async.apply(
            kwargs={"processing_task_id": str(row.pk)}
        ).result
        return result if isinstance(result, Exception) else None

    def cancel(self, row):
        row = BackgroundProcessingTask.objects.get(pk=row.pk)
        response = client(self.teacher).post(
            reverse("task-cancel", kwargs={"task_id": row.celery_task_id})
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()["data"]

    @contextmanager
    def at_the_save(self, *, before=None, after=None):
        """`before` runs once the AI has answered, before the lesson is made;
        `after` once it is made, in the transaction that saves it."""
        real = service.create_lesson

        def create(*args, **kwargs):
            if before:
                before()
            lesson = real(*args, **kwargs)
            if after:
                after()
            return lesson

        with patch.object(service, "create_lesson", create):
            yield

    @contextmanager
    def after_the_save(self, act):
        """Run `act` once the lesson is saved and billed, before the task does
        anything else."""
        real = generation.mark_processing_task_success

        def mark(*args, **kwargs):
            act()
            return real(*args, **kwargs)

        with patch.object(generation, "mark_processing_task_success", mark):
            yield

    # -- what must be true at the end ----------------------------------------

    def assert_books(self, *charged):
        self.assertEqual(charges(self.teacher)[0], list(charged))
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assertEqual(check_invariants(wallet), [])

    def made(self):
        return AuditEvent.objects.filter(action="LESSON_CREATE").count()

    def assert_kept(self, row, *, charged=(TOKENS,)):
        lesson = Lesson.objects.get()
        self.assertEqual((LessonVersion.objects.count(), self.made()), (1, 1))
        row.refresh_from_db()
        self.assertEqual((row.status, row.error, row.reason_code), ("SUCCESS", "", ""))
        self.assertIsNotNone(row.finished_at)
        self.assertEqual(row.meta["lesson_id"], str(lesson.pk))
        self.assert_books(*charged)
        self.revoke.assert_not_called()
        return lesson

    def assert_nothing_made(self, row, status="CANCELLED"):
        """Nothing is left of the lesson. Says nothing about the charge."""
        self.assertFalse(Lesson.objects.exists())
        self.assertFalse(LessonVersion.objects.exists())
        self.assertEqual(self.made(), 0)
        row.refresh_from_db()
        self.assertEqual(row.status, status)
        self.assertNotIn("lesson_id", row.meta)
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assertEqual(check_invariants(wallet), [])

    def assert_stopped(self, row, error, answer):
        self.assertEqual(type(error).__name__, "TaskCancelledError")
        self.assertEqual(answer["status"], "cancelled")
        self.assertEqual(self.calls, 1)
        self.assert_nothing_made(row)

    def assert_too_late(self, answer):
        self.assertEqual(answer["status"], "completed")
        self.assertIn(FINISHED, answer["message"])


class LateLessonCancelTests(_Lessons):
    # -- a cancel before the save --------------------------------------------

    def test_a_cancel_while_the_ai_works_makes_no_lesson(self):
        row, answers = self.start(), []
        self.during_the_call = lambda: answers.append(self.cancel(row))
        error = self.work(row)
        self.assert_stopped(row, error, answers[0])

    def test_a_cancel_after_the_ai_answered_makes_no_lesson(self):
        row, answers = self.start(), []
        with self.at_the_save(before=lambda: answers.append(self.cancel(row))):
            error = self.work(row)
        self.assert_stopped(row, error, answers[0])

    def test_a_cancel_before_the_worker_starts_never_calls_the_ai(self):
        row = self.start()
        self.cancel(row)
        self.assertIsNotNone(self.work(row))
        self.assertEqual(self.calls, 0)
        self.assert_nothing_made(row)
        self.assert_books()

    # -- a cancel after the save ---------------------------------------------

    def test_a_cancel_after_the_save_keeps_the_lesson(self):
        row, answers = self.start(), []
        with self.after_the_save(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work(row))
        self.assert_too_late(answers[0])
        self.assert_kept(row)

    def test_a_cancel_that_waits_for_the_save_is_told_it_finished(self):
        # Two connections: the request read the row as still running, then
        # waits for the lock the save holds.
        row, answers, threads = self.start(), [], []
        real = generation.finish_saved_task

        def cancel():
            try:
                answers.append(self.cancel(row))
            finally:
                connection.close()

        def finish(*args, **kwargs):
            real(*args, **kwargs)
            threads.append(threading.Thread(target=cancel))
            threads[0].start()
            time.sleep(0.7)
            self.assertEqual(answers, [], "the cancel didn't wait for the save")

        with patch.object(generation, "finish_saved_task", finish):
            self.assertIsNone(self.work(row))
        threads[0].join(30)
        self.assert_too_late(answers[0])
        self.assert_kept(row)

    # -- a second delivery ---------------------------------------------------

    def test_a_second_delivery_makes_and_charges_nothing(self):
        row = self.start()
        self.assertIsNone(self.work(row))
        self.assertIsNone(self.work(row))
        self.assert_kept(row)
        self.assertEqual(self.calls, 1)

    def test_two_deliveries_at_once_make_and_charge_one_lesson(self):
        # The second one finishes while the first waits for the AI.
        row, errors = self.start(), []

        def deliver():
            try:
                errors.append(self.work(row))
            finally:
                connection.close()

        def second():
            # On a thread of its own, as another worker: no shared unit.
            self.during_the_call = lambda: None
            thread = threading.Thread(target=deliver)
            thread.start()
            thread.join(30)

        self.during_the_call = second
        errors.append(self.work(row))
        self.assertEqual((errors, self.calls), ([None, None], 2))
        self.assert_kept(row)

    # -- the save and the end of the task are one ----------------------------

    def test_an_error_in_the_save_leaves_nothing(self):
        row = self.start()

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.at_the_save(after=broken):
            self.assertIsInstance(self.work(row), ValueError)
        self.assert_nothing_made(row, "FAILURE")
        self.assert_books()
        self.assertNotIn("PRIVATE-TEXT", row.error)

    def test_an_error_after_the_save_is_not_a_failed_lesson(self):
        row = self.start()

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.after_the_save(broken):
            with self.assertLogs("lessons.generation", "ERROR") as logs:
                self.assertIsInstance(self.work(row), ValueError)
        self.assert_kept(row)
        self.assertNotIn("PRIVATE-TEXT", "".join(logs.output))

    def test_a_worker_killed_after_the_save_leaves_a_finished_task(self):
        row = self.start()

        def killed():
            raise WorkerKilled

        with self.after_the_save(killed), self.assertRaises(WorkerKilled):
            self.work(row)
        self.assert_kept(row)
        self.assertIsNone(self.work(row))
        self.assert_kept(row)
        self.assertEqual(self.calls, 1)

    def test_a_task_marked_failed_while_the_ai_worked_ends_as_finished(self):
        row = self.start()
        self.during_the_call = lambda: mark_processing_task_failure(
            row.pk, None, fallback_message=TASK_STOPPED_MESSAGE
        )
        self.assertIsNone(self.work(row))
        self.assert_kept(row)


class LateLessonCancelWithHoldsOffTests(LateLessonCancelTests):
    holds_on = False


class LateLessonCancelAtTheChargeTests(_Lessons):
    """Holds on: the lesson is saved, its charge hasn't settled yet."""

    @contextmanager
    def before_the_charge_settles(self, act):
        real = Unit.settle_root

        def wrapped(unit):
            act()
            return real(unit)

        with patch.object(Unit, "settle_root", wrapped):
            yield

    def test_a_cancel_still_settles_the_charge_once(self):
        row, answers = self.start(), []
        with self.before_the_charge_settles(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work(row))
        self.assert_too_late(answers[0])
        lesson = self.assert_kept(row)
        self.assertEqual((lesson.ai_job_id, row.job.status), (row.job_id, "SETTLED"))

    def test_a_failed_charge_leaves_the_lesson_and_a_finished_task(self):
        row = self.start()

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.before_the_charge_settles(broken):
            self.assertIsInstance(self.work(row), ValueError)
        sweep_stale_holds(force=True)
        self.assert_kept(row, charged=())


class LateDepartmentLessonCancelTests(_Lessons):
    """A lesson for a department follows the same rule."""

    def setUp(self):
        super().setUp()
        school, _, _, (self.teacher,) = make_school_with_license(teachers=1)
        self.department = make_department(school, "Maths")
        add_member(self.department, self.teacher)
        fund(self.teacher, 500_000)

    def test_a_cancel_in_time_and_a_late_one(self):
        answers = []
        row = self.start(department_id=str(self.department.pk))
        self.during_the_call = lambda: answers.append(self.cancel(row))
        error = self.work(row)
        self.assert_stopped(row, error, answers[0])

        self.during_the_call = lambda: None
        self.revoke.reset_mock()
        before = charges(self.teacher)[0]
        row = self.start(department_id=str(self.department.pk))
        with self.after_the_save(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work(row))
        self.assert_too_late(answers[1])
        kept = self.assert_kept(row, charged=[*before, TOKENS])
        self.assertEqual(kept.department_id, self.department.pk)
