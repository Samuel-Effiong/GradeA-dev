"""Owner 2026-12-02 (bug C): usage totals leave refunded charges out.

A refunded usage row is credits the teacher got back. These totals counted
them as used: the teacher's usage summary, the wallet's feature breakdown,
the user list's per-feature usage (its mirror), and the super admin beta
charts (cohort logs, feature mix across groups, the lead's daily usage).

    python manage.py test billing.tests.test_usage_totals_refunds
"""

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from billing.models import CreditUsageLog, CreditWallet
from billing.serializers import CreditWalletSerializer
from billing.testing.holds import ai_ready_teacher
from billing.tests.test_analytics_credit_units import AdminFixture
from billing.tests.test_r2_beta_tallies import CREATION, FEEDBACK, GRADING, set_profile

LIVE = 9_000


def charge(wallet, amount, feature, refunded=False):
    log = CreditUsageLog.record(
        wallet=wallet,
        bucket=wallet.buckets.first(),
        amount=amount,
        feature=feature,
        task_id=f"usage-{amount}-{feature}-{refunded}",
    )
    if refunded:
        CreditUsageLog.objects.filter(pk=log.pk).update(is_refunded=True)


class TeacherTotalsTests(APITestCase):
    """One paid grading charge (9,000 raw) and two refunded ones."""

    def setUp(self):
        self.teacher = ai_ready_teacher("usage.refunds@example.com", 1_000_000)
        self.wallet = CreditWallet.objects.get(user=self.teacher)
        charge(self.wallet, LIVE, GRADING)
        charge(self.wallet, 5_000, GRADING, refunded=True)
        charge(self.wallet, 4_000, CREATION, refunded=True)

    def test_the_usage_summary(self):
        api = APIClient()
        api.force_authenticate(self.teacher)
        response = api.get(reverse("subscription-credit-summary"))
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        body = body.get("data", body)
        self.assertEqual(body["total_consumed"], LIVE)
        self.assertEqual(body["consumed_by_feature"], {GRADING: LIVE})

    def test_the_wallet_feature_breakdown(self):
        breakdown = CreditWalletSerializer().get_feature_usage_breakdown(self.wallet)
        assert breakdown is not None
        self.assertEqual(breakdown[GRADING], LIVE)
        self.assertEqual(breakdown[CREATION], 0)

    def test_the_user_list_mirror_of_the_breakdown(self):
        from users.models import CustomUser
        from users.user_list import _cycle_usage

        row = (
            CustomUser.objects.filter(pk=self.teacher.pk)
            .annotate(grading=_cycle_usage(GRADING), creation=_cycle_usage(CREATION))
            .get()
        )
        self.assertEqual((row.grading, row.creation), (LIVE, 0))


class BetaChartsTests(AdminFixture):
    """The same charges on a beta teacher: 9 credits used, not 18."""

    def setUp(self):
        self.sign_in_admin()
        self.user = self.teacher()
        set_profile(
            self.user,
            joined_beta_at=timezone.now(),
            initial_beta_credits=20_000_000,
            total_credits_used=LIVE,
            credits_used_grading=LIVE,
        )
        self.charge(self.user, LIVE, GRADING)
        self.charge(self.user, 5_000, GRADING, refunded=True)
        self.charge(self.user, 4_000, FEEDBACK, refunded=True)

    def today(self, rows, key="credits"):
        date = timezone.now().date().isoformat()
        (row,) = [r for r in rows if r["date"] == date]
        return row[key]

    def test_the_cohort_charts(self):
        rows = self.get("beta-chart-daily-credit-consumption")
        self.assertEqual(self.today(rows), 9)

    def test_the_feature_mix_across_groups(self):
        body = self.get("beta-chart-feature-mix-across-groups")
        (group,) = [g for g in body["quintiles"] if g["user_count"]][:1]
        self.assertEqual(group["grading_percent"], 100.0)
        self.assertEqual(group["feedback_percent"], 0)

    def test_the_leads_daily_usage(self):
        body = self.get("analytics-intent-signal-detail", user_id=self.user.pk)
        self.assertEqual(self.today(body["daily_usage"]), 9)
