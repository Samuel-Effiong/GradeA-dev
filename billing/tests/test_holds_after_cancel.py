"""A hold that was given back is never taken again for the same run (owner GO,
2026-12-13).

A cancel that committed just before the worker's next credit check returned the
hold and counted the item. The check then set credits aside again on the same
row, and the item was counted twice: the database refuses that, so the hold
stayed for good, and the sweep stopped at that row on every run.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from ai_processor.exceptions import ProviderFailureError
from billing.models import AIJob
from billing.testing.holds import fresh, funded_wallet, holds, make_item, make_job
from students.exceptions import TaskCancelledError
from students.models import BackgroundProcessingTask


def past_the_window():
    return timezone.now() - holds().item_sweep_window() - timedelta(minutes=5)


class _Books(TestCase):
    def setUp(self):
        self.wallet = funded_wallet("hold.returned@example.com", 1_000)

    def held(self, job, amount=50, **over):
        item = make_item(job, **over)
        self.assertTrue(holds().reserve(self.wallet, amount, job, item=item))
        return fresh(item)

    def broken(self, status="CANCELLED", **over):
        """The row the old code left: returned and counted, then held again in
        a job that has every item counted."""
        job = make_job(self.wallet, "UPLOAD", status="RESERVED")
        item = self.held(job, status=status, started_at=past_the_window(), **over)
        holds().fail_item(job, item=item)
        self.assertEqual(fresh(job).status, "FAILED")
        self.assertTrue(holds().reserve(self.wallet, 30, job, item=item))
        return job, fresh(item)

    def reserved(self):
        return fresh(self.wallet).reserved_credits


class CallCheckTests(_Books):
    def check(self, job, item, estimate=10):
        return holds().ensure_call_fits(job, estimate, item=item)

    def unchanged_by(self, job, item, error, estimate):
        before = (
            BackgroundProcessingTask.objects.filter(pk=item.pk).values().get(),
            AIJob.objects.filter(pk=job.pk).values().get(),
            self.reserved(),
        )
        with self.assertRaises(error):
            self.check(job, item, estimate)
        after = (
            BackgroundProcessingTask.objects.filter(pk=item.pk).values().get(),
            AIJob.objects.filter(pk=job.pk).values().get(),
            self.reserved(),
        )
        self.assertEqual(after, before)

    def test_a_cancelled_row_sets_nothing_aside_and_makes_no_call(self):
        job = make_job(self.wallet, "UPLOAD", status="RESERVED", total_items=2)
        item = self.held(job, status="CANCELLED")
        # Whether the hold would cover the call or not.
        for estimate in (10, 80):
            with self.subTest(estimate=estimate):
                self.unchanged_by(job, item, TaskCancelledError, estimate)

    def test_a_returned_hold_is_not_taken_again(self):
        job = make_job(self.wallet, "BATCH_GRADING", status="RUNNING", total_items=2)
        item = self.held(job, status="STARTED")
        holds().fail_item(job, item=item)
        self.assertEqual(self.reserved(), 0)
        self.unchanged_by(job, item, ProviderFailureError, 10)

        # The worker's own ending counts nothing twice.
        holds().fail_item(job, item=item)
        self.assertEqual(fresh(job).failed_items, 1)
        self.assertEqual(holds().check_invariants(self.wallet), [])

    def test_a_running_row_may_still_set_more_aside(self):
        job = make_job(self.wallet, "UPLOAD", status="RESERVED")
        item = self.held(job, status="STARTED")
        self.assertEqual(self.check(job, item, 80), 30)
        # A row that never held: its first call opens its hold.
        single = make_job(self.wallet, "SINGLE_ITEM", status="RUNNING")
        self.assertEqual(self.check(single, make_item(single), 20), 20)
        self.assertEqual(self.reserved(), 100)


class SweepTests(_Books):
    def test_a_row_already_counted_gives_its_credits_back(self):
        for status in ("CANCELLED", "FAILURE", "SUCCESS"):
            with self.subTest(status):
                job, item = self.broken(status)
                self.assertEqual(self.reserved(), 30)
                result = holds().sweep_stale_holds()
                self.assertEqual(
                    (result["items_swept"], result["credits_returned"]), (1, 30)
                )
                self.assertEqual((self.reserved(), fresh(item).status), (0, status))
                self.assertEqual(fresh(item).hold_state, "RETURNED")
                counted = fresh(job)
                self.assertEqual(
                    (counted.completed_items, counted.failed_items), (0, 1)
                )
                self.assertEqual(holds().check_invariants(self.wallet), [])

    def test_a_row_whose_place_was_counted_by_another_gives_them_back(self):
        # The last file of a batch whose cancelled file was counted twice.
        job = make_job(self.wallet, "UPLOAD", status="RESERVED", total_items=2)
        item = self.held(job, status="SUCCESS", started_at=past_the_window())
        AIJob.objects.filter(pk=job.pk).update(failed_items=2)
        self.assertEqual(holds().sweep_stale_holds()["items_swept"], 1)
        self.assertEqual((self.reserved(), fresh(item).hold_state), (0, "RETURNED"))
        self.assertEqual(fresh(job).completed_items, 0)

    def test_one_row_that_fails_does_not_stop_the_rest(self):
        items = []
        for _ in range(3):
            job = make_job(self.wallet, "BATCH_GRADING", status="RUNNING")
            items.append(self.held(job, started_at=past_the_window()))
        single = make_job(self.wallet, "SINGLE_CALL", status="RUNNING")
        holds().reserve(self.wallet, 20, single)
        AIJob.objects.filter(pk=single.pk).update(created_at=past_the_window())
        real, seen = holds()._sweep_item, []

        def first_fails(item_pk, *args, **kwargs):
            seen.append(item_pk)
            if len(seen) == 1:
                raise ValueError("PRIVATE-TEXT")
            return real(item_pk, *args, **kwargs)

        with (
            patch.object(holds(), "_sweep_item", first_fails),
            patch("billing.batch_queue.backstop_unstarted", return_value=7) as last,
            self.assertLogs("billing.holds", "ERROR") as logs,
        ):
            result = holds().sweep_stale_holds()
        self.assertEqual((result["items_swept"], result["jobs_released"]), (2, 1))
        self.assertEqual(result["items_backstopped"], 7)
        last.assert_called_once()
        self.assertEqual(self.reserved(), 50)
        text = "".join(logs.output)
        self.assertIn(str(seen[0]), text)
        self.assertIn("ValueError", text)
        self.assertNotIn("PRIVATE-TEXT", text)

    def test_a_job_that_fails_does_not_stop_the_rest(self):
        for _ in range(2):
            single = make_job(self.wallet, "SINGLE_CALL", status="RUNNING")
            holds().reserve(self.wallet, 20, single)
            AIJob.objects.filter(pk=single.pk).update(created_at=past_the_window())
        real, seen = holds().finish_job, []

        def first_fails(job, *args, **kwargs):
            seen.append(job.pk)
            if len(seen) == 1:
                raise ValueError("PRIVATE-TEXT")
            return real(job, *args, **kwargs)

        with (
            patch.object(holds(), "finish_job", first_fails),
            patch("billing.batch_queue.backstop_unstarted", side_effect=ValueError),
            self.assertLogs("billing.holds", "ERROR"),
        ):
            result = holds().sweep_stale_holds()
        self.assertEqual((result["jobs_released"], self.reserved()), (1, 20))
        self.assertEqual(result["items_backstopped"], 0)


class InvariantTests(_Books):
    def problems(self):
        return holds().check_invariants(self.wallet)

    def finished(self, status, when):
        job = make_job(self.wallet, "UPLOAD", status="RESERVED")
        return self.held(job, status=status, finished_at=when)

    def test_a_hold_left_on_a_finished_row_is_reported(self):
        for status in ("SUCCESS", "FAILURE", "CANCELLED"):
            with self.subTest(status):
                item = self.finished(status, past_the_window())
                self.assertEqual(
                    self.problems(), [f"hold_on_finished_item item={item.pk}"]
                )
                self.assertEqual(
                    holds().check_invariants(),
                    [f"hold_on_finished_item item={item.pk}"],
                )
                BackgroundProcessingTask.objects.filter(pk=item.pk).delete()

    def test_a_row_that_just_finished_is_not(self):
        # Its charge settles right after its SUCCESS.
        self.finished("SUCCESS", timezone.now())
        running = make_job(self.wallet, "UPLOAD", status="RESERVED")
        self.held(running, status="STARTED", started_at=past_the_window())
        self.assertEqual(self.problems(), [])
