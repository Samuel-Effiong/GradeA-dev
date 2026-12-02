"""D3 (owner 2026-11-30, option A): a refunded subscription payment takes back
the credits it bought that are still unspent.

Before:
1. `charge.refunded` on a subscription invoice reclaimed nothing. The monthly
   grant rows carry no PaymentIntent, so `credits_granted_by_payment` saw 0
   and the refund was "money only".
2. The money side missed too. Under the pinned API version (2026-02-25.clover)
   a Charge has no `invoice` field, and a subscription BillingTransaction is
   stored by invoice id only, so `handle_refund` matched nothing and wrote a
   standalone OTHER row "for manual review".

Now (SM ruling 2026-11-30):
- The invoice is found from the charge's PaymentIntent (one Stripe read,
  InvoicePayment.list) when the charge doesn't name it, and only when nothing
  local already explains the payment.
- The money match uses it, so the subscription charge itself is marked
  refunded.
- A renewal-type subscription charge reclaims the cycle's MONTHLY grants:
  individual by the cycle's subscription row, license by the invoice's
  period. Only live buckets give credits back. A full refund takes all that
  is unspent. A partial refund takes granted x refunded / captured, rounded
  down, capped at what is unspent.
- No debt and no consumption block: spent credits stay spent.
- Plan-change (proration) charges stay money only.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from billing.models import (
    BillingInterval,
    BillingTransaction,
    BillingTransactionSource,
    BillingTransactionStatus,
    BillingTransactionType,
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditLedgerType,
    CreditWallet,
    PlanCategory,
    PlanTier,
    PlanType,
    SubscriptionPlan,
    UserSubscription,
)
from billing.payment_refunds import RefundService
from billing.tests.test_credit_requests import Fixture as LicenseFixture
from users.models import CustomUser, UserTypes

INVOICE_PAYMENTS = "stripe.InvoicePayment.list"
PI = "pi_sub_1"
INVOICE = "in_sub_1"
PAID = 1_000  # cents


def invoice_payments(invoice_id=INVOICE, start=None, end=None):
    invoice = {"id": invoice_id, "object": "invoice"}
    if start is not None:
        invoice["lines"] = {
            "data": [
                {
                    "period": {
                        "start": int(start.timestamp()),
                        "end": int(end.timestamp()),
                    }
                }
            ]
        }
    return {"data": [{"status": "paid", "invoice": invoice}]}


def charge(refunded=PAID, captured=PAID, pi=PI, **extra):
    return {
        "id": "ch_sub_1",
        "payment_intent": pi,
        "amount_refunded": refunded,
        "amount_captured": captured,
        "amount": captured,
        "currency": "usd",
        **extra,
    }


class IndividualSubscriptionRefundTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.user = CustomUser.objects.create_user(
            email="d3-teacher@billing.test",
            password="testpass123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
            is_active=True,
        )
        self.wallet, _ = CreditWallet.objects.get_or_create(user=self.user)
        CreditBucket.objects.filter(wallet=self.wallet).delete()
        self.plan = SubscriptionPlan.objects.create(
            name=PlanType.STANDARD,
            display_name="Standard",
            category=PlanCategory.INDIVIDUAL,
            tier=PlanTier.STANDARD,
            interval=BillingInterval.MONTHLY,
            monthly_credits=1_000,
            is_active=True,
        )
        self.sub = UserSubscription.objects.create(
            user=self.user,
            plan=self.plan,
            is_active=True,
            is_trial=False,
            billing_cycle_start=self.now - timedelta(days=1),
            billing_cycle_end=self.now + timedelta(days=29),
            next_credit_grant_at=self.now + timedelta(days=29),
        )
        self.bucket = self.grant(self.sub, 1_000, days=29)
        self.txn = self.charge_row(
            BillingTransactionType.INDIVIDUAL_SUBSCRIPTION_CHARGE
        )

    def grant(self, sub, amount, days):
        bucket = CreditBucket.objects.create(
            wallet=self.wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=amount,
            used_credits=0,
            expires_at=self.now + timedelta(days=days),
        )
        CreditLedger.record(
            user=self.user,
            bucket=bucket,
            ledger_type=CreditLedgerType.GRANT,
            amount=amount,
            reference="Monthly credit grant",
            metadata={"subscription_id": str(sub.id)},
        )
        return bucket

    def charge_row(self, txn_type, invoice_id=INVOICE):
        return BillingTransaction.objects.create(
            source=BillingTransactionSource.INDIVIDUAL,
            transaction_type=txn_type,
            status=BillingTransactionStatus.PAID,
            user=self.user,
            user_subscription=self.sub,
            amount_cents=PAID,
            currency="usd",
            stripe_invoice_id=invoice_id,
            occurred_at=self.now,
        )

    def spend(self, amount, bucket=None):
        CreditBucket.objects.filter(pk=(bucket or self.bucket).pk).update(
            used_credits=amount
        )

    def refund(self, payload=None, payments=None):
        with patch(
            INVOICE_PAYMENTS, return_value=payments or invoice_payments()
        ) as lookup:
            RefundService.apply(payload or charge())
        return lookup

    def used(self, bucket=None):
        return CreditBucket.objects.get(pk=(bucket or self.bucket).pk).used_credits

    def reversals(self):
        return CreditLedger.objects.filter(ledger_type=CreditLedgerType.REFUND_REVERSAL)

    def wallet_row(self):
        return CreditWallet.objects.get(pk=self.wallet.pk)

    # The money side

    def test_the_refund_marks_the_subscription_charge_and_writes_no_stray_row(self):
        self.refund()
        self.txn.refresh_from_db()
        self.assertEqual(self.txn.status, BillingTransactionStatus.REFUNDED)
        self.assertEqual(self.txn.refunded_amount_cents, PAID)
        self.assertFalse(
            BillingTransaction.objects.filter(
                transaction_type=BillingTransactionType.OTHER
            ).exists()
        )

    def test_a_partial_refund_marks_the_charge_partly_refunded(self):
        self.refund(charge(refunded=400))
        self.txn.refresh_from_db()
        self.assertEqual(self.txn.status, BillingTransactionStatus.PARTIALLY_REFUNDED)

    def test_the_invoice_is_looked_up_by_the_charges_payment_intent(self):
        lookup = self.refund()
        kwargs = lookup.call_args.kwargs
        self.assertEqual(
            kwargs["payment"], {"type": "payment_intent", "payment_intent": PI}
        )

    def test_a_charge_that_names_its_invoice_needs_no_lookup(self):
        lookup = self.refund(charge(invoice=INVOICE))
        lookup.assert_not_called()
        self.assertEqual(self.used(), 1_000)

    # The credits

    def test_a_full_refund_takes_back_every_unspent_credit(self):
        self.spend(300)
        self.refund()
        self.assertEqual(self.used(), 1_000)
        row = self.reversals().get()
        self.assertEqual((row.amount, row.bucket_id), (-700, self.bucket.pk))
        self.assertEqual(row.stripe_payment_intent_id, PI)

    def test_spent_credits_become_no_debt_and_no_block(self):
        self.spend(300)
        self.refund()
        wallet = self.wallet_row()
        self.assertEqual(wallet.refund_deficit_credits, 0)
        self.assertFalse(wallet.is_consumption_blocked)

    def test_a_partial_refund_takes_its_share(self):
        self.spend(300)
        self.refund(charge(refunded=500))
        self.assertEqual(self.used(), 800)  # 300 spent + 500 taken back

    def test_a_partial_refund_is_capped_at_what_is_unspent(self):
        self.spend(800)
        self.refund(charge(refunded=500))
        self.assertEqual(self.used(), 1_000)
        self.assertEqual(self.reversals().get().amount, -200)
        self.assertEqual(self.wallet_row().refund_deficit_credits, 0)

    def test_the_share_is_rounded_down(self):
        self.refund(charge(refunded=333))  # 1000 x 333 / 1000 = 333
        self.assertEqual(self.used(), 333)

    def test_a_second_delivery_of_the_same_refund_takes_nothing_more(self):
        self.refund(charge(refunded=500))
        self.refund(charge(refunded=500))
        self.assertEqual(self.used(), 500)
        self.assertEqual(self.reversals().count(), 1)

    def test_refunds_in_steps_add_up_to_the_cumulative_share(self):
        self.refund(charge(refunded=200))
        self.refund(charge(refunded=600))
        self.assertEqual(self.used(), 600)

    def test_a_stale_smaller_delivery_takes_nothing_back(self):
        self.refund(charge(refunded=600))
        self.refund(charge(refunded=200))
        self.assertEqual(self.used(), 600)

    def test_retain_credits_leaves_the_credits(self):
        self.refund(charge(metadata={"retain_credits": "true"}))
        self.assertEqual(self.used(), 0)
        self.txn.refresh_from_db()
        self.assertEqual(self.txn.status, BillingTransactionStatus.REFUNDED)

    def test_only_live_buckets_give_credits_back(self):
        """An annual cycle: an earlier month's bucket has expired with credits
        left, which were already lost to expiry."""
        old = self.grant(self.sub, 1_000, days=-1)
        self.refund()
        self.assertEqual(self.used(old), 0)
        self.assertEqual(self.used(), 1_000)

    def test_another_cycles_grant_is_untouched(self):
        earlier = UserSubscription.objects.create(
            user=self.user,
            plan=self.plan,
            is_active=False,
            is_trial=False,
            billing_cycle_start=self.now - timedelta(days=31),
            billing_cycle_end=self.now - timedelta(days=1),
            next_credit_grant_at=self.now - timedelta(days=1),
        )
        other = self.grant(earlier, 500, days=10)
        self.refund()
        self.assertEqual(self.used(other), 0)
        self.assertEqual(self.used(), 1_000)

    def test_a_trial_conversion_charge_reclaims_too(self):
        self.txn.delete()
        self.charge_row(BillingTransactionType.INDIVIDUAL_TRIAL_CONVERSION_CHARGE)
        self.refund()
        self.assertEqual(self.used(), 1_000)

    def test_a_plan_change_charge_stays_money_only(self):
        self.txn.delete()
        upgrade = self.charge_row(BillingTransactionType.INDIVIDUAL_UPGRADE_CHARGE)
        self.refund()
        self.assertEqual(self.used(), 0)
        upgrade.refresh_from_db()
        self.assertEqual(upgrade.status, BillingTransactionStatus.REFUNDED)

    def test_an_unknown_invoice_records_money_only_as_before(self):
        self.refund(payments=invoice_payments(invoice_id="in_someone_else"))
        self.assertEqual(self.used(), 0)
        self.assertTrue(
            BillingTransaction.objects.filter(
                transaction_type=BillingTransactionType.OTHER
            ).exists()
        )


class LicenseSubscriptionRefundTests(LicenseFixture):
    """A license invoice pays for every teacher's grant in its period."""

    def setUp(self):
        self.make_school()
        self.now = timezone.now()
        self.txn = BillingTransaction.objects.create(
            source=BillingTransactionSource.LICENSE,
            transaction_type=BillingTransactionType.LICENSE_SUBSCRIPTION_CHARGE,
            status=BillingTransactionStatus.PAID,
            license_subscription=self.license_sub,
            amount_cents=PAID,
            currency="usd",
            stripe_invoice_id=INVOICE,
            occurred_at=self.now,
        )

    def monthly(self, teacher):
        return CreditBucket.objects.get(
            wallet__user=teacher, bucket_type=CreditBucketType.MONTHLY
        )

    def refund(self, start, end, refunded=PAID):
        with patch(
            INVOICE_PAYMENTS,
            return_value=invoice_payments(start=start, end=end),
        ):
            RefundService.apply(charge(refunded=refunded))

    def test_a_full_refund_takes_back_each_teachers_unspent_credits(self):
        first = self.monthly(self.teacher)
        CreditBucket.objects.filter(pk=first.pk).update(used_credits=5_000)
        self.refund(self.now - timedelta(hours=1), self.now + timedelta(days=30))
        first.refresh_from_db()
        second = self.monthly(self.other)
        self.assertEqual(first.used_credits, first.total_credits)
        self.assertEqual(second.used_credits, second.total_credits)
        self.txn.refresh_from_db()
        self.assertEqual(self.txn.status, BillingTransactionStatus.REFUNDED)

    def test_grants_outside_the_invoice_period_are_untouched(self):
        self.refund(self.now + timedelta(days=2), self.now + timedelta(days=32))
        self.assertEqual(self.monthly(self.teacher).used_credits, 0)
        self.assertEqual(self.monthly(self.other).used_credits, 0)

    def test_a_partial_refund_lands_on_the_teachers_in_proportion(self):
        self.refund(
            self.now - timedelta(hours=1),
            self.now + timedelta(days=30),
            refunded=PAID // 2,
        )
        first = self.monthly(self.teacher)
        second = self.monthly(self.other)
        self.assertEqual(first.used_credits, first.total_credits // 2)
        self.assertEqual(second.used_credits, second.total_credits // 2)
