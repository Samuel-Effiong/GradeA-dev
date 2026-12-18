"""POST /api/v1/qa/set-credits (owner 2026-12-12): lowers an account's
spendable credits to a chosen amount. Super admins only, with no other check
(owner 2026-12-18): it answers with the time-travel switch off and with a live
Stripe key; the time-travel endpoint keeps both.

`credits` is what the account is LEFT able to spend, in AI credits. Held
credits are not touched. The removal is an EXPIRE ledger entry per bucket
plus a raised used_credits, never AI usage.
"""

import threading
import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from django.db import connection, transaction
from django.db.models import Sum
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from ai_processor.services import AIProcessor
from billing.errors import InsufficientCreditsError
from billing.holds import spendable_credits
from billing.models import (
    CONVERSION_FACTOR,
    BetaProfile,
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditLedgerType,
    CreditUsageLog,
    CreditWallet,
    UserSubscription,
)
from billing.services import SubscriptionService
from billing.testing.holds import (
    ai_ready_teacher,
    ai_response,
    call_ai,
    fresh,
    funded_wallet,
    holds,
    make_job,
)
from billing.tests_h265_user_facing_errors import make_superadmin, make_user
from users.models import UserTypes

URL = "/api/v1/qa/set-credits"
STRIPE_KEY = "billing.qa_time_travel.stripe.api_key"
TEST_KEY = "sk_test_dummy"  # pragma: allowlist secret
LIVE_KEY = "sk_live_dummy"  # pragma: allowlist secret
PROVIDER = "_AIProcessor__ai_model"


def raw(credits):
    return credits * CONVERSION_FACTOR


@contextmanager
def guards_open(flag=True, key=TEST_KEY):
    with override_settings(ENABLE_BILLING_TIME_TRAVEL=flag), patch(STRIPE_KEY, key):
        yield


def add_bucket(wallet, bucket_type, credits, days=30, used=0):
    return CreditBucket.objects.create(
        wallet=wallet,
        bucket_type=bucket_type,
        total_credits=raw(credits),
        used_credits=raw(used),
        expires_at=None if days is None else timezone.now() + timedelta(days=days),
    )


def expire_rows(wallet):
    return CreditLedger.objects.filter(
        user_id=wallet.user_id, ledger_type=CreditLedgerType.EXPIRE
    )


class SetCreditsBase(APITestCase):
    def setUp(self):
        gate = guards_open()
        gate.__enter__()
        self.addCleanup(gate.__exit__, None, None, None)
        self.admin = make_superadmin("qa-credits-admin@example.com")
        self.client.force_authenticate(self.admin)

    def set_credits(self, wallet, credits, **extra):
        return self.client.post(
            URL,
            {"user_id": str(wallet.user_id), "credits": credits, **extra},
            format="json",
        )

    def assert_untouched(self, wallet, spendable):
        self.assertEqual(spendable_credits(wallet), spendable)
        self.assertFalse(expire_rows(wallet).exists())


class AccessTests(SetCreditsBase):
    def setUp(self):
        super().setUp()
        self.wallet = funded_wallet("access@example.com", raw(50))

    def test_it_works_with_the_time_travel_switch_off(self):
        with guards_open(flag=False):
            response = self.set_credits(self.wallet, 10)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(spendable_credits(fresh(self.wallet)), raw(10))

    def test_it_works_with_a_live_stripe_key(self):
        with guards_open(key=LIVE_KEY):
            response = self.set_credits(self.wallet, 10)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(spendable_credits(fresh(self.wallet)), raw(10))

    def test_it_works_with_neither_switch_nor_test_key(self):
        """As on production: no switch, a live key, no key at all."""
        for key in (LIVE_KEY, "", None):
            with self.subTest(key=key), guards_open(flag=False, key=key):
                response = self.set_credits(self.wallet, 40)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["after"], 40.0)
                self.wallet = funded_wallet(f"again-{key}@example.com", raw(50))

    def test_time_travel_still_needs_its_switch_and_a_test_key(self):
        """A guard that the shared gate (qa_time_travel._time_travel_enabled)
        was not opened with it."""
        for flag, key in ((False, TEST_KEY), (True, LIVE_KEY), (False, LIVE_KEY)):
            with self.subTest(flag=flag, key=key), guards_open(flag=flag, key=key):
                response = self.client.post("/api/v1/qa/time-travel", {}, format="json")
                self.assertEqual(response.status_code, 404)

    def test_only_a_super_admin_may_use_it(self):
        """Unchanged: 403 for any other signed-in account, 401 signed out;
        with the switch off and a live key too."""
        with guards_open(flag=False, key=LIVE_KEY):
            self.assert_refused_unless_super_admin()

    def test_only_a_super_admin_may_use_it_with_the_switch_on(self):
        self.assert_refused_unless_super_admin()

    def assert_refused_unless_super_admin(self):
        for user_type in (UserTypes.TEACHER, UserTypes.SCHOOL_ADMIN):
            with self.subTest(user_type=user_type):
                self.client.force_authenticate(
                    make_user(f"{user_type}-qa@example.com".lower(), user_type)
                )
                response = self.set_credits(self.wallet, 10)
                self.assertEqual(response.status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.set_credits(self.wallet, 10).status_code, 401)
        self.assert_untouched(self.wallet, raw(50))


class RequestTests(SetCreditsBase):
    def setUp(self):
        super().setUp()
        self.wallet = funded_wallet("request@example.com", raw(50))

    def test_above_the_current_amount_is_refused(self):
        response = self.set_credits(self.wallet, 51)
        self.assertEqual(response.status_code, 400)
        self.assertIn("50", str(response.data))
        self.assert_untouched(self.wallet, raw(50))

    def test_a_negative_or_non_integer_amount_is_refused(self):
        for credits in (-1, 10.5, "ten", None, True):
            with self.subTest(credits=credits):
                response = self.set_credits(self.wallet, credits)
                self.assertEqual(response.status_code, 400)
        self.assert_untouched(self.wallet, raw(50))

    def test_an_unknown_user_is_refused(self):
        missing = uuid.uuid4()
        response = self.client.post(
            URL, {"user_id": str(missing), "credits": 0}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(str(missing), str(response.data))

    def test_an_account_with_no_wallet_has_nothing_to_lower(self):
        user = self.wallet.user
        CreditBucket.objects.filter(wallet=self.wallet).delete()
        CreditWallet.objects.filter(pk=self.wallet.pk).delete()
        self.assertEqual(self.set_credits(self.wallet, 0).status_code, 200)
        self.assertEqual(self.set_credits(self.wallet, 1).status_code, 400)
        self.assertFalse(CreditWallet.objects.filter(user=user).exists())


class LoweringTests(SetCreditsBase):
    def test_lower_to_a_middle_value(self):
        wallet = funded_wallet("middle@example.com", raw(50))
        response = self.set_credits(wallet, 12, reason="Low balance banner")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "user_id": str(wallet.user_id),
                "before": 50.0,
                "after": 12.0,
                "removed": 38.0,
                "on_hold": 0.0,
            },
        )
        self.assertEqual(spendable_credits(wallet), raw(12))

    def test_the_ledger_entry_says_who_and_why_without_an_email(self):
        wallet = funded_wallet("entry@example.com", raw(50))
        self.set_credits(wallet, 12, reason="Low balance banner")
        row = expire_rows(wallet).get()
        self.assertEqual(row.amount, raw(38))
        self.assertIn("38 AI credits", row.reference)
        self.assertEqual(row.metadata["source"], "qa_set_credits")
        self.assertEqual(row.metadata["adjusted_by"], str(self.admin.id))
        self.assertEqual(row.metadata["reason"], "Low balance banner")
        self.assertNotIn("@", f"{row.reference}{row.metadata}")

    def test_lower_to_zero_removes_a_part_credit_too(self):
        wallet = funded_wallet("zero@example.com", 12_345)
        response = self.set_credits(wallet, 0)
        self.assertEqual(response.data["before"], 12.345)
        self.assertEqual(response.data["after"], 0.0)
        self.assertEqual(spendable_credits(wallet), 0)

    def test_the_current_amount_changes_nothing(self):
        wallet = funded_wallet("same@example.com", raw(50))
        before = CreditLedger.objects.count()
        response = self.set_credits(wallet, 50)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["removed"], 0.0)
        self.assertEqual(CreditLedger.objects.count(), before)
        self.assert_untouched(wallet, raw(50))

    def test_buckets_empty_in_the_order_ai_work_uses_them(self):
        wallet = funded_wallet("order@example.com", 0)
        # Created in the reverse of the order they must be taken.
        overage = add_bucket(wallet, CreditBucketType.OVERAGE, 10, days=None)
        grant = add_bucket(wallet, CreditBucketType.MANUAL_GRANT, 10, days=None)
        late = add_bucket(wallet, CreditBucketType.MONTHLY, 10, days=30)
        soon = add_bucket(wallet, CreditBucketType.MONTHLY, 10, days=5)
        trial = add_bucket(wallet, CreditBucketType.TRIAL, 10)
        carry = add_bucket(wallet, CreditBucketType.CARRY_OVER, 10, days=90)
        order = [carry, trial, soon, late, grant, overage]
        for left in (55, 45, 35, 25, 15, 5):
            self.assertEqual(self.set_credits(wallet, left).status_code, 200)
            taken = 60 - left
            expected = [raw(min(10, max(0, taken - 10 * i))) for i in range(6)]
            self.assertEqual([fresh(b).used_credits for b in order], expected)

    def test_one_entry_per_bucket_touched(self):
        wallet = funded_wallet("rows@example.com", 0)
        carry = add_bucket(wallet, CreditBucketType.CARRY_OVER, 10, used=4)
        monthly = add_bucket(wallet, CreditBucketType.MONTHLY, 10)
        add_bucket(wallet, CreditBucketType.OVERAGE, 10, days=None)
        self.set_credits(wallet, 15)
        self.assertEqual(
            dict(expire_rows(wallet).values_list("bucket_id", "amount")),
            {carry.pk: raw(6), monthly.pk: raw(5)},
        )

    def test_expired_buckets_are_ignored(self):
        wallet = funded_wallet("expired@example.com", raw(20))
        old = add_bucket(wallet, CreditBucketType.CARRY_OVER, 30, days=-1)
        response = self.set_credits(wallet, 5)
        self.assertEqual(response.data["before"], 20.0)
        self.assertEqual(fresh(old).used_credits, 0)
        self.assertEqual(spendable_credits(wallet), raw(5))

    def test_credits_on_hold_are_left_alone(self):
        wallet = funded_wallet("hold@example.com", raw(50))
        job = make_job(wallet)
        holds().reserve(wallet, raw(20), job)
        response = self.set_credits(wallet, 0)
        self.assertEqual(
            (response.data["before"], response.data["on_hold"]), (30.0, 20.0)
        )
        self.assertEqual(fresh(wallet).reserved_credits, raw(20))
        self.assertEqual(fresh(wallet).total_remaining_credits(), raw(20))
        # The held work can still finish and be charged.
        holds().settle(fresh(job), raw(20))
        self.assertEqual(fresh(wallet).total_remaining_credits(), 0)


class AfterwardsTests(SetCreditsBase):
    def test_the_ledger_balances(self):
        wallet = funded_wallet("balance@example.com", 0)
        for bucket_type in (CreditBucketType.CARRY_OVER, CreditBucketType.MONTHLY):
            bucket = add_bucket(wallet, bucket_type, 20)
            CreditLedger.record(
                user=wallet.user,
                bucket=bucket,
                ledger_type=CreditLedgerType.GRANT,
                amount=bucket.total_credits,
            )
        wallet.consume_credits(raw(7), feature="Grading Assignment", task_id="t1")
        self.set_credits(wallet, 9)

        def total(ledger_type):
            return (
                CreditLedger.objects.filter(
                    user_id=wallet.user_id, ledger_type=ledger_type
                ).aggregate(total=Sum("amount"))["total"]
                or 0
            )

        left = total("GRANT") + total("CONSUME") - total("EXPIRE")
        self.assertEqual(left, raw(9))
        self.assertEqual(fresh(wallet).total_remaining_credits(), left)

    def test_it_is_not_ai_usage(self):
        """No consumption entry, usage log, plan change or intent signal."""
        teacher = ai_ready_teacher("notusage@example.com", raw(50))
        wallet = CreditWallet.objects.get(user=teacher)
        BetaProfile.objects.update_or_create(
            user=teacher,
            defaults={
                "initial_beta_credits": raw(50),
                "total_credits_used": raw(5),
                "conversion_probability": 0.25,
            },
        )

        def unrelated():
            return (
                BetaProfile.objects.filter(user=teacher).values().get(),
                UserSubscription.objects.filter(user=teacher).values().get(),
                CreditWallet.objects.filter(user=teacher)
                .values("reserved_credits", "overage_blocks_used")
                .get(),
            )

        before = unrelated()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.set_credits(wallet, 0).status_code, 200)
        self.assertEqual(unrelated(), before)
        self.assertFalse(CreditUsageLog.objects.exists())
        self.assertFalse(
            CreditLedger.objects.filter(ledger_type=CreditLedgerType.CONSUME).exists()
        )

    def test_a_later_expiry_counts_only_what_was_left(self):
        wallet = funded_wallet("expiry@example.com", raw(50))
        self.set_credits(wallet, 20)
        bucket = wallet.buckets.get()
        self.assertEqual(SubscriptionService.expire_bucket(bucket), raw(20))
        self.assertEqual(
            expire_rows(wallet).aggregate(total=Sum("amount"))["total"], raw(50)
        )

    def test_a_later_renewal_carries_over_only_what_was_left(self):
        # The plan carries over 25% of what is unused: 5 of the 20 credits
        # without the removal, a quarter of 4 with it.
        teacher = ai_ready_teacher("renewal@example.com", raw(20))
        wallet = CreditWallet.objects.get(user=teacher)
        self.set_credits(wallet, 4)
        SubscriptionService.process_rollover_and_renewal(
            UserSubscription.objects.get(user=teacher)
        )
        carried = wallet.buckets.get(bucket_type=CreditBucketType.CARRY_OVER)
        self.assertEqual(carried.total_credits, raw(1))

    def test_ai_work_is_refused_after_zero(self):
        teacher = ai_ready_teacher("refused@example.com", raw(500))
        wallet = CreditWallet.objects.get(user=teacher)
        with patch.object(
            AIProcessor, PROVIDER, return_value=ai_response(100)
        ) as provider:
            call_ai(teacher)
            provider.reset_mock()
            self.assertEqual(self.set_credits(wallet, 0).status_code, 200)
            with self.assertRaises(InsufficientCreditsError):
                call_ai(teacher)
        provider.assert_not_called()


class ConcurrentConsumeTests(TransactionTestCase):
    """Real threads and commits: a charge and the removal, released together."""

    def test_a_charge_at_the_same_moment_is_neither_lost_nor_counted_twice(self):
        wallet = funded_wallet("race@example.com", raw(50))
        admin = make_superadmin("qa-credits-race@example.com")
        barrier = threading.Barrier(2, timeout=30)
        results = {}

        def run(name, work):
            try:
                barrier.wait()
                results[name] = work()
            except Exception as exc:  # noqa: BLE001 - reported by the assert
                results[name] = exc
            finally:
                connection.close()

        def charge():
            with transaction.atomic():
                return fresh(wallet).consume_credits(
                    raw(10), feature="Grading Assignment", task_id="race"
                )

        def lower():
            client = APIClient()
            client.force_authenticate(admin)
            return client.post(
                URL, {"user_id": str(wallet.user_id), "credits": 20}, format="json"
            ).data

        with guards_open():
            threads = [
                threading.Thread(target=run, args=args)
                for args in (("charge", charge), ("lower", lower))
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(results["charge"], raw(10), results)
        self.assertEqual(results["lower"]["after"], 20.0, results)
        # Charge first: 40 left, 20 removed. Removal first: 30 removed, then
        # the charge leaves 10.
        removed = expire_rows(wallet).aggregate(total=Sum("amount"))["total"]
        self.assertEqual(removed, int(results["lower"]["removed"] * CONVERSION_FACTOR))
        self.assertIn(removed, (raw(20), raw(30)))
        self.assertEqual(
            fresh(wallet).total_remaining_credits(), raw(50) - raw(10) - removed
        )
