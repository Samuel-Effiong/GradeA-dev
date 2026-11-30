"""D10 (owner 2026-11-30, option A): every Beat job is watched, and the
overage price detector runs on a schedule.

Before: `billing.tasks.reconcile_overage_prices` (the daily quoted-vs-charged
overage price detector) was never scheduled, and 12 CELERY_BEAT_SCHEDULE
entries had no BEAT_HEALTH_EXPECTATIONS entry, so check_beat_health could not
notice them stop. The watchdog's own entry (check-beat-health) is watched
from the web process instead (AutoGrader.health), so it is the one exception.
"""

from datetime import timedelta
from typing import Any

from celery.schedules import crontab
from django.conf import settings
from django.test import SimpleTestCase

from AutoGrader.beat_locks import declared_lock
from AutoGrader.tests_beat_locks import schedule_gap_seconds, task_named

WATCHDOG = "check-beat-health"
OVERAGE_ENTRY = "reconcile-overage-prices-daily"
OVERAGE_TASK = "billing.tasks.reconcile_overage_prices"

#: The 13 entries this change adds to the watchdog.
ADDED = {
    "sweep-stale-credit-holds",
    "promote-queued-batch-jobs",
    "expire-queued-batch-jobs",
    "sweep-credit-requests",
    "check-credit-hold-invariants-daily",
    "check-credit-estimate-drift-monthly",
    "purge-kept-uploads-hourly",
    "purge-upload-quotes",
    "requeue-stuck-quote-measures",
    "reconcile-subscription-prices-daily",
    "reconcile-beta-tallies",
    "recalculate-conversion-probabilities",
    OVERAGE_ENTRY,
}


class WatchdogCoversEveryBeatJobTests(SimpleTestCase):
    def test_every_beat_entry_but_the_watchdog_itself_is_watched(self):
        unwatched = sorted(
            set(settings.CELERY_BEAT_SCHEDULE)
            - set(settings.BEAT_HEALTH_EXPECTATIONS)
            - {WATCHDOG}
        )
        self.assertEqual(
            unwatched,
            [],
            "add a BEAT_HEALTH_EXPECTATIONS entry (interval, alert threshold)",
        )

    def test_the_watchdog_names_only_scheduled_entries(self):
        self.assertEqual(
            set(settings.BEAT_HEALTH_EXPECTATIONS) - set(settings.CELERY_BEAT_SCHEDULE),
            set(),
        )

    def test_the_added_entries_are_all_watched(self):
        self.assertLessEqual(ADDED, set(settings.BEAT_HEALTH_EXPECTATIONS))

    def test_each_added_expectation_matches_its_schedule(self):
        for name in sorted(ADDED):
            interval, threshold = settings.BEAT_HEALTH_EXPECTATIONS[name]
            schedule = settings.CELERY_BEAT_SCHEDULE[name]["schedule"]
            with self.subTest(name):
                self.assertGreaterEqual(
                    interval.total_seconds(), schedule_gap_seconds(schedule)
                )
                self.assertGreater(threshold, interval)

    def test_the_monthly_job_is_given_a_monthly_window(self):
        interval, threshold = settings.BEAT_HEALTH_EXPECTATIONS[
            "check-credit-estimate-drift-monthly"
        ]
        self.assertGreaterEqual(interval, timedelta(days=31))
        self.assertGreater(threshold, timedelta(days=31))


class OveragePriceDetectorIsScheduledTests(SimpleTestCase):
    def test_it_is_in_the_beat_schedule_once_a_day(self):
        entry = settings.CELERY_BEAT_SCHEDULE[OVERAGE_ENTRY]
        self.assertEqual(entry["task"], OVERAGE_TASK)
        self.assertIsInstance(entry["schedule"], crontab)
        self.assertEqual(schedule_gap_seconds(entry["schedule"]), 24 * 3600)

    def test_it_runs_one_at_a_time_under_the_beat_lock(self):
        lock = declared_lock(task_named(OVERAGE_TASK))
        self.assertIsNotNone(lock)
        assert lock is not None  # for mypy
        self.assertEqual(lock.name, OVERAGE_TASK)

    def test_it_does_not_share_a_slot_with_the_nightly_price_sweep(self):
        overage: Any = settings.CELERY_BEAT_SCHEDULE[OVERAGE_ENTRY]["schedule"]
        nightly: Any = settings.CELERY_BEAT_SCHEDULE["reconcile-stripe-prices-nightly"][
            "schedule"
        ]
        self.assertNotEqual(
            (overage.hour, overage.minute), (nightly.hour, nightly.minute)
        )
