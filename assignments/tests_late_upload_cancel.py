"""A cancel that arrives once an uploaded assignment is saved is too late
(owner, 2026-12-13): the assignment stays, its charge stands, and the task and
the batch result both end as SUCCESS. A cancel before the save works as before.

The worker saved the assignment and marked its task SUCCESS later. A cancel in
between deleted the assignment and left the charge. Now the save, the task's
SUCCESS and the batch result are one transaction.

Only the provider call and the Celery dispatch are replaced. Run with holds off
and on.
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

from assignments import tasks
from assignments.models import Assignment, AssignmentUploadFingerprint
from assignments.tests_upload_batch_billing import (
    COMPLETED,
    GOOD_FILES,
    TOKENS,
    BatchUploadBillingFixture,
    ai_response,
    charges,
    upload_file,
)
from billing.holds import sweep_stale_holds
from billing.models import AIJob, CreditWallet
from billing.testing.holds import assert_hold_ledger
from students.exceptions import TaskCancelledError
from students.item_retry import _claim
from students.models import BatchUploadSession
from students.task_tracking import TASK_STOPPED_MESSAGE, mark_processing_task_failure

CHARGE = TOKENS[GOOD_FILES["a.png"]]
FINISHED = "This task had already finished before the cancellation request reached it"


class WorkerKilled(BaseException):
    """The worker process ends here: no handler of the task runs."""


class _Base(BatchUploadBillingFixture):
    holds_on = False

    def setUp(self):
        super().setUp()
        self.launched = []
        revoke = patch("students.task_tracking.celery_app.control.revoke")
        self.revoke = revoke.start()
        self.addCleanup(revoke.stop)
        self.enterContext(override_settings(BILLING_HOLDS_ENABLED=self.holds_on))
        self.enterContext(
            patch("assignments.upload_door._estimate_for", return_value=5_000)
        )

    # -- the route, the worker and the cancel ------------------------------

    def send(self, *names):
        """Upload through the route; returns the tracked rows, in order."""

        def apply_async(args=(), kwargs=None, task_id=None, **options):
            self.launched.append(dict(kwargs or {}))
            return SimpleNamespace(id=task_id or f"celery-{len(self.launched)}")

        with (
            patch.object(tasks.upload_assignment_async, "apply_async", apply_async),
            patch.object(
                tasks.upload_assignment_async,
                "delay",
                lambda **kwargs: apply_async(kwargs=kwargs),
            ),
        ):
            client = APIClient()
            client.force_authenticate(user=self.teacher)
            response = client.post(
                reverse("assignment-upload-async"),
                {
                    "course": str(self.course.id),
                    "assignments": [upload_file(name) for name in names],
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 202, response.content[:300])
        session = BatchUploadSession.objects.get(id=response.data["session_id"])
        return list(session.processing_tasks.order_by("item_index"))

    def work(self, message=-1):
        """Deliver the message. Returns the error the task ended with."""
        try:
            tasks.upload_assignment_async.run(**self.launched[message])
        except (Exception, WorkerKilled) as error:
            return error
        return None

    def cancel(self, row):
        row.refresh_from_db()
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        response = client.post(
            reverse("task-cancel", kwargs={"task_id": row.celery_task_id})
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()["data"]

    @contextmanager
    def after_the_save(self, act):
        """Run `act` once the file's assignment is saved and billed, before
        the task does anything else."""
        real = tasks.upload_assignment_file

        def wrapped(*args, **kwargs):
            outcome = real(*args, **kwargs)
            act()
            return outcome

        with patch("assignments.tasks.upload_assignment_file", wrapped):
            yield

    @contextmanager
    def before_the_charge_settles(self, act):
        """Holds on only: the assignment is committed, its hold isn't settled."""
        from billing.holds import Unit

        real = Unit.settle_root

        def wrapped(unit):
            act()
            return real(unit)

        with patch.object(Unit, "settle_root", wrapped):
            yield

    # -- what must be true at the end ----------------------------------------

    def results(self, row):
        session = BatchUploadSession.objects.get(id=row.batch_session_id)
        return [(r["status"], r.get("assignment_id")) for r in session.results]

    def assert_kept(self, row, *, charged=(CHARGE,)):
        made = Assignment.objects.get()
        row.refresh_from_db()
        self.assertEqual(row.status, "SUCCESS")
        self.assertIsNotNone(row.finished_at)
        self.assertEqual(row.assignment_id, made.pk)
        self.assertEqual(row.meta["assignment_id"], str(made.pk))
        self.assertEqual(row.meta["step"], "Assignment uploaded successfully")
        self.assertEqual(row.error, "")
        self.assertEqual(self.results(row), [("SUCCESS", str(made.pk))])
        self.assert_charged(*charged)
        return made

    def assert_charged(self, *amounts):
        self.assertEqual(charges(self.teacher)[0], sorted(amounts))
        if self.holds_on:
            assert_hold_ledger(self, self.teacher, kept=list(amounts))
            self.assertFalse(
                AIJob.objects.filter(wallet__user=self.teacher)
                .exclude(status__in=("SETTLED", "FAILED"))
                .exists(),
                "a job was left open",
            )


class LateCancelTests(_Base):
    def test_a_cancel_after_the_save_keeps_the_assignment_and_the_charge(self):
        (row,) = self.send("a.png")
        answers = []
        with self.after_the_save(lambda: answers.append(self.cancel(row))):
            self.assertIsNone(self.work())
        self.assert_kept(row)
        self.assertEqual(answers[0]["status"], "completed")
        self.assertIn(FINISHED, answers[0]["message"])
        self.revoke.assert_not_called()

    def test_the_course_subject_is_still_added_and_survives_the_cancel(self):
        from tags import services
        from tags.models import AssignmentTag, TagType

        tag, _ = services.get_or_create_tag(self.teacher, TagType.SUBJECT, "Biology")
        self.course.subject_tag = tag
        self.course.save()
        with override_settings(TAGS_ENABLED=True):
            (row,) = self.send("a.png")
            with self.after_the_save(lambda: self.cancel(row)):
                self.assertIsNone(self.work())
            self.assertIsNone(self.work())  # a redelivery adds nothing
        made = self.assert_kept(row)
        link = AssignmentTag.objects.get()
        self.assertEqual((link.assignment_id, link.tag_id), (made.pk, tag.pk))

    def test_a_cancel_that_waits_for_the_save_is_told_it_finished(self):
        # Two connections: the request has read the row as still running, then
        # waits for the lock the save holds.
        (row,) = self.send("a.png")
        from assignments import file_uploads

        real, answers, threads = file_uploads._complete, [], []

        def cancel():
            try:
                answers.append(self.cancel(row))
            finally:
                connection.close()

        def complete(*args):
            real(*args)
            thread = threading.Thread(target=cancel)
            threads.append(thread)
            thread.start()
            time.sleep(0.7)
            self.assertEqual(answers, [], "the cancel didn't wait for the save")

        with patch("assignments.file_uploads._complete", complete):
            self.assertIsNone(self.work())
        threads[0].join(30)
        self.assert_kept(row)
        self.assertEqual(answers[0]["status"], "completed")
        self.assertIn(FINISHED, answers[0]["message"])
        self.revoke.assert_not_called()

    def test_cancelling_the_batch_late_stops_only_what_is_not_saved(self):
        first, second = self.send("a.png", "c.png")
        answers = []

        def cancel_session():
            client = APIClient()
            client.force_authenticate(user=self.teacher)
            answers.append(
                client.post(
                    reverse(
                        "task-cancel-session",
                        kwargs={"session_id": first.batch_session_id},
                    )
                ).data
            )

        with self.after_the_save(cancel_session):
            self.assertIsNone(self.work(0))
        self.assertEqual(answers[0]["cancelled_count"], 1)
        self.work(1)
        second.refresh_from_db()
        self.assertEqual(second.status, "CANCELLED")
        first.refresh_from_db()
        self.assertEqual(first.status, "SUCCESS")
        made = Assignment.objects.get()
        self.assertEqual(
            self.results(first), [("SUCCESS", str(made.pk)), ("CANCELLED", None)]
        )
        self.assert_charged(CHARGE)

    def test_cancelling_a_retry_never_deletes_what_the_first_run_saved(self):
        # The row was marked failed while its worker was still running (a
        # status check can do that): the worker saved, and the row kept its
        # end. The teacher retries, then cancels the retry.
        (row,) = self.send("a.png")

        def marked_failed(width):
            mark_processing_task_failure(
                row.id, None, fallback_message=TASK_STOPPED_MESSAGE
            )
            return ai_response(TOKENS[width])

        self.provider.behaviour[GOOD_FILES["a.png"]] = marked_failed
        self.assertIsNone(self.work())
        made = Assignment.objects.get()
        row.refresh_from_db()
        self.assertEqual((row.status, row.assignment_id), ("FAILURE", made.pk))
        _claim(row, self.teacher)

        self.assertEqual(self.cancel(row)["status"], "cancelled")
        self.assertIsInstance(self.work(), TaskCancelledError)

        self.assertEqual(Assignment.objects.get().pk, made.pk)
        row.refresh_from_db()
        self.assertEqual((row.status, row.assignment_id), ("CANCELLED", made.pk))
        self.assertNotIn("cancelled_assignment_deleted", row.meta)
        self.assertEqual(
            self.results(row), [("SUCCESS", str(made.pk)), ("CANCELLED", None)]
        )
        claim = AssignmentUploadFingerprint.objects.get()
        self.assertEqual((claim.status, claim.assignment_id), (COMPLETED, made.pk))
        self.assertEqual(charges(self.teacher)[0], [CHARGE])

        # The same file again: the kept assignment, at no charge.
        (again,) = self.send("a.png")
        self.assertIsNone(self.work())
        again.refresh_from_db()
        self.assertEqual(again.status, "SUCCESS")
        self.assertEqual(self.results(again), [("SUCCESS", str(made.pk))])
        self.assertEqual(self.provider.calls_for("a.png"), 1)
        self.assertEqual(charges(self.teacher)[0], [CHARGE])
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)

    def test_a_worker_killed_after_the_save_leaves_a_finished_upload(self):
        (row,) = self.send("a.png")

        def killed():
            raise WorkerKilled

        with self.after_the_save(killed):
            self.assertIsInstance(self.work(), WorkerKilled)
        self.assert_kept(row)
        # The message comes again: no second result, call or charge.
        self.assertIsNone(self.work())
        self.assert_kept(row)
        self.assertEqual(self.provider.calls_for("a.png"), 1)

    def test_an_error_after_the_save_does_not_turn_it_into_a_failure(self):
        (row,) = self.send("a.png")

        def broken():
            raise ValueError("PRIVATE-TEXT")

        with self.after_the_save(broken):
            with self.assertLogs("assignments.tasks", "ERROR") as logs:
                self.assertIsInstance(self.work(), ValueError)
        self.assert_kept(row)
        self.assertNotIn("PRIVATE-TEXT", "".join(logs.output))

    def test_the_result_and_the_assignment_are_saved_together_or_not_at_all(self):
        (row,) = self.send("a.png")
        real = BatchUploadSession.update_result

        def once(session, name, status, **kwargs):
            if status == "SUCCESS":
                raise ValueError("the batch result could not be saved")
            return real(session, name, status, **kwargs)

        with patch.object(BatchUploadSession, "update_result", once):
            self.assertIsInstance(self.work(), ValueError)
        row.refresh_from_db()
        self.assertEqual(row.status, "FAILURE")
        self.assertEqual(self.results(row), [("FAILED", None)])
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(AssignmentUploadFingerprint.objects.exists())
        self.assert_charged()

    def test_a_cancel_before_the_save_makes_nothing_and_charges_nothing(self):
        (row,) = self.send("a.png")

        def while_the_ai_works(width):
            answer = self.cancel(row)
            self.assertEqual(answer["status"], "cancelled")
            return ai_response(TOKENS[width])

        self.provider.behaviour[GOOD_FILES["a.png"]] = while_the_ai_works
        self.assertIsNotNone(self.work())
        row.refresh_from_db()
        self.assertEqual(row.status, "CANCELLED")
        self.assertEqual(self.results(row), [("CANCELLED", None)])
        self.assertFalse(Assignment.objects.exists())
        self.assert_charged()
        # The same file can be uploaded again.
        self.provider.behaviour.clear()
        (again,) = self.send("a.png")
        self.assertIsNone(self.work())
        self.assert_kept(again)

    def test_an_already_uploaded_file_is_safe_from_any_cancel(self):
        self.send("a.png")
        self.work()
        made = Assignment.objects.get()
        calls = len(self.provider.calls)

        # Seen before the answer is recorded: cancelled, and nothing is lost.
        (early,) = self.send("a.png")
        with self.after_the_save(lambda: self.cancel(early)):
            self.assertIsNotNone(self.work())
        early.refresh_from_db()
        self.assertEqual(early.status, "CANCELLED")
        self.assertEqual(self.results(early), [("CANCELLED", None)])
        self.assertEqual(Assignment.objects.get().pk, made.pk)

        # After it: finished, with the assignment that was there.
        (late,) = self.send("a.png")
        with patch(
            "assignments.tasks.mark_processing_task_success",
            side_effect=lambda *a, **k: self.cancel(late),
        ):
            self.assertIsNone(self.work())
        late.refresh_from_db()
        self.assertEqual(late.status, "SUCCESS")
        self.assertTrue(late.meta["already_uploaded"])
        self.assertEqual(self.results(late), [("SUCCESS", str(made.pk))])
        self.assertEqual(Assignment.objects.get().pk, made.pk)
        self.assertEqual(len(self.provider.calls), calls)


class LateCancelWithHoldsTests(LateCancelTests):
    holds_on = True

    def test_a_cancel_before_the_charge_settles_still_settles_it_once(self):
        (row,) = self.send("a.png")
        answers = []

        def cancel():
            answers.append(self.cancel(row))
            row.refresh_from_db()
            # Its credits stay set aside until they are charged.
            self.assertEqual((row.hold_state, row.released_credits), ("HELD", 0))

        with self.before_the_charge_settles(cancel):
            self.assertIsNone(self.work())
        self.assertEqual(answers[0]["status"], "completed")
        self.assert_kept(row)

    def test_a_worker_killed_before_the_charge_settles_gives_the_hold_back(self):
        # The assignment stays, as for a typed one: the sweep returns the
        # credits, and the batch still closes.
        (row,) = self.send("a.png")

        def killed():
            raise WorkerKilled

        with self.before_the_charge_settles(killed):
            self.assertIsInstance(self.work(), WorkerKilled)
        row.refresh_from_db()
        self.assertEqual(row.status, "SUCCESS")
        sweep_stale_holds(force=True)
        self.assertEqual(
            CreditWallet.objects.get(user=self.teacher).reserved_credits, 0
        )
        self.assert_kept(row, charged=())
