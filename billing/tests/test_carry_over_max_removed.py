"""D14 (owner 2026-11-30): SubscriptionPlan.carry_over_max is removed.

Nothing has read it since 0046 dropped it and 0047 re-added it. Removed in
two steps (SM ruling): billing defects batch 1 took it out of the model
(0095, a state-only RemoveField) and gave the still-present column a
database default of 0, so a worker on the previous release kept working.
BILL-D14 (owner GO 2026-12-03, once 0095 was live everywhere) is the
contract step: 0096 drops the column; its reverse adds it back with 0.

Rollover is unchanged: carry_over_percent of the unused credits, then trimmed
by max_bank.
"""

from django.core.exceptions import FieldDoesNotExist
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from AutoGrader.testing.rewind import OneRestorePerClass
from billing.models import (
    CreditWallet,
    PlanCategory,
    PlanTier,
    PlanType,
    SubscriptionPlan,
)
from users.models import CustomUser, UserTypes

TABLE = "billing_subscriptionplan"
COLUMN = "carry_over_max"
BEFORE_CONTRACT = "0095_held_overage_and_carry_over_max_state"
CONTRACT = "0096_drop_subscriptionplan_carry_over_max"


def column_default(table, column):
    """(is_nullable, column_default) of the column, or None when the
    database has no such column."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        return cursor.fetchone()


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

    def test_the_column_is_gone_from_the_database(self):
        """Step 2 of 2 (BILL-D14): the contract migration dropped it."""
        self.assertIsNone(column_default(TABLE, COLUMN))
        make_plan()  # a plan still saves without it


class CarryOverMaxContractMigrationTests(OneRestorePerClass, TransactionTestCase):
    """BILL-D14: 0096 drops the column (database only; the model lost it in
    0095), and its reverse adds it back as 0095 left it: NOT NULL, database
    default 0. Runs the real migrations on the test database; only billing
    moves, every other app stays at its leaf. Each test migrates to the
    state it needs and reads no rows, so the class restores once, at its
    end (AutoGrader.testing.rewind)."""

    @classmethod
    def restore_schema(cls):
        executor = MigrationExecutor(connection)
        executor.migrate(list(executor.loader.graph.leaf_nodes()))

    def migrate_billing_to(self, name):
        executor = MigrationExecutor(connection)
        others = [
            node for node in executor.loader.graph.leaf_nodes() if node[0] != "billing"
        ]
        executor.migrate([("billing", name), *others])

    def test_reverse_adds_it_back_with_zero_and_forward_drops_it_again(self):
        self.migrate_billing_to(BEFORE_CONTRACT)
        self.assertEqual(column_default(TABLE, COLUMN), ("NO", "0"))
        # PositiveIntegerField's own check comes back too.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = %s::regclass AND contype = 'c' "
                "AND pg_get_constraintdef(oid) LIKE %s",
                [TABLE, f"%{COLUMN}%"],
            )
            self.assertEqual(
                [row[0] for row in cursor.fetchall()],
                [f"CHECK (({COLUMN} >= 0))"],
            )
        self.migrate_billing_to(CONTRACT)
        self.assertIsNone(column_default(TABLE, COLUMN))

    def test_dropping_an_already_dropped_column_is_harmless(self):
        """DROP COLUMN IF EXISTS: an environment where the column is
        already gone migrates without error."""
        self.migrate_billing_to(BEFORE_CONTRACT)
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}")
        self.migrate_billing_to(CONTRACT)
        self.assertIsNone(column_default(TABLE, COLUMN))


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
