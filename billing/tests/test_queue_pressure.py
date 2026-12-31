"""AI Processing Load & Queue Pressure (owner GO 2026-12-17; rulings 4A 5A 6).

GET beta-chart/queue-pressure/?window=24h|7d|30d|60d|90d|6m|12m&feature=<group>:
the number of AI tasks processing and queued right now, and per UTC hour (24h,
7d), day (30d, 60d, 90d), week from Monday (6m) or calendar month (12m) the
PEAK number at once of each, oldest first, every bucket present.

Time rules (SM 2026-12-17, 1a-1e): a row is queued from created_at (a retried
row still PENDING: from updated_at, its reset; a retried row that started: its
wait is not counted) until started_at, else finished_at, else now while
PENDING, else updated_at. It processes from started_at until finished_at, else
now while STARTED, else updated_at. Nobody is queued past 24 h or processing
past 2 h (stale).

    python manage.py test billing.tests.test_queue_pressure
"""

import hashlib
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
WINDOWS_TEXT = "must be one of 24h, 7d, 30d, 60d, 90d, 6m, 12m."
BAD_WINDOW = {"window": [WINDOWS_TEXT]}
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


def utc(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


#: sha256 of the whole response for the four first windows over
#: QueuePressureTests.seed(), taken at beta 5624a56b1 before the long windows
#: were added: those answers must not change by a byte.
GOLDEN = {
    "24h": ("8dc131a10e403ff40415e34ec2885c25" "eef1ed5a30b3e029d95f75433f0e21f2"),
    "7d": ("036fef1a9a94f37fe45e7abc0bc548bb" "aed66a0bb0aca9cac90a5ba81ecb44df"),
    "30d": ("08728cd231ec1c7dc07b083d0fc958dd" "101e4ae8e6d0dcb34d22e9504a9880cc"),
    "60d": ("b032598e0cdad74911c85b93e44ce968" "01945ebfea983a4e575bb94c56ea5d80"),
}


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
                {"key": "assignment_uploads", "label": "Assignment Uploads"},
                {"key": "answer_uploads", "label": "Student Submissions"},
                {"key": "feedback", "label": "Feedback"},
                {"key": "student_summaries", "label": "Student Summaries"},
                {"key": "lesson_creation", "label": "Lesson Creation"},
            ],
        )

    def test_every_task_type_is_in_exactly_one_group(self):
        grouped = [t for group in queue_pressure.FEATURES.values() for t in group.types]
        self.assertEqual(sorted(grouped), sorted(T.values))

    # --- refusals -------------------------------------------------------

    def test_any_other_window_is_a_400(self):
        for bad in ("1h", "24H", "", "90D", "60D", "all", "3m", "6M", "1y", "12"):
            with self.subTest(bad):
                response = self.client.get(reverse(URL) + f"?window={bad}")
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"]["field_errors"], BAD_WINDOW)
                self.assertEqual(body["message"], "Window: " + WINDOWS_TEXT)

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

    # --- the long windows (owner 2026-12-30) ------------------------------

    def run_of(self, created, wait=120, run=30):
        """A task that waited `wait` minutes, then ran `run` minutes."""
        started = created + timedelta(minutes=wait)
        return self.task(created, started, started + timedelta(minutes=run))

    def test_90d_is_90_daily_buckets_ending_today(self):
        self.run_of(utc(2026, 9, 19, 9), wait=10, run=20)  # 89 days ago
        self.run_of(utc(2026, 9, 18, 9), wait=10, run=20)  # 90 days ago: too old
        body = self.chart("?window=90d")
        self.assertEqual((body["window"], body["bucket"]), ("90d", "day"))
        self.assertEqual(len(body["series"]), 90)
        self.assertEqual(body["start"], "2026-09-19T00:00:00Z")
        self.assertEqual(body["end"], "2026-12-18T00:00:00Z")
        self.assertEqual(body["series"][0]["start"], "2026-09-19T00:00:00Z")
        self.assertEqual(body["series"][-1]["start"], "2026-12-17T00:00:00Z")
        self.assertEqual(self.point(body, utc(2026, 9, 19)), (1, 1))
        self.assertEqual(self.point(body, utc(2026, 9, 20)), (0, 0))

    def test_6m_is_26_weeks_from_monday_ending_with_this_week(self):
        body = self.chart("?window=6m")
        self.assertEqual((body["window"], body["bucket"]), ("6m", "week"))
        starts = [
            datetime.fromisoformat(row["start"].replace("Z", "+00:00"))
            for row in body["series"]
        ]
        self.assertEqual(len(starts), 26)
        self.assertEqual(body["start"], "2026-06-22T00:00:00Z")
        # 17 Dec 2026 is a Thursday: its week began Monday the 14th and is
        # still filling.
        self.assertEqual(starts[-1], utc(2026, 12, 14))
        self.assertEqual(body["end"], "2026-12-21T00:00:00Z")
        for start in starts:
            self.assertEqual((start.weekday(), start.hour, start.minute), (0, 0, 0))
        self.assertEqual(
            {b - a for a, b in zip(starts, starts[1:], strict=False)},
            {timedelta(days=7)},
        )

    def test_a_week_shows_its_peak_and_a_task_across_monday_is_in_both(self):
        # Two at once on Tuesday 1 Dec, one alone on Thursday 3 Dec.
        self.run_of(utc(2026, 12, 1, 9), wait=10, run=20)
        self.run_of(utc(2026, 12, 1, 9, 5), wait=10, run=20)
        self.run_of(utc(2026, 12, 3, 9), wait=10, run=20)
        # Waiting from Sunday 23:00, started Monday 01:00.
        self.run_of(utc(2026, 12, 13, 23))
        # The first week's own Monday, and a task ending as the window opens.
        self.run_of(utc(2026, 6, 22, 0, 0), wait=10, run=20)
        self.task(utc(2026, 6, 21, 22), utc(2026, 6, 21, 23), utc(2026, 6, 22))
        body = self.chart("?window=6m")
        self.assertEqual(self.point(body, utc(2026, 11, 30)), (2, 2))
        self.assertEqual(self.point(body, utc(2026, 12, 7)), (1, 0))
        self.assertEqual(self.point(body, utc(2026, 12, 14)), (1, 1))
        self.assertEqual(self.point(body, utc(2026, 6, 22)), (1, 1))
        self.assertEqual(self.point(body, utc(2026, 6, 29)), (0, 0))

    def test_12m_is_12_calendar_months_ending_with_this_month(self):
        body = self.chart("?window=12m")
        self.assertEqual((body["window"], body["bucket"]), ("12m", "month"))
        self.assertEqual(
            [row["start"] for row in body["series"]],
            [f"2026-{month:02d}-01T00:00:00Z" for month in range(1, 13)],
        )
        self.assertEqual(body["start"], "2026-01-01T00:00:00Z")
        self.assertEqual(body["end"], "2027-01-01T00:00:00Z")

    def test_a_month_shows_its_peak_and_a_task_across_the_1st_is_in_both(self):
        self.run_of(utc(2026, 7, 3, 9), wait=10, run=20)
        self.run_of(utc(2026, 7, 3, 9, 5), wait=10, run=20)
        self.run_of(utc(2026, 7, 30, 9), wait=10, run=20)
        # Waiting from 30 Nov 23:00, started 1 Dec 01:00.
        self.run_of(utc(2026, 11, 30, 23))
        # 31 Dec 2025 23:00 to 1 Jan 01:00: only what is inside the window.
        self.run_of(utc(2025, 12, 31, 23), wait=60, run=60)
        self.task(at(12, 10), status=S.PENDING)
        body = self.chart("?window=12m")
        self.assertEqual(self.point(body, utc(2026, 7, 1)), (2, 2))
        self.assertEqual(self.point(body, utc(2026, 8, 1)), (0, 0))
        self.assertEqual(self.point(body, utc(2026, 11, 1)), (1, 0))
        self.assertEqual(self.point(body, utc(2026, 12, 1)), (1, 1))
        self.assertEqual(self.point(body, utc(2026, 1, 1)), (0, 1))
        self.assertEqual(body["currently_queued"], 1)

    def test_12m_crosses_the_year_and_february_is_28_days(self):
        self.run_of(utc(2026, 2, 28, 23), wait=90, run=30)  # into 1 March
        self.run_of(utc(2026, 12, 31, 23, 30), wait=60, run=30)  # into 1 Jan
        self.run_of(utc(2026, 1, 31, 12), wait=10, run=20)  # before the window
        with freeze_time(utc(2027, 1, 15, 12, 30)):
            body = self.chart("?window=12m")
            year = self.chart("?window=6m")
        starts = [row["start"] for row in body["series"]]
        self.assertEqual(len(starts), 12)
        self.assertEqual(starts[0], "2026-02-01T00:00:00Z")
        self.assertEqual(starts[1], "2026-03-01T00:00:00Z")
        self.assertEqual(starts[-2:], ["2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z"])
        self.assertEqual(body["end"], "2027-02-01T00:00:00Z")
        self.assertEqual(self.point(body, utc(2026, 2, 1)), (1, 0))
        self.assertEqual(self.point(body, utc(2026, 3, 1)), (1, 1))
        self.assertEqual(self.point(body, utc(2026, 12, 1)), (1, 0))
        self.assertEqual(self.point(body, utc(2027, 1, 1)), (1, 1))
        self.assertEqual(sum(row["peak_queued"] for row in body["series"]), 4)
        # The weeks cross the year too: Monday 28 Dec 2026 holds both sides.
        self.assertEqual(year["series"][-1]["start"], "2027-01-11T00:00:00Z")
        self.assertEqual(self.point(year, utc(2026, 12, 28)), (1, 1))

    def test_12m_keeps_29_february_in_february(self):
        self.run_of(utc(2028, 2, 29, 10), wait=10, run=20)
        with freeze_time(utc(2028, 3, 10, 12, 30)):
            body = self.chart("?window=12m")
        self.assertEqual(body["start"], "2027-04-01T00:00:00Z")
        self.assertEqual(body["end"], "2028-04-01T00:00:00Z")
        self.assertEqual(self.point(body, utc(2028, 2, 1)), (1, 1))
        self.assertEqual(self.point(body, utc(2028, 3, 1)), (0, 0))

    def test_the_long_windows_follow_the_feature_filter(self):
        self.run_of(utc(2026, 7, 3, 9), wait=10, run=20)
        self.task(
            utc(2026, 7, 3, 9), utc(2026, 7, 3, 9, 30), utc(2026, 7, 3, 10),
            task_type=T.FORMATTED_GRADE,
        )  # fmt: skip
        for window, bin in (("6m", utc(2026, 6, 29)), ("12m", utc(2026, 7, 1))):
            with self.subTest(window):
                every = self.chart(f"?window={window}")
                feedback = self.chart(f"?window={window}&feature=feedback")
                self.assertEqual(self.point(every, bin), (2, 1))
                self.assertEqual(self.point(feedback, bin), (1, 1))

    # --- the first four windows are unchanged ------------------------------

    def seed(self):
        self.task(at(10, 5), at(10, 10), at(10, 20))
        self.task(at(10, 7), at(10, 12), at(11, 40))
        self.task(at(12, 10), status=S.PENDING)
        self.task(at(12, 0), at(12, 5), status=S.STARTED)
        self.task(at(9, day=16), at(11, day=16), at(11, 30, day=16))
        self.task(at(9, day=3), at(9, 20, day=3), at(9, 40, day=3))
        self.task(at(9, 5, day=3), at(9, 30, day=3), at(9, 50, day=3), status=S.FAILURE)
        nov1 = utc(2026, 11, 1, 9)
        self.task(nov1, nov1 + timedelta(hours=3), nov1 + timedelta(hours=6))
        self.task(at(8, day=10), status=S.PENDING, task_type=T.FORMATTED_GRADE)
        self.task(
            at(9, day=12), at(9, 5, day=12), status=S.STARTED,
            task_type=T.LESSON_GENERATION,
        )  # fmt: skip
        self.task(
            at(7, day=15), at(7, 30, day=15), at(8, day=15),
            retry_count=1, task_type=T.ANSWER_EXTRACTION,
        )  # fmt: skip

    def test_the_first_four_windows_answer_byte_for_byte_as_before(self):
        self.seed()
        for window, digest in GOLDEN.items():
            with self.subTest(window):
                response = self.client.get(reverse(URL) + f"?window={window}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(hashlib.sha256(response.content).hexdigest(), digest)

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

    def test_every_window_costs_the_same_two_statements(self):
        def count(window):
            with CaptureQueriesContext(connection) as queries:
                self.chart(f"?window={window}")
            return len(queries)

        count("24h")  # warm-up
        self.run_of(utc(2026, 7, 3, 9))
        base = count("24h")
        for window in ("90d", "6m", "12m"):
            with self.subTest(window):
                self.assertEqual(count(window), base)

    def test_the_neighboring_chart_still_answers(self):
        self.assertEqual(
            self.client.get(reverse("beta-chart-acquisition-growth")).status_code, 200
        )
