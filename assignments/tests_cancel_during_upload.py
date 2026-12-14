"""A cancel that arrives while an upload is still being read (owner GO,
2026-12-13): nothing is made or charged for that file, its credits come back,
and the other files of its batch are not touched.

Only the provider call and the Celery dispatch are replaced. Holds on.
"""

from contextlib import contextmanager
from unittest.mock import patch

from django.utils import timezone

from assignments.models import Assignment
from assignments.tests_late_upload_cancel import _Base
from assignments.tests_upload_batch_billing import GOOD_FILES, TOKENS, ai_response
from billing import holds
from billing.models import AIJob, CreditWallet
from students.exceptions import TaskCancelledError
from students.models import BackgroundProcessingTask
from students.task_tracking import TASK_STOPPED_MESSAGE, mark_processing_task_failure


class CancelBeforeTheNextCallTests(_Base):
    """The whole cancel commits just before the worker's next call sets its
    credits aside."""

    holds_on = True

    @contextmanager
    def before_the_first_credit_check(self, act):
        real, fired = holds.ensure_call_fits, []

        def wrapped(*args, **kwargs):
            if not fired:
                fired.append(act())
            return real(*args, **kwargs)

        with patch.object(holds, "ensure_call_fits", wrapped):
            yield
        self.assertTrue(fired)

    def assert_stopped(self, row):
        row.refresh_from_db()
        self.assertEqual((row.status, row.hold_state), ("CANCELLED", "RETURNED"))
        self.assertIsNone(row.assignment_id)

    def test_one_file_gives_its_credits_back(self):
        (row,) = self.send("a.png")
        with self.before_the_first_credit_check(lambda: self.cancel(row)):
            self.assertIsInstance(self.work(), TaskCancelledError)
        self.assert_stopped(row)
        self.assertEqual(self.results(row), [("CANCELLED", None)])
        self.assertEqual(self.provider.calls, [])
        self.assertFalse(Assignment.objects.exists())
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assert_charged()

    def test_the_other_files_are_saved_and_charged(self):
        rows = self.send("a.png", "c.png", "d.png")
        with self.before_the_first_credit_check(lambda: self.cancel(rows[0])):
            self.assertIsInstance(self.work(0), TaskCancelledError)
        self.assertIsNone(self.work(1))
        self.assertIsNone(self.work(2))
        self.assert_stopped(rows[0])
        for row in rows[1:]:
            row.refresh_from_db()
            self.assertEqual((row.status, row.hold_state), ("SUCCESS", "RETURNED"))
        self.assertEqual(
            [status for status, _ in self.results(rows[0])],
            ["CANCELLED", "SUCCESS", "SUCCESS"],
        )
        self.assertEqual(Assignment.objects.count(), 2)
        job = AIJob.objects.get(wallet__user=self.teacher)
        self.assertEqual((job.completed_items, job.failed_items), (2, 1))
        self.assert_charged(TOKENS[GOOD_FILES["c.png"]], TOKENS[GOOD_FILES["d.png"]])


class SavedAfterItWasMarkedFailedTests(_Base):
    """A status check can mark an upload failed while its worker is still
    running. Once the worker saves the assignment, the upload finished."""

    def marked_failed_while_it_runs(self, row):
        def provider(width):
            mark_processing_task_failure(
                row.id,
                ConnectionError("the worker is gone"),
                fallback_message=TASK_STOPPED_MESSAGE,
            )
            row.refresh_from_db()
            self.assertEqual(row.status, "FAILURE")
            BackgroundProcessingTask.objects.filter(pk=row.pk).update(
                reason_code="PROVIDER_FAILURE", dismissed_at=timezone.now()
            )
            return ai_response(TOKENS[width])

        return provider

    def test_it_ends_as_finished(self):
        (row,) = self.send("a.png")
        width = GOOD_FILES["a.png"]
        self.provider.behaviour[width] = self.marked_failed_while_it_runs(row)
        self.assertIsNone(self.work())
        self.assert_kept(row)  # SUCCESS, no error, charged once
        self.assertEqual((row.reason_code, row.dismissed_at), ("", None))
        self.assert_counts(row, completed=1, failed=0)

    def test_the_rest_of_its_batch_is_counted_right(self):
        first, second = self.send("a.png", "c.png")
        width = GOOD_FILES["a.png"]
        self.provider.behaviour[width] = self.marked_failed_while_it_runs(first)
        self.assertIsNone(self.work(0))
        self.assert_counts(first, completed=1, failed=0, status="RESERVED")
        self.assertIsNone(self.work(1))
        self.assertEqual([status for status, _ in self.results(first)], ["SUCCESS"] * 2)
        self.assert_charged(TOKENS[width], TOKENS[GOOD_FILES["c.png"]])
        self.assert_counts(second, completed=2, failed=0)

    def test_a_cancelled_upload_never_becomes_finished(self):
        (row,) = self.send("a.png")

        def provider(width):
            self.cancel(row)
            return ai_response(TOKENS[width])

        self.provider.behaviour[GOOD_FILES["a.png"]] = provider
        self.assertIsInstance(self.work(), TaskCancelledError)
        row.refresh_from_db()
        self.assertEqual(row.status, "CANCELLED")
        self.assertFalse(Assignment.objects.exists())
        # The teacher pays for the call (owner, 2026-12-13).
        self.assert_charged(TOKENS[GOOD_FILES["a.png"]])
        self.assert_counts(row, completed=0, failed=1)

    def assert_counts(self, row, *, completed, failed, status="SETTLED"):
        if not self.holds_on:
            return
        row.refresh_from_db()
        job = row.job
        self.assertEqual((job.completed_items, job.failed_items), (completed, failed))
        self.assertEqual(job.status, status)
        self.assertEqual(holds.check_invariants(job.wallet), [])


class SavedAfterItWasMarkedFailedWithHoldsTests(SavedAfterItWasMarkedFailedTests):
    holds_on = True
