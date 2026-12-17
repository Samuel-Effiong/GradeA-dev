"""AI Processing Load & Queue Pressure (owner GO 2026-12-17; rulings 4A 5A 6).

GET beta-chart/queue-pressure/?window=24h|7d|30d|60d&feature=<group>: the
number of AI tasks processing and queued right now, and per UTC hour (24h, 7d)
or day (30d, 60d) the PEAK number at once of each, oldest first, every bucket present.

Time rules (SM 2026-12-17, 1a-1e): a row is queued from created_at (a retried
row still PENDING: from updated_at, its reset; a retried row that started: its
wait is not counted) until started_at, else finished_at, else now while
PENDING, else updated_at. It processes from started_at until finished_at, else
now while STARTED, else updated_at. Nobody is queued past 24 h or processing
past 2 h (stale).

    python manage.py test billing.tests.test_queue_pressure
"""

from datetime import UTC, datetime, timedelta

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from rest_framework.test import APITestCase

from billing import queue_pressure
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
)
from users.models import CustomUser, UserTypes

NOW = datetime(2026, 12, 17, 12, 30, tzinfo=UTC)
URL = "beta-chart-queue-pressure"
PW = "Queue-Pressure-Pw-1!"
BAD_WINDOW = {"window": ["must be one of 24h, 7d, 30d, 60d."]}
BAD_FEATURE = {
    "feature": [
        "must be one of grading, assignment_uploads, answer_uploads, feedback, "
        "student_summaries, lesson_creation."
    ]
}

T = BackgroundTaskType
S = BackgroundTaskStatus


def at(hour, minute=0, day=17):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


class QueuePressureTests(APITestCase):
    made = 0

    def setUp(self):
        freezer = freeze_time(NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        cache.clear()
        self.admin = self.person(
            UserTypes.SUPER_ADMIN, is_staff=True, is_superuser=True
        )
        self.teacher = self.person(UserTypes.TEACHER)
        self.client.force_authenticate(user=self.admin)

    # --- fixtures -------------------------------------------------------

    def person(self, kind, **fields):
        QueuePressureTests.made += 1
        return CustomUser.objects.create_user(
            email=f"qp.{QueuePressureTests.made}@x.example",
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
        )
        return row

    def chart(self, query=""):
        response = self.client.get(reverse(URL) + query)
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        return body.get("data", body)

    def point(self, body, when):
        stamp = when.isoformat().replace("+00:00", "Z")
        for row in body["series"]:
            if row["start"] == stamp:
                return row["peak_queued"], row["peak_processing"]
        self.fail(f"no bucket starts at {stamp}")

    # --- shape ----------------------------------------------------------

    def test_default_is_24_hourly_buckets_ending_with_this_hour(self):
        body = self.chart()
        self.assertEqual(body["window"], "24h")
        self.assertEqual(body["bucket"], "hour")
        self.assertEqual(body["start"], "2026-12-16T13:00:00Z")
        self.assertEqual(body["end"], "2026-12-17T13:00:00Z")
        self.assertEqual(body["as_of"], "2026-12-17T12:30:00Z")
        self.assertEqual(body["filters"], {"feature": None})
        starts = [row["start"] for row in body["series"]]
        self.assertEqual(len(starts), 24)
        self.assertEqual(starts[0], "2026-12-16T13:00:00Z")
        self.assertEqual(starts[-1], "2026-12-17T12:00:00Z")
        self.assertEqual(starts, sorted(starts))
        self.assertTrue(
            all(r["peak_queued"] == 0 == r["peak_processing"] for r in body["series"])
        )
        self.assertEqual(body["currently_queued"], 0)
        self.assertEqual(body["currently_processing"], 0)

    def test_7d_is_168_hourly_buckets(self):
        body = self.chart("?window=7d")
        self.assertEqual((body["window"], body["bucket"]), ("7d", "hour"))
        self.assertEqual(len(body["series"]), 168)
        self.assertEqual(body["start"], "2026-12-10T13:00:00Z")
        self.assertEqual(body["series"][-1]["start"], "2026-12-17T12:00:00Z")

    def test_30d_is_30_daily_buckets_ending_today(self):
        self.task(at(9, 10, day=3), at(9, 20, day=3), at(9, 40, day=3))
        self.task(at(9, 15, day=3), at(9, 30, day=3), at(9, 50, day=3))
        body = self.chart("?window=30d")
        self.assertEqual((body["window"], body["bucket"]), ("30d", "day"))
        self.assertEqual(len(body["series"]), 30)
        self.assertEqual(body["start"], "2026-11-18T00:00:00Z")
        self.assertEqual(body["end"], "2026-12-18T00:00:00Z")
        self.assertEqual(body["series"][-1]["start"], "2026-12-17T00:00:00Z")
        self.assertEqual(self.point(body, at(0, day=3)), (2, 2))
        self.assertEqual(self.point(body, at(0, day=4)), (0, 0))

    def test_60d_is_60_daily_buckets_ending_today(self):
        # 1 Nov, 46 days ago: inside 60d, outside 30d.
        nov1 = at(9, day=1) - timedelta(days=30)

        def m(minutes):
            return nov1 + timedelta(minutes=minutes)

        self.task(m(10), m(20), m(40))
        self.task(m(15), m(30), m(50))
        body = self.chart("?window=60d")
        self.assertEqual((body["window"], body["bucket"]), ("60d", "day"))
        self.assertEqual(len(body["series"]), 60)
        self.assertEqual(body["start"], "2026-10-19T00:00:00Z")
        self.assertEqual(body["end"], "2026-12-18T00:00:00Z")
        self.assertEqual(body["series"][0]["start"], "2026-10-19T00:00:00Z")
        self.assertEqual(body["series"][-1]["start"], "2026-12-17T00:00:00Z")
        self.assertEqual(self.point(body, nov1.replace(hour=0)), (2, 2))
        self.assertEqual(self.point(body, nov1.replace(day=2, hour=0)), (0, 0))

    def test_the_feature_list_comes_with_every_answer(self):
        self.assertEqual(
            self.chart()["features"],
            [
                {"key": "grading", "label": "Grading"},
                {"key": "assignment_uploads", "label": "Assignment uploads"},
                {"key": "answer_uploads", "label": "Answer sheet uploads"},
                {"key": "feedback", "label": "Feedback"},
                {"key": "student_summaries", "label": "Student summaries"},
                {"key": "lesson_creation", "label": "Lesson creation"},
            ],
        )

    def test_every_task_type_is_in_exactly_one_group(self):
        grouped = [t for group in queue_pressure.FEATURES.values() for t in group.types]
        self.assertEqual(sorted(grouped), sorted(T.values))

    # --- refusals -------------------------------------------------------

    def test_any_other_window_is_a_400(self):
        for bad in ("1h", "24H", "", "90d", "60D", "all"):
            with self.subTest(bad):
                response = self.client.get(reverse(URL) + f"?window={bad}")
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"]["field_errors"], BAD_WINDOW)
                self.assertEqual(
                    body["message"], "Window: must be one of 24h, 7d, 30d, 60d."
                )

    def test_any_other_feature_is_a_400(self):
        for bad in ("Grading", "", "submission_grading", "uploads"):
            with self.subTest(bad):
                response = self.client.get(reverse(URL) + f"?feature={bad}")
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"]["field_errors"], BAD_FEATURE)
                self.assertEqual(
                    body["message"], "Feature: " + BAD_FEATURE["feature"][0]
                )

    def test_super_admins_only(self):
        self.client.force_authenticate(user=self.teacher)
        self.assertEqual(self.client.get(reverse(URL)).status_code, 403)

    # --- peaks ----------------------------------------------------------

    def test_a_bucket_shows_its_peak_not_its_start(self):
        # Three overlap inside 10:00-11:00 only; nothing at 10:00 itself.
        for minute in (10, 12, 14):
            self.task(at(10, minute), at(10, 20), at(10, 40))
        # Two after each other, never together: a peak of 1.
        self.task(at(8, 5), at(8, 10), at(8, 15))
        self.task(at(8, 30), at(8, 35), at(8, 45))
        body = self.chart()
        self.assertEqual(self.point(body, at(10)), (3, 3))
        self.assertEqual(self.point(body, at(8)), (1, 1))
        self.assertEqual(self.point(body, at(9)), (0, 0))
        self.assertEqual(self.point(body, at(11)), (0, 0))

    def test_a_long_wait_counts_in_every_hour_it_spans(self):
        self.task(at(6, 30), at(9, 15), at(9, 45))
        body = self.chart()
        for hour in (6, 7, 8, 9):
            self.assertEqual(self.point(body, at(hour))[0], 1, hour)
        self.assertEqual(self.point(body, at(5))[0], 0)
        self.assertEqual(self.point(body, at(10)), (0, 0))
        self.assertEqual(self.point(body, at(9))[1], 1)

    def test_an_end_on_the_hour_leaves_the_next_hour_at_zero(self):
        self.task(at(9, 30), at(10, 0), at(11, 0))
        body = self.chart()
        self.assertEqual(self.point(body, at(9)), (1, 0))
        self.assertEqual(self.point(body, at(10)), (0, 1))
        self.assertEqual(self.point(body, at(11)), (0, 0))

    def test_a_row_from_before_the_window_counts_from_its_start(self):
        self.task(at(12, 50, day=16), at(13, 20, day=16), at(13, 40, day=16))
        self.assertEqual(self.point(self.chart(), at(13, day=16)), (1, 1))

    # --- open rows and right now ---------------------------------------

    def test_open_rows_run_to_now_and_are_the_header_numbers(self):
        self.task(at(11, 50), status=S.PENDING)
        self.task(at(12, 0), at(12, 10), status=S.STARTED)
        self.task(at(12, 15), at(12, 16), at(12, 20))  # done: not now
        body = self.chart()
        self.assertEqual(body["currently_queued"], 1)
        self.assertEqual(body["currently_processing"], 1)
        self.assertEqual(self.point(body, at(11)), (1, 0))
        self.assertEqual(self.point(body, at(12)), (2, 2))

    def test_stale_rows_stop_counting(self):
        # PENDING for two days: queued for its first 24 h only.
        self.task(at(9, 0, day=15), status=S.PENDING)
        # STARTED 3 h ago: processing for 2 h only.
        self.task(at(9, 0), at(9, 30), status=S.STARTED)
        body = self.chart("?window=7d")
        self.assertEqual(body["currently_queued"], 0)
        self.assertEqual(body["currently_processing"], 0)
        self.assertEqual(self.point(body, at(8, day=16))[0], 1)
        self.assertEqual(self.point(body, at(9, day=16))[0], 0)
        self.assertEqual(self.point(body, at(11))[1], 1)
        self.assertEqual(self.point(body, at(12))[1], 0)

    def test_a_task_that_ran_long_counts_two_hours_at_most(self):
        self.task(at(6, 0), at(6, 0), at(10, 30))
        body = self.chart()
        self.assertEqual(self.point(body, at(7))[1], 1)
        self.assertEqual(self.point(body, at(8))[1], 0)

    def test_ended_rows_with_no_times_end_when_last_written(self):
        # Cancelled before it started, no finished_at.
        self.task(at(9, 10), status=S.CANCELLED, updated=at(9, 30))
        # Failed while running, no finished_at.
        self.task(at(10, 0), at(10, 10), status=S.FAILURE, updated=at(10, 40))
        body = self.chart()
        self.assertEqual(self.point(body, at(9)), (1, 0))
        self.assertEqual(self.point(body, at(10)), (1, 1))
        self.assertEqual(self.point(body, at(11)), (0, 0))
        self.assertEqual(body["currently_queued"], 0)
        self.assertEqual(body["currently_processing"], 0)

    def test_a_retried_row_waits_from_its_reset(self):
        # Made three days ago, failed, retried at 11:30, still waiting.
        self.task(at(9, 0, day=14), status=S.PENDING, updated=at(11, 30), retry_count=1)
        body = self.chart("?window=7d")
        self.assertEqual(body["currently_queued"], 1)
        self.assertEqual(self.point(body, at(11)), (1, 0))
        self.assertEqual(self.point(body, at(10)), (0, 0))
        self.assertEqual(self.point(body, at(9, day=14)), (0, 0))

    def test_a_retried_row_that_started_counts_its_run_not_a_wait(self):
        self.task(
            at(9, 0, day=14),
            at(12, 0),
            status=S.STARTED,
            updated=at(12, 0),
            retry_count=2,
        )
        body = self.chart("?window=7d")
        self.assertEqual(body["currently_processing"], 1)
        self.assertEqual(body["currently_queued"], 0)
        self.assertEqual(self.point(body, at(12)), (0, 1))
        self.assertEqual(max(r["peak_queued"] for r in body["series"]), 0)

    # --- the feature filter (ruling 6) --------------------------------

    def test_the_feature_filter_counts_its_group_only(self):
        self.task(at(10, 5), at(10, 10), at(10, 20), task_type=T.SUBMISSION_GRADING)
        self.task(
            at(10, 6), at(10, 11), at(10, 21), task_type=T.BATCH_SUBMISSION_GRADING
        )
        self.task(at(10, 7), at(10, 12), at(10, 22), task_type=T.LESSON_GENERATION)
        self.task(at(11, 50), task_type=T.FORMATTED_GRADE, status=S.PENDING)
        everything = self.chart()
        self.assertEqual(self.point(everything, at(10)), (3, 3))
        self.assertEqual(everything["currently_queued"], 1)

        grading = self.chart("?feature=grading")
        self.assertEqual(grading["filters"], {"feature": "grading"})
        self.assertEqual(self.point(grading, at(10)), (2, 2))
        self.assertEqual(grading["currently_queued"], 0)

        lessons = self.chart("?feature=lesson_creation&window=7d")
        self.assertEqual(self.point(lessons, at(10)), (1, 1))

        feedback = self.chart("?feature=feedback")
        self.assertEqual(feedback["currently_queued"], 1)
        self.assertEqual(self.point(feedback, at(10)), (0, 0))

    # --- cost -------------------------------------------------------------

    def test_the_query_count_does_not_grow_with_the_rows(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.chart("?window=7d")
            return len(queries)

        count()  # warm-up
        self.task(at(10, 5), at(10, 10), at(10, 20))
        few = count()
        for minute in range(0, 50, 5):
            self.task(at(9, minute), at(9, minute + 2), at(10, minute))
            self.task(at(11, minute), status=S.PENDING)
        self.assertEqual(count(), few)

    def test_the_neighboring_chart_still_answers(self):
        self.assertEqual(
            self.client.get(reverse("beta-chart-acquisition-growth")).status_code, 200
        )
