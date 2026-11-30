"""D14 (owner 2026-11-30): SubscriptionPlan.carry_over_max is removed.

Nothing has read it since 0046 dropped it and 0047 re-added it. Removed in
two steps (SM ruling): this batch takes it out of the model (0095, a
state-only RemoveField) and gives the still-present column a database
default of 0, so a worker on the previous release keeps working; a later
contract migration drops the column (BILL-D14 in docs/HARDENING_BACKLOG.md).

Rollover is unchanged: carry_over_percent of the unused credits, then trimmed
by max_bank.
"""

from django.core.exceptions import FieldDoesNotExist
from django.db import connection
from django.test import TestCase

from billing.models import (
    CreditWallet,
    PlanCategory,
    PlanTier,
    PlanType,
    SubscriptionPlan,
)
from users.models import CustomUser, UserTypes


def make_plan(**extra):
    return SubscriptionPlan.objects.create(
        name=PlanType.STANDARD,
        display_name="Standard",
        category=PlanCategory.INDIVIDUAL,
        tier=PlanTier.STANDARD,
        monthly_credits=1_000,
        carry_over_percent=25,
        is_active=True,
        **extra,
    )


class CarryOverMaxRemovedTests(TestCase):
    def test_the_plan_model_has_no_carry_over_max(self):
        removed: str = "carry_over_max"  # a plain str: the stubs reject the literal
        with self.assertRaises(FieldDoesNotExist):
            SubscriptionPlan._meta.get_field(removed)

    def test_a_plan_is_created_without_it_and_the_old_column_gets_zero(self):
        """Step 1 of 2: the column is still there for the previous release,
        and the database fills it."""
        plan = make_plan()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT carry_over_max FROM billing_subscriptionplan WHERE id = %s",
                [plan.pk],
            )
            self.assertEqual(cursor.fetchone()[0], 0)


class RolloverUnchangedTests(TestCase):
    def setUp(self):
        user = CustomUser.objects.create_user(
            email="d14-teacher@billing.test",
            password="testpass123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
        )
        self.wallet, _ = CreditWallet.objects.get_or_create(user=user)
        self.wallet.buckets.all().delete()

    def test_rollover_is_carry_over_percent_of_the_unused_credits(self):
        rollover, _ = self.wallet.compute_capped_rollover(make_plan(), 1_000)
        self.assertEqual(rollover, 250)

    def test_max_bank_then_trims_the_rollover(self):
        plan = make_plan(max_bank=1_100)  # monthly 1000 leaves room for 100
        rollover, meta = self.wallet.compute_capped_rollover(plan, 1_000)
        self.assertEqual(rollover, 100)
        self.assertEqual(meta["requested_rollover"], 250)
