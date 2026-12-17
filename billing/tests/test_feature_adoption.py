"""Feature adoption analytics (owner GO 2026-12-16; plan
docs/evidence/feature-adoption/PLAN.md, rulings 1A 2B 3B 4B 5B 6B 7A, Q8 A).

GET beta-chart/feature-adoption/: four cards, the feature donut and one
adoption bar per AI feature over a window of UTC days (default the last 60
ending today), all teachers, optionally narrowed to a current plan.

    python manage.py test billing.tests.test_feature_adoption
"""

import ast
import importlib
import pathlib
import re
import uuid
from datetime import UTC, datetime, timedelta

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time

from billing.models import (
    CreditBucket,
    CreditBucketType,
    CreditUsageLog,
    CreditWallet,
    LicenseBillingMethod,
    LicenseSubscription,
    PlanCategory,
    PlanFeature,
    PlanFeatureInclusion,
    PlanFeatureKey,
    PlanTier,
    SchoolCreditAllocation,
    UserSubscription,
)
from billing.tests.test_analytics_credit_units import AdminFixture
from billing.tests.test_conversion_numbers import Plans, history_from, make_plan
from billing.tests.test_r2_beta_tallies import GRADING
from classrooms.models import School
from users.models import CustomUser, UserActivity, UserTypes

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
URL = "beta-chart-feature-adoption"

GENERATION = "Assignment Generation"
SUMMARY = "Weekly Course Summary"
ANSWERS = "Answer Extraction"
FEEDBACK = "Formatted Grade"

LABELS = {
    "Grading Assignment": "Grading",
    "Answer Extraction": "Reading student answers",
    "Assignment Extraction": "Assignment upload",
    "Assignment Generation": "AI assignment creation",
    "Lesson Generation": "AI lesson creation",
    "Formatted Grade": "Student feedback",
    "Student Summary": "Student summaries",
    "Teacher Custom AI Prompt": "Ask AI",
    "Weekly Course Summary": "Weekly course summary",
}


def days_ago(n, hour=12):
    return NOW - timedelta(days=n) + timedelta(hours=hour - 12)


@override_settings(USE_BETA_PLAN_ON_SIGNUP=False)
class Base(Plans, AdminFixture):
    def setUp(self):
        freezer = freeze_time(NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        self.sign_in_admin()
        self.make_plans()
        self.power = make_plan("POWER", PlanTier.POWER)
        # The first activity record, long before every window used here:
        # sets activity_from (3B).
        old = self.teacher("old")
        UserActivity.objects.create(user=old)
        UserActivity.objects.filter(user=old).update(timestamp=days_ago(300))

    # -- people ------------------------------------------------------------

    def paid(self, plan=None, since=None):
        """A teacher on a paid individual plan, with a wallet to charge."""
        user = self.teacher()
        self.sub(user, plan or self.standard, since or days_ago(200))
        return user

    def trial(self, ends):
        user = self.teacher()
        UserSubscription.objects.create(
            user=user,
            plan=self.standard,
            is_active=True,
            is_trial=True,
            trial_end=ends,
            billing_cycle_start=days_ago(20),
            billing_cycle_end=ends,
        )
        return user

    def licensed(self):
        if not hasattr(self, "licence"):
            school = School.objects.create(name="Adoption School")
            admin = CustomUser.objects.create_user(
                email="adoption.admin@x.example",
                password="x-Adoption-1",  # pragma: allowlist secret
                user_type=UserTypes.SCHOOL_ADMIN,
                is_active=True,
                school=school,
            )
            self.licence = LicenseSubscription.objects.create(
                school=school,
                admin_user=admin,
                plan=self.license,
                contract_months=12,
                max_seats=20,
                is_active=True,
                billing_method=LicenseBillingMethod.OFFLINE,
                billing_cycle_start=days_ago(100),
                billing_cycle_end=days_ago(-30),
            )
        user = self.teacher()
        SchoolCreditAllocation.objects.create(
            license_subscription=self.licence,
            user=user,
            monthly_allocation=8_000,
            is_active=True,
            next_credit_grant_at=days_ago(-30),
        )
        return user

    def teacher(self, tag=None):
        return self.with_wallet(super().teacher(tag))

    def with_wallet(self, user):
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

    def signed_in(self, user, when=None):
        CustomUser.objects.filter(pk=user.pk).update(last_login=when or days_ago(1))

    def used_app(self, user, when):
        UserActivity.objects.create(user=user)
        UserActivity.objects.filter(user=user, timestamp__gte=NOW).update(
            timestamp=when
        )

    def use(
        self,
        user,
        feature=GRADING,
        when=None,
        amount=2_000,
        refunded=False,
        task_id="new",
        no_user_id=False,
    ):
        """A usage row written at `when` (the log is append-only: its time
        is set by writing it then)."""
        with freeze_time(when or days_ago(2)):
            log = CreditUsageLog.build(
                wallet=user.r2_wallet,
                bucket=user.r2_bucket,
                amount=amount,
                feature=feature,
                task_id=str(uuid.uuid4()) if task_id == "new" else task_id,
            )
            if no_user_id:  # as rows written before the column existed
                log.user_id, log.user_email = None, None
            log.save()
        if refunded:
            CreditUsageLog.objects.filter(pk=log.pk).update(is_refunded=True)
        return log

    def gate(self, feature_key, *plans):
        feature, _ = PlanFeature.objects.get_or_create(
            key=feature_key, defaults={"label": feature_key, "is_gating_feature": True}
        )
        PlanFeature.objects.filter(pk=feature.pk).update(is_gating_feature=True)
        PlanFeatureInclusion.objects.filter(feature=feature).update(included=False)
        for plan in plans:
            PlanFeatureInclusion.objects.update_or_create(
                plan=plan, feature=feature, defaults={"included": True}
            )

    # -- the route ---------------------------------------------------------

    def fetch(self, **params):
        response = self.client.get(reverse(URL), params)
        self.assertEqual(response.status_code, 200, response.content[:500])
        body = response.json()
        return body.get("data", body)

    def refused(self, **params):
        response = self.client.get(reverse(URL), params)
        self.assertEqual(response.status_code, 400, response.content[:500])
        return response.content.decode()

    def bar(self, body, feature):
        (row,) = [r for r in body["feature_adoption"] if r["feature"] == feature]
        return row


class TheWindowTest(Base):
    def test_the_default_is_the_60_days_ending_today(self):
        body = self.fetch()
        self.assertEqual(
            body["window"],
            {"start_date": "2026-10-18", "end_date": "2026-12-16", "days": 60},
        )
        self.assertEqual(body["filters"], {"plan": None})

    def test_there_is_no_basis_field(self):
        # Owner 2026-12-17: `basis` is gone; every other field stays.
        for params in ({}, {"start_date": "2026-01-01", "end_date": "2026-02-28"}):
            body = self.fetch(**params)
            self.assertNotIn("basis", body)
            self.assertEqual(
                set(body),
                {
                    "window",
                    "filters",
                    "active_teachers",
                    "cards",
                    "feature_mix",
                    "feature_adoption",
                },
            )

    def test_one_date_alone_sets_the_other_60_days_away(self):
        self.assertEqual(
            self.fetch(end_date="2026-06-30")["window"]["start_date"], "2026-05-02"
        )
        self.assertEqual(
            self.fetch(start_date="2026-12-01")["window"],
            {"start_date": "2026-12-01", "end_date": "2026-12-16", "days": 16},
        )

    def test_bad_values_are_refused(self):
        for params, field in (
            ({"start_date": "2026-13-01"}, "start_date"),
            ({"start_date": "2026-12-10", "end_date": "2026-12-01"}, "start_date"),
            ({"end_date": "2026-12-17"}, "end_date"),
            ({"plan": "beta"}, "plan"),
            ({"plan": "gold"}, "plan"),
        ):
            self.assertIn(field, self.refused(**params), params)

    def test_there_is_no_cap_on_the_length(self):
        body = self.fetch(start_date="2020-01-01", end_date="2026-12-16")
        self.assertEqual(body["window"]["days"], 2542)

    def test_it_is_for_the_super_admin_only(self):
        for user_type in (UserTypes.TEACHER, UserTypes.SCHOOL_ADMIN):
            user = CustomUser.objects.create_user(
                email=f"not.admin.{user_type}@x.example",
                password="x-Adoption-1",  # pragma: allowlist secret
                user_type=user_type,
                is_active=True,
            )
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(reverse(URL)).status_code, 403)


class TheCardsTest(Base):
    def setUp(self):
        super().setUp()
        self.gate(PlanFeatureKey.AI_PROMPT_ASSIGNMENT_CREATION, self.pro)
        self.gate(PlanFeatureKey.AI_PROMPT_ANALYTICS_SUMMARY, self.pro)
        # a: active, grades and reads answers. b: active, grades. c: active,
        # no AI. d: charged automatically only, never signed in (2B).
        self.a, self.b, self.c, self.d = (self.paid() for _ in range(4))
        self.signed_in(self.a)
        self.used_app(self.b, days_ago(3))
        self.signed_in(self.c, days_ago(50))
        self.use(self.a)
        self.use(self.a, ANSWERS)
        self.use(self.b)
        self.use(self.d, SUMMARY)

    def test_card_1_is_active_teachers_who_used_ai(self):
        card = self.fetch()["cards"]["ai_usage_rate"]
        self.assertEqual(
            card, {"percent": 66.67, "teachers_using_ai": 2, "active_teachers": 3}
        )

    def test_card_2_counts_every_charge_automatic_ones_included(self):
        self.assertEqual(self.fetch()["cards"]["ai_actions"], {"total": 4})

    def test_card_2_counts_a_charge_over_two_buckets_once(self):
        self.use(self.a, FEEDBACK, task_id="split-task")  # two buckets,
        self.use(self.a, FEEDBACK, task_id="split-task")  # one moment
        self.use(self.a, FEEDBACK, task_id=None)
        self.use(self.a, FEEDBACK, task_id=None)
        self.assertEqual(self.fetch()["cards"]["ai_actions"]["total"], 4 + 3)

    def test_card_3_is_by_unique_active_teachers_with_its_label(self):
        for _ in range(5):
            self.use(self.d, SUMMARY)  # many actions, not active
        self.assertEqual(
            self.fetch()["cards"]["top_feature"],
            {
                "feature": GRADING,
                "label": "Grading",
                "teachers": 2,
                "tied_with": [],
            },
        )

    def test_card_3_lists_a_tie(self):
        self.use(self.b, ANSWERS)
        card = self.fetch()["cards"]["top_feature"]
        self.assertEqual(card["feature"], ANSWERS)  # ties broken by name
        self.assertEqual(card["teachers"], 2)
        self.assertEqual(card["tied_with"], [{"feature": GRADING, "label": "Grading"}])

    def test_card_4_averages_distinct_features_over_active_users(self):
        self.assertEqual(
            self.fetch()["cards"]["avg_features_per_teacher"],
            {"average": 1.5, "teachers_using_ai": 2},
        )

    def test_nothing_used_gives_nulls(self):
        cards = self.fetch(plan="power")["cards"]  # no Power teacher used AI
        self.assertIsNone(cards["top_feature"]["feature"])
        self.assertIsNone(cards["avg_features_per_teacher"]["average"])
        self.assertIsNone(cards["ai_usage_rate"]["percent"])  # none active

    def test_what_is_not_counted(self):
        admin = CustomUser.objects.create_user(
            email="adoption.sa@x.example",
            password="x-Adoption-1",  # pragma: allowlist secret
            user_type=UserTypes.SCHOOL_ADMIN,
            is_active=True,
        )
        self.use(self.with_wallet(admin))
        self.use(self.a, refunded=True)
        self.use(self.a, "manual_drain")
        self.use(self.a, when=days_ago(61))
        self.use(self.a, when=NOW + timedelta(hours=1))  # later today: counted
        self.assertEqual(self.fetch()["cards"]["ai_actions"]["total"], 4 + 1)

    def test_a_row_with_no_user_id_counts_through_its_wallet(self):
        self.use(self.c, no_user_id=True)
        self.assertEqual(self.fetch()["cards"]["ai_usage_rate"]["teachers_using_ai"], 3)

    def test_the_donut_follows_the_window(self):
        self.use(self.a, GENERATION, amount=4_000)
        self.use(self.a, GENERATION, amount=9_000, when=days_ago(90))
        mix = self.fetch()["feature_mix"]
        # credits: grading 4,000; creation 4,000; other (answers, summary)
        # 4,000; feedback 0; total 12,000
        self.assertEqual(mix["grading_percent"], 33.33)
        self.assertEqual(mix["creation_percent"], 33.33)
        self.assertEqual(mix["feedback_percent"], 0.0)
        self.assertEqual(mix["other_percent"], 33.33)
        self.assertEqual(mix["avg_credits_grading"], 2.0)
        self.assertEqual(mix["avg_credits_creation"], 4.0)
        self.assertNotIn("avg_tokens_grading", mix)

    def test_one_bar_per_ai_feature_with_its_approved_label(self):
        bars = self.fetch()["feature_adoption"]
        self.assertEqual({b["feature"]: b["label"] for b in bars}, LABELS)
        grading = self.bar(self.fetch(), GRADING)
        self.assertEqual(
            grading,
            {
                "feature": GRADING,
                "label": "Grading",
                "plan_gated": False,
                "teachers_used": 2,
                "eligible_teachers": 3,
                "percent": 66.67,
                "actions": 2,
            },
        )
        self.assertEqual(bars[0]["feature"], GRADING)  # highest first

    def test_a_gated_feature_counts_only_plans_that_include_it(self):
        pro = self.paid(self.pro)
        self.signed_in(pro)
        self.use(pro, GENERATION)
        bar = self.bar(self.fetch(), GENERATION)
        self.assertTrue(bar["plan_gated"])
        self.assertEqual((bar["teachers_used"], bar["eligible_teachers"]), (1, 1))
        self.assertEqual(self.bar(self.fetch(), GRADING)["eligible_teachers"], 4)

    def test_no_eligible_teachers_gives_a_null_percent(self):
        self.assertIsNone(self.bar(self.fetch(), GENERATION)["percent"])

    def test_the_plan_filter_narrows_every_number(self):
        lic = self.licensed()
        self.signed_in(lic)
        self.use(lic, FEEDBACK)
        body = self.fetch(plan="license")
        self.assertEqual(body["filters"], {"plan": "license"})
        self.assertEqual(body["active_teachers"], 1)
        self.assertEqual(body["cards"]["ai_actions"]["total"], 1)
        self.assertEqual(self.fetch(plan="standard")["active_teachers"], 3)
        self.assertEqual(self.fetch(plan="pro")["active_teachers"], 0)

    def test_a_fixed_number_of_queries(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.fetch()
            return len(queries)

        self.fetch()  # the activity heartbeat writes on the first request only
        before = count()
        for _ in range(5):
            user = self.paid()
            self.signed_in(user)
            self.use(user)
            self.use(user, ANSWERS)
        self.assertEqual(count(), before)


class WhoIsActiveTest(Base):
    """2C and 3B: access AND, in the window, a sign-in or any use."""

    def active(self, **params):
        return self.fetch(**params)["active_teachers"]

    def test_a_sign_in_a_sign_in_day_or_app_use_each_count(self):
        SignInDay = apps.get_model("users", "SignInDay")
        by_login, by_day, by_use = self.paid(), self.paid(), self.paid()
        self.signed_in(by_login)
        SignInDay.objects.create(user=by_day, day=days_ago(5).date())
        self.used_app(by_use, days_ago(7))
        self.paid()  # none of the three
        self.signed_in(self.paid(), days_ago(70))  # before the window
        self.assertEqual(self.active(), 3)

    def test_no_access_is_not_active(self):
        free = self.teacher()
        self.signed_in(free)
        beta = self.paid(self.beta)  # 5B: BETA is not access
        self.signed_in(beta)
        ended = self.trial(ends=days_ago(1))
        self.signed_in(ended)
        running = self.trial(ends=days_ago(-5))
        self.signed_in(running)
        self.assertEqual(self.active(), 1)
        self.assertEqual(self.active(plan="trial"), 1)

    def test_a_window_before_the_activity_records_uses_access_only(self):
        # Never signed in nor used the app, yet active: access alone counts.
        self.paid(since=datetime(2025, 1, 1, tzinfo=UTC))
        body = self.fetch(start_date="2026-01-01", end_date="2026-02-28")
        self.assertEqual(body["active_teachers"], 1)

    def test_a_past_window_after_the_records_is_exact(self):
        user = self.paid()
        self.used_app(user, days_ago(100))
        self.paid()  # access in September, no sign-in or use: not active
        body = self.fetch(start_date="2026-09-01", end_date="2026-09-30")
        self.assertEqual(body["active_teachers"], 1)


class ThePlanAtAPastEndDateTest(Base):
    """4B: rebuilt from paid_since / ended_at and trial dates; licenses use
    the current allocation."""

    END = {"start_date": "2026-09-01", "end_date": "2026-09-30"}

    def setUp(self):
        super().setUp()
        history_from(datetime(2026, 1, 1, tzinfo=UTC))
        self.gate(PlanFeatureKey.AI_PROMPT_ASSIGNMENT_CREATION, self.pro)

    def active_in_september(self, user):
        self.used_app(user, datetime(2026, 9, 15, tzinfo=UTC))
        return user

    def test_the_plan_then_decides_eligibility(self):
        then_pro = self.active_in_september(self.teacher())
        old = self.sub(then_pro, self.pro, days_ago(200))
        UserSubscription.objects.filter(pk=old.pk).update(
            is_active=False, ended_at=datetime(2026, 11, 1, tzinfo=UTC)
        )
        self.sub(then_pro, self.standard, datetime(2026, 11, 1, tzinfo=UTC))
        body = self.fetch(**self.END)
        self.assertEqual(self.bar(body, GENERATION)["eligible_teachers"], 1)
        # today the same teacher is on Standard: not eligible
        self.assertEqual(self.bar(self.fetch(), GENERATION)["eligible_teachers"], 0)

    def test_a_plan_that_ended_before_the_end_date_is_no_access(self):
        user = self.active_in_september(self.teacher())
        row = self.sub(user, self.standard, days_ago(200))
        UserSubscription.objects.filter(pk=row.pk).update(
            is_active=False, ended_at=datetime(2026, 8, 1, tzinfo=UTC)
        )
        self.assertEqual(self.fetch(**self.END)["active_teachers"], 0)

    def test_a_plan_that_started_after_the_end_date_is_no_access(self):
        self.active_in_september(self.paid(since=datetime(2026, 10, 5, tzinfo=UTC)))
        self.assertEqual(self.fetch(**self.END)["active_teachers"], 0)

    def test_a_trial_running_over_the_end_date_is_access(self):
        user = self.active_in_september(self.teacher())
        UserSubscription.objects.create(
            user=user,
            plan=self.standard,
            is_active=False,
            is_trial=True,
            trial_end=datetime(2026, 10, 10, tzinfo=UTC),
            billing_cycle_start=datetime(2026, 9, 20, tzinfo=UTC),
            billing_cycle_end=datetime(2026, 10, 10, tzinfo=UTC),
        )
        self.assertEqual(self.fetch(**self.END)["active_teachers"], 1)

    def test_a_license_uses_the_current_allocation(self):
        self.active_in_september(self.licensed())
        self.assertEqual(self.fetch(**self.END)["active_teachers"], 1)

    def test_before_the_history_it_still_rebuilds(self):
        user = self.paid(since=datetime(2025, 1, 1, tzinfo=UTC))
        self.used_app(user, datetime(2025, 11, 15, tzinfo=UTC))
        self.paid(since=datetime(2025, 12, 5, tzinfo=UTC))  # started after
        body = self.fetch(start_date="2025-11-01", end_date="2025-11-30")
        self.assertEqual(body["active_teachers"], 1)


class TheFeatureListTest(Base):
    """Every feature= string application code charges is either an AI feature
    or named as not one, so a new AI feature cannot be missed."""

    def test_every_charged_feature_is_classified(self):
        feature_adoption = importlib.import_module("billing.feature_adoption")

        known = set(feature_adoption.AI_FEATURES) | set(
            feature_adoption.NOT_AI_FEATURES
        )
        root = pathlib.Path(settings.BASE_DIR)
        found = {}
        for path in root.rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            if (
                rel.startswith(("docs/", ".venv", "node_modules"))
                or "/migrations/" in rel
                or re.search(r"(^|/)tests?(_|/|\.py)|/test_[^/]*\.py$", rel)
                or rel.startswith("settings")
            ):
                continue
            source = path.read_text(encoding="utf-8")
            if "feature" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.keyword) and node.arg == "feature":
                    if isinstance(node.value, ast.Constant) and isinstance(
                        node.value.value, str
                    ):
                        found[str(node.value.value)] = rel
                if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "FEATURE" for t in node.targets
                ):
                    if isinstance(node.value, ast.Constant):
                        found[str(node.value.value)] = rel
        unknown = {name: rel for name, rel in found.items() if name not in known}
        self.assertEqual(unknown, {})
        self.assertIn(GRADING, found)

    def test_the_labels_are_the_owners(self):
        feature_adoption = importlib.import_module("billing.feature_adoption")

        self.assertEqual(feature_adoption.AI_FEATURES, LABELS)

    def test_the_old_endpoint_is_unchanged(self):
        body = self.client.get(reverse("beta-chart-feature-usage-mix")).json()
        body = body.get("data", body)
        self.assertIn("avg_tokens_grading", body)
        self.assertIn("total_analytics_views", body)
        self.assertEqual(PlanCategory.LICENSE, "LICENSE")
