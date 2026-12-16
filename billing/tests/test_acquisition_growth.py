"""User Acquisition & Paid Growth (owner GO 2026-12-16; rulings 1B 2B 3A 4A).

GET beta-chart/acquisition-growth/?range=7d|30d|60d|90d|6m|12m: one row per
UTC day, oldest first, every day present, with the self-signed teachers
verified that day and the users who paid for the first time that day; the
totals of the period and of the same-length period before it, with the
percent change.

    python manage.py test billing.tests.test_acquisition_growth
"""

from datetime import UTC, datetime, timedelta

from dateutil.relativedelta import relativedelta
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time

from billing import acquisition_growth
from billing.models import UserSubscription
from billing.tests.test_conversion_numbers import PW, Frozen, Plans, history_from
from classrooms.models import School
from users.models import CustomUser, RegistrationMethod, UserTypes

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
URL = "beta-chart-acquisition-growth"
BAD_RANGE = {"range": ["must be one of 7d, 30d, 60d, 90d, 6m, 12m."]}


def moment(day, hour=12, minute=0):
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC).replace(
        hour=hour, minute=minute
    )


@override_settings(USE_BETA_PLAN_ON_SIGNUP=False)
class AcquisitionGrowthTests(Plans, Frozen):
    def setUp(self):
        freezer = freeze_time(NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        cache.clear()
        self.admin = CustomUser.objects.create_user(
            email="acq.admin@x.example",
            password=PW,
            user_type=UserTypes.SUPER_ADMIN,
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_authenticate(user=self.admin)
        # Exact first payments from long ago, unless a test says otherwise
        # (the test database's own marker is the time its migrations ran).
        history_from(datetime(2024, 1, 1, tzinfo=UTC))
        self.make_plans(trial=True)
        self.school = School.objects.create(name="Lincoln High")

    # --- fixtures -------------------------------------------------------

    def person(self, kind=UserTypes.TEACHER, **fields):
        Plans.made += 1
        return CustomUser.objects.create_user(
            email=f"acq.{Plans.made}@x.example",
            password=PW,
            user_type=kind,
            is_active=True,
            **fields,
        )

    def stamp_user(self, user, joined, verified):
        CustomUser.objects.filter(pk=user.pk).update(
            date_joined=joined, email_verified_at=verified
        )

    def stamp_sub(self, row, created):
        UserSubscription.objects.filter(pk=row.pk).update(created_at=created)

    def self_signed(self, joined, verified, method=RegistrationMethod.EMAIL):
        """A teacher who signed up: the sign-up trial is made with the
        account (here: an INDIVIDUAL trial row created when they joined)."""
        user = self.person(registration_method=method)
        UserSubscription.objects.filter(user=user).delete()
        trial = UserSubscription.objects.create(
            user=user,
            plan=self.trial_plan,
            is_active=True,
            is_trial=True,
            billing_cycle_start=joined,
            billing_cycle_end=joined + timedelta(days=14),
        )
        self.stamp_sub(trial, joined)
        self.stamp_user(user, joined, verified)
        return user

    def invited(self, joined, verified=None):
        """A school-license teacher: no sign-up plan (the invite skips it),
        a school, verified only when they reset the temporary password."""
        user = self.person(school=self.school)
        UserSubscription.objects.filter(user=user).delete()
        self.stamp_user(user, joined, verified)
        return user

    def paid(self, user, since, ended=None):
        row = self.sub(user, self.standard, since, ended=ended)
        self.stamp_sub(row, since)
        return row

    def chart(self, query=""):
        response = self.client.get(reverse(URL) + query)
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        return body.get("data", body)

    def day(self, body, when):
        rows = [row for row in body["series"] if row["date"] == when.isoformat()]
        self.assertEqual(len(rows), 1, when)
        return rows[0]

    # --- the period -----------------------------------------------------

    def test_the_default_is_60_days_ending_today_every_day_present(self):
        body = self.chart()
        self.assertEqual(body["range"], "60d")
        dates = [row["date"] for row in body["series"]]
        expected = [(TODAY - timedelta(days=59 - i)).isoformat() for i in range(60)]
        self.assertEqual(dates, expected)
        self.assertEqual(body["start_date"], expected[0])
        self.assertEqual(body["end_date"], TODAY.isoformat())
        self.assertEqual(body["days"], 60)
        self.assertEqual(
            body["previous_start_date"], (TODAY - timedelta(days=119)).isoformat()
        )
        self.assertEqual(
            body["previous_end_date"], (TODAY - timedelta(days=60)).isoformat()
        )
        for row in body["series"]:
            self.assertEqual(row["new_registered_users"], 0)
            self.assertEqual(row["new_paying_users"], 0)

    def test_each_range(self):
        for key, days in (("7d", 7), ("30d", 30), ("60d", 60), ("90d", 90)):
            with self.subTest(key):
                body = self.chart(f"?range={key}")
                self.assertEqual(body["days"], days)
                self.assertEqual(len(body["series"]), days)
                self.assertEqual(
                    body["start_date"], (TODAY - timedelta(days=days - 1)).isoformat()
                )
        for key, months in (("6m", 6), ("12m", 12)):
            with self.subTest(key):
                body = self.chart(f"?range={key}")
                start = TODAY - relativedelta(months=months) + timedelta(days=1)
                days = (TODAY - start).days + 1
                self.assertEqual(body["start_date"], start.isoformat())
                self.assertEqual(body["days"], days)
                self.assertEqual(len(body["series"]), days)
                self.assertEqual(
                    body["previous_end_date"], (start - timedelta(days=1)).isoformat()
                )
                self.assertEqual(
                    body["previous_start_date"],
                    (start - timedelta(days=days)).isoformat(),
                )

    def test_any_other_range_is_a_400(self):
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
        teacher = self.person()
        self.client.force_authenticate(user=teacher)
        self.assertEqual(self.client.get(reverse(URL)).status_code, 403)

    # --- the registered line (rulings 1B, 2B) ----------------------------

    def test_a_self_signed_teacher_counts_on_the_day_verified(self):
        day = TODAY - timedelta(days=5)
        self.self_signed(joined=moment(day - timedelta(days=3)), verified=moment(day))
        body = self.chart("?range=30d")
        self.assertEqual(self.day(body, day)["new_registered_users"], 1)
        self.assertEqual(
            self.day(body, day - timedelta(days=3))["new_registered_users"], 0
        )
        self.assertEqual(body["totals"]["new_registered_users"]["current"], 1)

    def test_a_google_sign_up_counts_when_it_activates(self):
        day = TODAY - timedelta(days=2)
        self.self_signed(moment(day), moment(day), method=RegistrationMethod.GOOGLE)
        self.assertEqual(
            self.day(self.chart("?range=7d"), day)["new_registered_users"], 1
        )

    def test_utc_days(self):
        day = TODAY - timedelta(days=3)
        self.self_signed(moment(day, 0), moment(day, 23, 59))
        self.self_signed(moment(day, 0), moment(day + timedelta(days=1), 0, 1))
        body = self.chart("?range=7d")
        self.assertEqual(self.day(body, day)["new_registered_users"], 1)
        self.assertEqual(
            self.day(body, day + timedelta(days=1))["new_registered_users"], 1
        )

    def test_not_counted(self):
        day = TODAY - timedelta(days=4)
        joined = moment(day - timedelta(days=20))
        # Never verified.
        self.self_signed(joined, None)
        # A student and a school admin.
        for kind in (UserTypes.STUDENT, UserTypes.SCHOOL_ADMIN):
            self.stamp_user(self.person(kind), joined, moment(day))
        # A license-invited teacher, verified by the password reset.
        self.invited(joined, moment(day))
        # One who later bought an individual plan of their own.
        later = self.invited(joined, moment(day))
        self.paid(later, joined + timedelta(days=10))
        # A sign-up whose trial failed: no subscription at all (the known
        # miss, documented in Swagger and the frontend note).
        nothing = self.person()
        UserSubscription.objects.filter(user=nothing).delete()
        self.stamp_user(nothing, joined, moment(day))
        body = self.chart("?range=7d")
        self.assertEqual(self.day(body, day)["new_registered_users"], 0)
        self.assertEqual(body["totals"]["new_registered_users"]["current"], 0)

    def test_the_rule_is_one_function(self):
        user = self.self_signed(moment(TODAY), moment(TODAY))
        invited = self.invited(moment(TODAY), moment(TODAY))
        ids = set(
            acquisition_growth.self_signed_teachers().values_list("pk", flat=True)
        )
        self.assertIn(user.pk, ids)
        self.assertNotIn(invited.pk, ids)

    # --- the paying line (ruling 3A) -------------------------------------

    def test_a_user_counts_once_on_the_first_day_paid(self):
        first = TODAY - timedelta(days=6)
        user = self.self_signed(moment(TODAY - timedelta(days=40)), None)
        self.paid(user, moment(first), ended=moment(first + timedelta(days=2)))
        self.paid(user, moment(first + timedelta(days=3)))
        body = self.chart("?range=30d")
        self.assertEqual(self.day(body, first)["new_paying_users"], 1)
        self.assertEqual(
            self.day(body, first + timedelta(days=3))["new_paying_users"], 0
        )
        self.assertEqual(body["totals"]["new_paying_users"]["current"], 1)

    def test_first_paid_before_the_period_is_not_new(self):
        user = self.person()
        self.paid(
            user,
            moment(TODAY - timedelta(days=80)),
            ended=moment(TODAY - timedelta(days=70)),
        )
        self.paid(user, moment(TODAY - timedelta(days=3)))
        body = self.chart("?range=30d")
        self.assertEqual(body["totals"]["new_paying_users"]["current"], 0)

    def test_only_stripe_billed_individual_plans_count(self):
        day = TODAY - timedelta(days=2)
        trial = self.person()
        self.sub(trial, self.trial_plan, moment(day))
        no_stripe = self.person()
        self.sub(no_stripe, self.standard, moment(day), stripe=False)
        license_row = self.person()
        self.sub(license_row, self.license, moment(day))
        beta = self.person()
        self.sub(beta, self.beta, moment(day))
        self.assertEqual(self.day(self.chart("?range=7d"), day)["new_paying_users"], 0)

    def test_days_before_the_subscription_history_have_no_paying_data(self):
        start = TODAY - timedelta(days=29)
        history = moment(start + timedelta(days=10), 9)
        history_from(history)
        user = self.person()
        self.paid(user, moment(start + timedelta(days=20)))
        body = self.chart("?range=30d")
        series = body["series"]
        for row in series[:11]:
            # The history's first day is not whole either.
            self.assertIsNone(row["new_paying_users"], row["date"])
        for row in series[11:]:
            self.assertIsNotNone(row["new_paying_users"], row["date"])
        self.assertEqual(
            self.day(body, start + timedelta(days=20))["new_paying_users"], 1
        )
        # The registered line is complete for every day.
        for row in series:
            self.assertEqual(row["new_registered_users"], 0)
        paying = body["totals"]["new_paying_users"]
        self.assertIsNone(paying["current"])
        self.assertIsNone(paying["previous"])
        self.assertIsNone(paying["percent_change"])
        self.assertEqual(
            body["paying_history_from"], history.isoformat().replace("+00:00", "Z")
        )

    def test_a_previous_period_touching_no_data_has_no_percent(self):
        history_from(moment(TODAY - timedelta(days=40), 0, 0))
        self.paid(self.person(), moment(TODAY - timedelta(days=2)))
        paying = self.chart("?range=30d")["totals"]["new_paying_users"]
        self.assertEqual(paying["current"], 1)
        self.assertIsNone(paying["previous"])
        self.assertIsNone(paying["percent_change"])

    def test_history_from_midnight_keeps_that_day(self):
        day = TODAY - timedelta(days=3)
        history_from(moment(day, 0, 0))
        body = self.chart("?range=7d")
        self.assertIsNone(self.day(body, day - timedelta(days=1))["new_paying_users"])
        self.assertEqual(self.day(body, day)["new_paying_users"], 0)

    # --- totals (ruling 4A) ----------------------------------------------

    def test_totals_and_percent_change(self):
        for offset in (2, 3, 4):
            self.self_signed(moment(TODAY), moment(TODAY - timedelta(days=offset)))
        for offset in (9, 10):
            self.self_signed(moment(TODAY), moment(TODAY - timedelta(days=offset)))
        registered = self.chart("?range=7d")["totals"]["new_registered_users"]
        self.assertEqual(
            registered, {"current": 3, "previous": 2, "percent_change": 50.0}
        )
        self.self_signed(moment(TODAY), moment(TODAY - timedelta(days=11)))
        registered = self.chart("?range=7d")["totals"]["new_registered_users"]
        self.assertEqual(registered["percent_change"], 0.0)

    def test_a_previous_total_of_zero_has_no_percent(self):
        self.self_signed(moment(TODAY), moment(TODAY))
        totals = self.chart("?range=7d")["totals"]
        self.assertEqual(
            totals["new_registered_users"],
            {"current": 1, "previous": 0, "percent_change": None},
        )
        self.assertEqual(
            totals["new_paying_users"],
            {"current": 0, "previous": 0, "percent_change": None},
        )

    def test_a_fall_is_negative(self):
        self.self_signed(moment(TODAY), moment(TODAY - timedelta(days=1)))
        for offset in (8, 9, 10, 11):
            self.self_signed(moment(TODAY), moment(TODAY - timedelta(days=offset)))
        registered = self.chart("?range=7d")["totals"]["new_registered_users"]
        self.assertEqual(registered["percent_change"], -75.0)

    # --- load -----------------------------------------------------------

    def test_the_queries_do_not_grow_with_the_users(self):
        def count(n):
            for i in range(n):
                user = self.self_signed(
                    moment(TODAY), moment(TODAY - timedelta(days=i % 50))
                )
                self.paid(user, moment(TODAY - timedelta(days=i % 50)))
            self.chart("?range=90d")  # warm: the first request reads more
            with CaptureQueriesContext(connection) as queries:
                self.chart("?range=90d")
            return len(queries)

        self.assertEqual(count(2), count(8))

    def test_the_weekly_credit_trends_route_stays(self):
        self.assertEqual(
            self.client.get(reverse("beta-chart-weekly-credit-trends")).status_code, 200
        )
