"""Timing & Load headline cards (owner 2026-12-17, 1A 2A 3A; ruling B: own
endpoint).

GET beta-chart/timing-cards/?window=24h|7d|30d|60d&feature=<group>, over the
same windows as the queue-pressure chart; the default is 60d (owner
2026-12-17), the chart's stays 24h:

- grading_turnaround: grading jobs that SUCCEEDED in the window, made -> done;
  always grading (a feature filter doesn't apply).
- queue_wait: every AI job that STARTED in the window, made -> started.
- success_rate: jobs that ended in the window as SUCCESS or FAILURE; cancelled
  jobs and files parked for credits are left out.
- api_response_time: from the request timer (AutoGrader.response_times),
  through its hook; every field null when nothing was timed.

Percentiles are percentile_disc (a real job's time). A retried row whose run
began has no known queue start (rule 1a), so it is in neither time card.

    python manage.py test billing.tests.test_timing_cards
"""

from datetime import UTC, datetime, timedelta
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from rest_framework.test import APITestCase

from audit.enums import ReasonCode
from AutoGrader.testing.response_times import isolate_timings
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
)
from users.models import CustomUser, UserTypes

NOW = datetime(2026, 12, 17, 12, 30, tzinfo=UTC)
URL = "beta-chart-timing-cards"
PW = "Timing-Cards-Pw-1!"
BAD_WINDOW = {"window": ["must be one of 24h, 7d, 30d, 60d."]}
BAD_FEATURE = {
    "feature": [
        "must be one of grading, assignment_uploads, answer_uploads, feedback, "
        "student_summaries, lesson_creation."
    ]
}
EMPTY_TIMES = {"p50_seconds": None, "p95_seconds": None, "count": 0}

T = BackgroundTaskType
S = BackgroundTaskStatus


def at(hour, minute=0, day=17):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


class TimingCardsTests(APITestCase):
    made = 0

    def setUp(self):
        freezer = freeze_time(NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        cache.clear()
        # The API timer card reads Redis: only this test's own timings.
        isolate_timings(self)
        self.admin = self.person(
            UserTypes.SUPER_ADMIN, is_staff=True, is_superuser=True
        )
        self.teacher = self.person(UserTypes.TEACHER)
        self.client.force_authenticate(user=self.admin)

    def person(self, kind, **fields):
        TimingCardsTests.made += 1
        return CustomUser.objects.create_user(
            email=f"tc.{TimingCardsTests.made}@x.example",
            password=PW,
            user_type=kind,
            is_active=True,
            **fields,
        )

    def task(
        self,
        created,
        started=None,
        finished=None,
        status=S.SUCCESS,
        task_type=T.SUBMISSION_GRADING,
        updated=None,
        retry_count=0,
        reason_code="",
    ):
        row = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher, task_type=task_type, status=status
        )
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            created_at=created,
            started_at=started,
            finished_at=finished,
            updated_at=updated or finished or started or created,
            retry_count=retry_count,
            reason_code=reason_code,
        )
        return row

    def took(self, done, seconds, **fields):
        """A job made `seconds` before `done`, started halfway, finished then."""
        made = done - timedelta(seconds=seconds)
        return self.task(made, made + timedelta(seconds=seconds / 2), done, **fields)

    def waited(self, began, seconds, **fields):
        """A job made `seconds` before it started at `began`, still running."""
        fields.setdefault("status", S.STARTED)
        return self.task(began - timedelta(seconds=seconds), began, **fields)

    def cards(self, query=""):
        response = self.client.get(reverse(URL) + query)
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        return body.get("data", body)

    # --- shape ----------------------------------------------------------

    def test_an_empty_window_has_nulls_and_zero_counts(self):
        body = self.cards()
        # The default is 60d: the 60 UTC days ending today.
        self.assertEqual(body["window"], "60d")
        self.assertEqual(body["start"], "2026-10-19T00:00:00Z")
        self.assertEqual(body["end"], "2026-12-18T00:00:00Z")
        self.assertEqual(body["as_of"], "2026-12-17T12:30:00Z")
        self.assertEqual(body["filters"], {"feature": None})
        self.assertEqual(
            body["cards"],
            {
                "grading_turnaround": EMPTY_TIMES,
                "queue_wait": EMPTY_TIMES,
                "success_rate": {
                    "percent": None,
                    "success_count": 0,
                    "failure_count": 0,
                },
                "api_response_time": {
                    "p50_ms": None,
                    "p95_ms": None,
                    "count": None,
                    "measured_since": None,
                },
            },
        )

    def test_the_windows_match_the_chart(self):
        day = self.cards("?window=24h")
        self.assertEqual(
            (day["window"], day["start"], day["end"]),
            ("24h", "2026-12-16T13:00:00Z", "2026-12-17T13:00:00Z"),
        )
        week = self.cards("?window=7d")
        self.assertEqual(
            (week["start"], week["end"]),
            ("2026-12-10T13:00:00Z", "2026-12-17T13:00:00Z"),
        )
        month = self.cards("?window=30d")
        self.assertEqual(
            (month["start"], month["end"]),
            ("2026-11-18T00:00:00Z", "2026-12-18T00:00:00Z"),
        )
        sixty = self.cards("?window=60d")
        self.assertEqual(
            (sixty["window"], sixty["start"], sixty["end"]),
            ("60d", "2026-10-19T00:00:00Z", "2026-12-18T00:00:00Z"),
        )

    def test_the_default_60d_takes_jobs_older_than_30_days(self):
        self.took(at(9, day=1) - timedelta(days=30), 60)  # 1 Nov: 46 days ago
        self.took(at(9), 120)
        self.took(at(23, day=18) - timedelta(days=61), 300)  # 18 Oct: too old
        for query, count in (("", 2), ("?window=60d", 2), ("?window=30d", 1)):
            with self.subTest(query):
                card = self.cards(query)["cards"]["grading_turnaround"]
                self.assertEqual(card["count"], count)

    def test_any_other_window_or_feature_is_a_400(self):
        for query, errors in (
            ("?window=1h", BAD_WINDOW),
            ("?window=90d", BAD_WINDOW),
            ("?window=", BAD_WINDOW),
            ("?feature=uploads", BAD_FEATURE),
            ("?feature=", BAD_FEATURE),
        ):
            with self.subTest(query):
                response = self.client.get(reverse(URL) + query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"]["field_errors"], errors)

    def test_super_admins_only(self):
        self.client.force_authenticate(user=self.teacher)
        self.assertEqual(self.client.get(reverse(URL)).status_code, 403)

    # --- 1. grading turnaround ----------------------------------------------

    def test_grading_turnaround_takes_successful_grading_finished_in_the_window(self):
        self.took(at(9), 60)
        self.took(at(10), 120, task_type=T.BATCH_SUBMISSION_GRADING)
        self.took(at(11), 600)
        # Left out: failed, not grading, retried, finished before the window.
        self.took(at(9), 5000, status=S.FAILURE)
        self.took(at(9), 5000, task_type=T.LESSON_GENERATION)
        self.took(at(9), 5000, retry_count=1)
        self.took(at(12, day=16), 5000)
        card = self.cards("?window=24h")["cards"]["grading_turnaround"]
        self.assertEqual(card, {"p50_seconds": 120.0, "p95_seconds": 600.0, "count": 3})

    def test_grading_turnaround_ignores_a_feature_filter(self):
        self.took(at(9), 60)
        self.took(at(9), 90, task_type=T.LESSON_GENERATION)
        for feature in ("lesson_creation", "grading"):
            with self.subTest(feature):
                card = self.cards(f"?feature={feature}")["cards"]["grading_turnaround"]
                self.assertEqual(card["count"], 1)
                self.assertEqual(card["p50_seconds"], 60.0)

    # --- 2. queue wait ------------------------------------------------------

    def test_queue_wait_takes_every_job_started_in_the_window(self):
        self.waited(at(9), 10)
        self.waited(at(10), 20, task_type=T.LESSON_GENERATION, status=S.SUCCESS)
        self.waited(at(11), 30, task_type=T.ANSWER_EXTRACTION, status=S.FAILURE)
        self.waited(at(12), 40.5)
        # Left out: retried (no known queue start), started before the window,
        # never started.
        self.waited(at(9), 9000, retry_count=2)
        self.waited(at(12, day=16), 9000)
        self.task(at(12), status=S.PENDING)
        card = self.cards("?window=24h")["cards"]["queue_wait"]
        self.assertEqual(card, {"p50_seconds": 20.0, "p95_seconds": 40.5, "count": 4})

    def test_queue_wait_follows_the_feature_filter(self):
        self.waited(at(9), 10)
        self.waited(at(10), 20, task_type=T.LESSON_GENERATION)
        card = self.cards("?feature=lesson_creation")["cards"]["queue_wait"]
        self.assertEqual(card, {"p50_seconds": 20.0, "p95_seconds": 20.0, "count": 1})
        self.assertEqual(
            self.cards("?feature=feedback")["cards"]["queue_wait"], EMPTY_TIMES
        )

    # --- 3. success rate ----------------------------------------------------

    def test_success_rate_counts_jobs_that_ended_in_the_window(self):
        for hour in (8, 9, 10):
            self.took(at(hour), 60)
        self.took(at(10), 60, status=S.FAILURE, reason_code=ReasonCode.PROVIDER_FAILURE)
        # A failure with no finished_at ends when last written (rule 1b).
        self.task(at(11), at(11, 5), status=S.FAILURE, updated=at(11, 10))
        # Left out: cancelled, parked for credits, stopped for credits
        # mid-batch, still running, ended before the window.
        self.took(at(10), 60, status=S.CANCELLED)
        self.took(
            at(10), 60, status=S.FAILURE, reason_code=ReasonCode.INSUFFICIENT_CREDITS
        )
        self.took(
            at(10),
            60,
            status=S.FAILURE,
            reason_code=ReasonCode.INSUFFICIENT_CREDITS_MID_BATCH,
        )
        self.waited(at(12), 10)
        self.took(at(11, day=16), 60, status=S.FAILURE)
        card = self.cards("?window=24h")["cards"]["success_rate"]
        self.assertEqual(
            card, {"percent": 60.0, "success_count": 3, "failure_count": 2}
        )

    def test_success_rate_follows_the_feature_filter(self):
        self.took(at(9), 60)
        self.took(at(9), 60, task_type=T.FORMATTED_GRADE, status=S.FAILURE)
        self.took(at(10), 60, task_type=T.FORMATTED_GRADE)
        self.took(at(11), 60, task_type=T.FORMATTED_GRADE)
        card = self.cards("?feature=feedback")["cards"]["success_rate"]
        self.assertEqual(
            card, {"percent": 66.67, "success_count": 2, "failure_count": 1}
        )

    # --- 4. the API response time hook --------------------------------------

    def test_the_api_response_time_comes_from_its_hook(self):
        numbers = {
            "p50_ms": 80.0,
            "p95_ms": 310.0,
            "count": 1200,
            "measured_since": "2026-12-11T08:00:00Z",
        }
        with mock.patch(
            "billing.timing_cards.api_response_time", return_value=numbers
        ) as hook:
            body = self.cards("?window=7d")
        self.assertEqual(body["cards"]["api_response_time"], numbers)
        hook.assert_called_once_with(at(13, day=10), at(13))

    def test_the_default_asks_the_hook_for_60_days(self):
        with mock.patch(
            "billing.timing_cards.api_response_time", return_value=None
        ) as hook:
            self.cards()
        hook.assert_called_once_with(at(0, day=18) - timedelta(days=60), at(0, day=18))

    # --- cost -----------------------------------------------------------

    def test_the_query_count_does_not_grow_with_the_rows(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.cards("?window=7d&feature=grading")
            return len(queries)

        count()  # warm-up
        self.took(at(9), 60)
        few = count()
        for minute in range(0, 50, 5):
            self.took(at(9, minute), 60)
            self.waited(at(10, minute), 30)
            self.took(at(11, minute), 60, status=S.FAILURE)
        self.assertEqual(count(), few)
