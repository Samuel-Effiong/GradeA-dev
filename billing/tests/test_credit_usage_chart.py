"""Daily AI credit usage chart (owner 2026-12-17; rulings 3A, 4A).

GET beta-chart/credit-usage/?range=7d|30d|60d|90d|6m|12m: one row per UTC
day, oldest first, every day present, with the AI credits ALL teachers on
the platform used that day (not only the beta cohort): non-refunded usage
rows billed to a TEACHER. School admins, students and super admins are left
out. Totals of the period and of the same-length period before it, with the
percent change (null when the previous total is 0).

It replaces Week over Week Usage and Daily Credit Burn on the page; their
feeds (weekly-credit-trends, daily-credit-consumption) stay as they are.

    python manage.py test billing.tests.test_credit_usage_chart
"""

import uuid
from datetime import UTC, datetime, timedelta

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time

from billing.models import (
    BetaProfile,
    CreditBucket,
    CreditBucketType,
    CreditUsageLog,
    CreditWallet,
)
from billing.tests.test_analytics_credit_units import AdminFixture
from billing.tests.test_r2_beta_tallies import GRADING, set_profile
from users.models import CustomUser, UserTypes

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
URL = "beta-chart-credit-usage"
BAD_RANGE = {"range": ["must be one of 7d, 30d, 60d, 90d, 6m, 12m."]}


def on(day, hour=12, minute=0):
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC).replace(
        hour=hour, minute=minute
    )


def ago(days, hour=12, minute=0):
    return on(TODAY - timedelta(days=days), hour, minute)


@override_settings(USE_BETA_PLAN_ON_SIGNUP=False)
class Base(AdminFixture):
    def setUp(self):
        freezer = freeze_time(NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        self.sign_in_admin()

    # -- people ------------------------------------------------------------

    _n = 0

    def person(self, kind):
        Base._n += 1
        user = CustomUser.objects.create_user(
            email=f"usage.{kind.lower()}.{Base._n}@x.example",
            password="x-Usage-chart-1",  # pragma: allowlist secret
            user_type=kind,
            is_active=True,
        )
        wallet, _ = CreditWallet.objects.get_or_create(user=user)
        bucket = CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=10_000_000,
            used_credits=0,
            expires_at=NOW + timedelta(days=30),
        )
        user.r2_wallet, user.r2_bucket = wallet, bucket
        return user

    def cohort_teacher(self):
        user = self.person(UserTypes.TEACHER)
        set_profile(user)
        return user

    def outside_teacher(self):
        """A teacher with no beta profile: not in the beta cohort."""
        user = self.person(UserTypes.TEACHER)
        BetaProfile.objects.filter(user=user).delete()
        return user

    def use(self, user, when, amount=2_000, refunded=False, no_user_id=False):
        """A usage row written at `when` (the log is append-only: its time
        is set by writing it then)."""
        with freeze_time(when):
            log = CreditUsageLog.build(
                wallet=user.r2_wallet,
                bucket=user.r2_bucket,
                amount=amount,
                feature=GRADING,
                task_id=str(uuid.uuid4()),
            )
            if no_user_id:  # as rows written before the column existed
                log.user_id, log.user_email = None, None
            log.save()
        if refunded:
            CreditUsageLog.objects.filter(pk=log.pk).update(is_refunded=True)
        return log

    # -- the route ---------------------------------------------------------

    def chart(self, query=""):
        response = self.client.get(reverse(URL) + query)
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        return body.get("data", body)

    def credits_on(self, body, day):
        rows = [row for row in body["series"] if row["date"] == day.isoformat()]
        self.assertEqual(len(rows), 1, day)
        return rows[0]["credits"]


class TheRangeTests(Base):
    def test_the_default_is_the_60_days_ending_today(self):
        body = self.chart()
        self.assertEqual(body["range"], "60d")
        self.assertEqual(body["days"], 60)
        self.assertEqual(body["end_date"], TODAY.isoformat())
        self.assertEqual(body["start_date"], (TODAY - timedelta(days=59)).isoformat())
        self.assertEqual(
            body["previous_end_date"], (TODAY - timedelta(days=60)).isoformat()
        )
        self.assertEqual(
            body["previous_start_date"], (TODAY - timedelta(days=119)).isoformat()
        )
        self.assertEqual(len(body["series"]), 60)

    def test_each_range_has_one_row_per_day(self):
        expected = {"7d": 7, "30d": 30, "60d": 60, "90d": 90, "6m": 183, "12m": 365}
        for key, days in expected.items():
            with self.subTest(key):
                body = self.chart(f"?range={key}")
                self.assertEqual(body["days"], days)
                self.assertEqual(len(body["series"]), days)

    def test_months_run_from_the_day_after_the_same_date(self):
        body = self.chart("?range=6m")
        self.assertEqual(body["start_date"], "2026-06-18")
        self.assertEqual(body["end_date"], "2026-12-17")

    def test_an_unknown_range_is_refused_with_the_approved_text(self):
        for bad in ("1d", "60", "6M", "", "all"):
            with self.subTest(bad):
                response = self.client.get(reverse(URL) + f"?range={bad}")
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"]["field_errors"], BAD_RANGE)
                self.assertEqual(
                    body["message"], "Range: must be one of 7d, 30d, 60d, 90d, 6m, 12m."
                )

    def test_super_admin_only(self):
        teacher = self.person(UserTypes.TEACHER)
        self.client.force_authenticate(user=teacher)
        self.assertEqual(self.client.get(reverse(URL)).status_code, 403)
        self.client.force_authenticate(user=None)
        self.assertIn(self.client.get(reverse(URL)).status_code, (401, 403))


class WhoCountsTests(Base):
    def test_every_teacher_counts_not_only_the_beta_cohort(self):
        """Ruling 3A."""
        self.use(self.cohort_teacher(), ago(1), amount=3_000)
        self.use(self.outside_teacher(), ago(1), amount=4_000)
        body = self.chart("?range=7d")
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=1)), 7)
        self.assertEqual(body["totals"]["current"], 7)

    def test_school_admins_students_and_super_admins_are_left_out(self):
        self.use(self.person(UserTypes.SCHOOL_ADMIN), ago(1), amount=5_000)
        self.use(self.person(UserTypes.STUDENT), ago(1), amount=6_000)
        self.use(self.person(UserTypes.SUPER_ADMIN), ago(1), amount=7_000)
        self.use(self.cohort_teacher(), ago(1), amount=1_000)
        body = self.chart("?range=7d")
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=1)), 1)

    def test_refunded_charges_are_not_usage(self):
        teacher = self.outside_teacher()
        self.use(teacher, ago(2), amount=9_000, refunded=True)
        self.use(teacher, ago(2), amount=2_000)
        body = self.chart("?range=7d")
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=2)), 2)
        self.assertEqual(body["totals"]["current"], 2)

    def test_an_old_row_without_user_id_counts_by_its_wallet(self):
        self.use(self.outside_teacher(), ago(3), amount=3_000, no_user_id=True)
        body = self.chart("?range=7d")
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=3)), 3)


class TheSeriesTests(Base):
    def test_every_day_is_present_oldest_first_and_empty_days_are_0(self):
        teacher = self.cohort_teacher()
        self.use(teacher, ago(5), amount=2_000)
        self.use(teacher, ago(1), amount=1_000)
        body = self.chart("?range=7d")
        self.assertEqual(
            [row["date"] for row in body["series"]],
            [(TODAY - timedelta(days=6 - i)).isoformat() for i in range(7)],
        )
        self.assertEqual(
            [row["credits"] for row in body["series"]], [0, 2, 0, 0, 0, 1, 0]
        )

    def test_a_day_is_a_utc_day(self):
        teacher = self.cohort_teacher()
        self.use(teacher, ago(3, hour=23, minute=59), amount=2_000)
        self.use(teacher, ago(2, hour=0, minute=0), amount=5_000)
        body = self.chart("?range=7d")
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=3)), 2)
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=2)), 5)

    def test_a_day_is_shown_in_ai_credits_rounded_half_up(self):
        teacher = self.cohort_teacher()
        self.use(teacher, ago(1), amount=1_200)
        self.use(teacher, ago(1), amount=1_300)  # 2,500 raw = 2.5 -> 3
        self.use(teacher, ago(2), amount=2_499)  # 2.499 -> 2
        body = self.chart("?range=7d")
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=1)), 3)
        self.assertEqual(self.credits_on(body, TODAY - timedelta(days=2)), 2)

    def test_usage_outside_the_period_is_not_in_the_series(self):
        teacher = self.cohort_teacher()
        self.use(teacher, ago(7), amount=4_000)  # the day before 7d starts
        body = self.chart("?range=7d")
        self.assertEqual(sum(row["credits"] for row in body["series"]), 0)


class TheTotalsTests(Base):
    def test_current_previous_and_percent_change(self):
        teacher = self.cohort_teacher()
        self.use(teacher, ago(0), amount=3_000)
        self.use(teacher, ago(6), amount=3_000)  # first day of the period
        self.use(teacher, ago(7), amount=4_000)  # last day of the previous
        self.use(teacher, ago(13), amount=0)
        self.use(teacher, ago(14), amount=9_000)  # before both
        body = self.chart("?range=7d")
        self.assertEqual(
            body["totals"], {"current": 6, "previous": 4, "percent_change": 50.0}
        )

    def test_a_fall_is_negative(self):
        teacher = self.cohort_teacher()
        self.use(teacher, ago(1), amount=1_000)
        self.use(teacher, ago(10), amount=3_000)
        body = self.chart("?range=7d")
        self.assertEqual(body["totals"]["percent_change"], -66.67)

    def test_no_previous_usage_gives_no_percent(self):
        """Ruling 4A: usage began 2026-03-26, so a long range's previous
        period has none."""
        self.use(self.cohort_teacher(), ago(1), amount=5_000)
        body = self.chart("?range=12m")
        self.assertEqual(
            body["totals"], {"current": 5, "previous": 0, "percent_change": None}
        )

    def test_nothing_at_all_is_zeros_and_no_percent(self):
        body = self.chart("?range=30d")
        self.assertEqual(
            body["totals"], {"current": 0, "previous": 0, "percent_change": None}
        )
        self.assertEqual({row["credits"] for row in body["series"]}, {0})

    def test_totals_are_converted_once_from_the_raw_sum(self):
        """Three days of 1.4 credits: the total is 4.2 -> 4, not 1+1+1."""
        teacher = self.cohort_teacher()
        for days in (1, 2, 3):
            self.use(teacher, ago(days), amount=1_400)
        body = self.chart("?range=7d")
        self.assertEqual(body["totals"]["current"], 4)


class TheQueriesTests(Base):
    def test_the_query_count_does_not_grow_with_days_or_rows(self):
        self.chart("?range=7d")  # warm-up: first-request writes
        teacher = self.cohort_teacher()
        with CaptureQueriesContext(connection) as small:
            self.chart("?range=7d")
        for days in range(0, 300, 3):
            self.use(teacher, ago(days), amount=1_000)
        self.use(self.outside_teacher(), ago(4), amount=1_000)
        with CaptureQueriesContext(connection) as big:
            self.chart("?range=12m")
        self.assertEqual(len(big), len(small))


class TheOldFeedsStayTests(Base):
    def test_the_two_old_feeds_still_answer(self):
        """The page drops them; the backend keeps them (the custom AI prompt
        reads the weekly one)."""
        self.use(self.cohort_teacher(), ago(1), amount=2_000)
        for name in (
            "beta-chart-daily-credit-consumption",
            "beta-chart-weekly-credit-trends",
        ):
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
