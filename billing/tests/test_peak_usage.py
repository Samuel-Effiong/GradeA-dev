"""Peak usage v2 (owner 2026-12-17, rulings 1A and B).

GET beta-chart/peak-usage?range=7d|30d|60d|90d|6m|12m: 24 rows, UTC hour
0-23, every hour present. Each row holds the totals over the window and
the per-day averages of AI credits, of teachers active in the app and of
AI jobs started. Every teacher on the platform counts, not only the beta
cohort. beta-chart/peak-usage-hours (read by the super admin's AI prompt)
is left as it was.

    python manage.py test billing.tests.test_peak_usage
"""

import uuid
from datetime import UTC, date, datetime, timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing.models import CreditUsageLog
from billing.tests.test_feature_adoption import NOW, Base
from billing.tests.test_r2_beta_tallies import GRADING
from users.models import CustomUser, UserTypes

URL = "beta-chart-peak-usage"
TODAY = NOW.date()
#: The default window: the 60 UTC days ending today.
DAYS = 60
START = TODAY - timedelta(days=DAYS - 1)
BAD_RANGE = "must be one of 7d, 30d, 60d, 90d, 6m, 12m."
METRICS = (
    "total_credits",
    "avg_credits_per_day",
    "unique_active_users",
    "avg_active_users_per_day",
    "ai_jobs",
    "avg_ai_jobs_per_day",
)


def at(day, hour, minute=0, second=0):
    """`day` (a date) at hour:minute:second UTC."""
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=UTC)


class PeakUsageBase(Base):
    def fetch(self, **params):
        response = self.client.get(reverse(URL), params)
        self.assertEqual(response.status_code, 200, response.content[:500])
        body = response.json()
        return body.get("data", body)

    def refused(self, **params):
        response = self.client.get(reverse(URL), params)
        self.assertEqual(response.status_code, 400, response.content[:500])
        return response.content.decode()

    def old_feed(self):
        response = self.client.get(reverse("beta-chart-peak-usage-hours"))
        self.assertEqual(response.status_code, 200)
        return response.json().get("data")

    def active(self, user, when):
        """One activity row (the middleware writes one about every 5 min)."""
        self.used_app(user, when)

    def hour(self, body, hour):
        (row,) = [r for r in body["hours"] if r["hour_24h"] == hour]
        return row


class TheShapeTest(PeakUsageBase):
    def test_24_hours_every_one_present_with_zeros(self):
        body = self.fetch()
        self.assertEqual([r["hour_24h"] for r in body["hours"]], list(range(24)))
        for row in body["hours"]:
            with self.subTest(hour=row["hour_24h"]):
                self.assertEqual(
                    {k: row[k] for k in METRICS}, dict.fromkeys(METRICS, 0)
                )

    def test_the_default_window_is_the_60_days_ending_today(self):
        body = self.fetch()
        self.assertEqual(
            (body["range"], body["start_date"], body["end_date"], body["days"]),
            ("60d", START.isoformat(), TODAY.isoformat(), DAYS),
        )

    def test_the_ranges_follow_acquisition_growth(self):
        cases = {
            "7d": (TODAY - timedelta(days=6), 7),
            "30d": (TODAY - timedelta(days=29), 30),
            "90d": (TODAY - timedelta(days=89), 90),
            # 6m on 16 Dec: 17 Jun to 16 Dec.
            "6m": (date(2026, 6, 17), 183),
            "12m": (date(2025, 12, 17), 365),
        }
        for key, (start, days) in cases.items():
            with self.subTest(range=key):
                body = self.fetch(range=key)
                self.assertEqual(
                    (body["start_date"], body["days"]), (start.isoformat(), days)
                )

    def test_an_unknown_range_is_the_approved_400(self):
        for value in ("1d", "", "60D"):
            with self.subTest(range=value):
                text = self.refused(range=value)
                self.assertIn(f"Range: {BAD_RANGE}", text)

    def test_super_admins_only(self):
        teacher = self.teacher()
        self.client.force_authenticate(user=teacher)
        self.assertEqual(self.client.get(reverse(URL)).status_code, 403)

    def test_the_old_feed_is_unchanged(self):
        # No beta cohort here, so nothing (the renderer shows an empty
        # list as {}).
        self.assertFalse(self.old_feed())


class CreditsTest(PeakUsageBase):
    def test_every_teacher_counts_not_only_the_beta_cohort(self):
        # A plain teacher: no beta profile, so the old feed leaves them out.
        teacher = self.teacher()
        self.use(teacher, when=at(TODAY - timedelta(days=1), 9, 15), amount=3_000)
        row = self.hour(self.fetch(), 9)
        self.assertEqual(row["total_credits"], 3)
        self.assertEqual(row["ai_jobs"], 1)
        self.assertFalse(self.old_feed())  # the old feed: beta cohort only

    def test_totals_and_per_day_averages(self):
        a, b = self.teacher(), self.teacher()
        self.use(a, when=at(TODAY - timedelta(days=3), 14, 5), amount=4_000)
        self.use(b, when=at(TODAY - timedelta(days=10), 14, 50), amount=2_000)
        row = self.hour(self.fetch(range="30d"), 14)
        self.assertEqual(row["total_credits"], 6)
        self.assertEqual(row["avg_credits_per_day"], 0.2)  # 6 / 30
        self.assertEqual(row["ai_jobs"], 2)
        self.assertAlmostEqual(row["avg_ai_jobs_per_day"], 0.07)  # 2 / 30

    def test_what_does_not_count(self):
        teacher = self.teacher()
        day = TODAY - timedelta(days=2)
        self.use(teacher, when=at(day, 8), refunded=True)
        self.use(teacher, when=at(TODAY - timedelta(days=DAYS), 8))  # before
        self.use(teacher, when=NOW + timedelta(hours=1))  # not yet (13:00)
        self.use(self.licensed_student_wallet(), when=at(day, 8))
        body = self.fetch()
        self.assertEqual(self.hour(body, 8)["total_credits"], 0)
        self.assertEqual(self.hour(body, 8)["ai_jobs"], 0)
        self.assertEqual(self.hour(body, 13)["total_credits"], 0)

    def licensed_student_wallet(self):
        student = CustomUser.objects.create_user(
            email=f"peak.student.{uuid.uuid4().hex[:6]}@x.example",
            password="x-Peak-1",  # pragma: allowlist secret
            user_type=UserTypes.STUDENT,
            is_active=True,
        )
        return self.with_wallet(student)

    def test_hours_are_utc(self):
        teacher = self.teacher()
        self.use(teacher, when=at(TODAY - timedelta(days=1), 23, 30))
        body = self.fetch()
        self.assertEqual(self.hour(body, 23)["ai_jobs"], 1)


class AIJobsTest(PeakUsageBase):
    def test_a_charge_over_two_buckets_is_one_job(self):
        teacher = self.teacher()
        when = at(TODAY - timedelta(days=4), 11, 20, 7)
        task = str(uuid.uuid4())
        self.use(teacher, when=when, amount=1_500, task_id=task)
        self.use(teacher, when=when, amount=500, task_id=task)
        self.assertEqual(CreditUsageLog.objects.count(), 2)
        row = self.hour(self.fetch(), 11)
        self.assertEqual(row["ai_jobs"], 1)
        self.assertEqual(row["total_credits"], 2)

    def test_two_charges_of_one_task_at_different_times_are_two_jobs(self):
        teacher = self.teacher()
        task = str(uuid.uuid4())
        day = TODAY - timedelta(days=4)
        self.use(teacher, when=at(day, 11, 0, 1), task_id=task)
        self.use(teacher, when=at(day, 11, 30, 1), task_id=task)
        self.assertEqual(self.hour(self.fetch(), 11)["ai_jobs"], 2)

    def test_a_charge_with_no_task_is_one_job(self):
        teacher = self.teacher()
        when = at(TODAY - timedelta(days=4), 11, 20)
        self.use(teacher, when=when, task_id=None)
        self.use(teacher, when=when, task_id=None)
        self.assertEqual(self.hour(self.fetch(), 11)["ai_jobs"], 2)


class ActiveUsersTest(PeakUsageBase):
    def test_unique_and_per_day_average(self):
        t1, t2 = self.teacher(), self.teacher()
        day_a, day_b = TODAY - timedelta(days=5), TODAY - timedelta(days=6)
        self.active(t1, at(day_a, 10, 5))
        self.active(t1, at(day_a, 10, 40))  # same teacher, same day-hour
        self.active(t2, at(day_a, 10, 20))
        self.active(t1, at(day_b, 10, 10))
        row = self.hour(self.fetch(range="30d"), 10)
        # Distinct teachers in hour 10 on any day: t1 and t2.
        self.assertEqual(row["unique_active_users"], 2)
        # Day A: 2, day B: 1 -> 3 teacher-days over 30 days.
        self.assertEqual(row["avg_active_users_per_day"], 0.1)

    def test_teachers_only(self):
        student = CustomUser.objects.create_user(
            email="peak.active.student@x.example",
            password="x-Peak-1",  # pragma: allowlist secret
            user_type=UserTypes.STUDENT,
            is_active=True,
        )
        self.active(student, at(TODAY - timedelta(days=1), 16))
        self.active(self.admin, at(TODAY - timedelta(days=1), 16))
        self.assertEqual(self.hour(self.fetch(), 16)["unique_active_users"], 0)

    def test_activity_outside_the_window_does_not_count(self):
        teacher = self.teacher()
        self.active(teacher, at(TODAY - timedelta(days=8), 7))
        self.assertEqual(self.hour(self.fetch(range="7d"), 7)["unique_active_users"], 0)
        self.assertEqual(
            self.hour(self.fetch(range="30d"), 7)["unique_active_users"], 1
        )


class QueryCountTest(PeakUsageBase):
    def queries(self):
        # The first request of a session also writes the admin's activity
        # heartbeat (users.middleware): leave it out of the count.
        self.fetch()
        with CaptureQueriesContext(connection) as ctx:
            self.fetch()
        return len(ctx.captured_queries)

    def test_the_query_count_does_not_grow_with_the_data(self):
        teacher = self.teacher()
        self.use(teacher, when=at(TODAY - timedelta(days=1), 9))
        self.active(teacher, at(TODAY - timedelta(days=1), 9))
        few = self.queries()
        for n in range(6):
            other = self.teacher()
            self.use(other, feature=GRADING, when=at(TODAY - timedelta(days=n + 2), n))
            self.active(other, at(TODAY - timedelta(days=n + 2), n))
        self.assertEqual(self.queries(), few)
