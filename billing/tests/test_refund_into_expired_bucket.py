"""D2 (owner 2026-11-30, option A): a refund whose paying bucket has expired
gives the teacher spendable credits.

Before: refund_credits always lowered used_credits on the bucket that paid.
When that bucket had expired, or had been retired at a renewal (is_processed,
its EXPIRE row already written), the restored credits sat in a bucket that
can never be spent.

Now (SM ruling): the refund goes into a NEW bucket of the same type. It
expires with the wallet's live bucket of that type, or at now + 30 days when
there is none. The REFUND ledger row points at the new bucket and names the
original in metadata (original_bucket_id). A live paying bucket is refunded
exactly as before.
"""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from billing.models import (
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditLedgerType,
    CreditWallet,
)
from billing.services import SubscriptionService
from users.models import CustomUser, UserTypes

FEATURE = "Grading Assignment"


class RefundIntoExpiredBucketTests(TestCase):
    def setUp(self):
        self.teacher = CustomUser.objects.create_user(
            email="d2-teacher@example.com",
            password="testpass123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
        )
        self.wallet, _ = CreditWallet.objects.get_or_create(user=self.teacher)
        self.now = timezone.now()

    def bucket(self, bucket_type=CreditBucketType.MONTHLY, total=1_000, days=30):
        return CreditBucket.objects.create(
            wallet=self.wallet,
            bucket_type=bucket_type,
            total_credits=total,
            used_credits=0,
            expires_at=self.now + timedelta(days=days),
        )

    def consume(self, amount, task_id="task-d2"):
        self.wallet.consume_credits(
            amount=amount,
            feature=FEATURE,
            task_type="grade_assignment",
            task_id=task_id,
        )

    def expire(self, bucket, processed=False):
        CreditBucket.objects.filter(pk=bucket.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1), is_processed=processed
        )

    def new_buckets(self, *old):
        return CreditBucket.objects.filter(wallet=self.wallet).exclude(
            pk__in=[b.pk for b in old]
        )

    def spendable(self):
        return CreditWallet.objects.get(pk=self.wallet.pk).total_remaining_credits()

    def refund_rows(self):
        return CreditLedger.objects.filter(ledger_type=CreditLedgerType.REFUND)

    def test_an_expired_paying_bucket_refunds_into_a_new_spendable_bucket(self):
        paid = self.bucket(days=1)
        self.consume(300)
        live = self.bucket(days=20)
        self.expire(paid)
        before = self.spendable()

        refunded = SubscriptionService.refund_credits("task-d2", reason="failed")

        self.assertEqual(refunded, 300)
        paid.refresh_from_db()
        self.assertEqual(paid.used_credits, 300)
        new = self.new_buckets(paid, live).get()
        self.assertEqual(
            (new.bucket_type, new.total_credits, new.used_credits),
            (CreditBucketType.MONTHLY, 300, 0),
        )
        self.assertEqual(new.expires_at, live.expires_at)
        self.assertEqual(self.spendable(), before + 300)

    def test_the_refund_ledger_row_points_at_the_new_bucket_and_names_the_old(self):
        paid = self.bucket(days=1)
        self.consume(300)
        live = self.bucket(days=20)
        self.expire(paid)

        SubscriptionService.refund_credits("task-d2", reason="failed")

        new = self.new_buckets(paid, live).get()
        row = self.refund_rows().get()
        self.assertEqual((row.bucket_id, row.amount), (new.pk, 300))
        self.assertEqual(row.metadata["original_bucket_id"], str(paid.pk))

    def test_a_bucket_retired_at_renewal_refunds_into_a_new_bucket(self):
        paid = self.bucket(days=1)
        self.consume(200)
        live = self.bucket(days=29)
        self.expire(paid, processed=True)

        SubscriptionService.refund_credits("task-d2")

        new = self.new_buckets(paid, live).get()
        self.assertEqual((new.total_credits, new.expires_at), (200, live.expires_at))

    def test_processed_but_not_yet_past_its_expiry_still_counts_as_expired(self):
        paid = self.bucket(days=1)
        self.consume(200)
        CreditBucket.objects.filter(pk=paid.pk).update(is_processed=True)

        SubscriptionService.refund_credits("task-d2")

        paid.refresh_from_db()
        self.assertEqual(paid.used_credits, 200)
        self.assertEqual(self.new_buckets(paid).get().total_credits, 200)

    def test_the_latest_live_bucket_of_that_type_sets_the_expiry(self):
        paid = self.bucket(days=1)
        self.consume(100)
        self.bucket(days=10)
        later = self.bucket(days=25)
        self.expire(paid)

        SubscriptionService.refund_credits("task-d2")

        new = CreditBucket.objects.filter(wallet=self.wallet, total_credits=100).get()
        self.assertEqual(new.expires_at, later.expires_at)

    def test_with_no_live_bucket_of_that_type_it_lives_thirty_days(self):
        paid = self.bucket(CreditBucketType.TRIAL, days=1)
        self.consume(100)
        self.bucket(CreditBucketType.CARRY_OVER, days=5)  # another type
        self.expire(paid)

        SubscriptionService.refund_credits("task-d2")

        new = CreditBucket.objects.get(
            wallet=self.wallet, bucket_type=CreditBucketType.TRIAL, total_credits=100
        )
        expected = timezone.now() + timedelta(days=30)
        self.assertIsNotNone(new.expires_at)
        assert new.expires_at is not None  # for mypy
        self.assertLess(abs((new.expires_at - expected).total_seconds()), 60)

    def test_a_live_bucket_that_never_expires_gives_a_bucket_that_never_expires(self):
        paid = self.bucket(CreditBucketType.MANUAL_GRANT, days=1)
        self.consume(100)
        live = CreditBucket.objects.create(
            wallet=self.wallet,
            bucket_type=CreditBucketType.MANUAL_GRANT,
            total_credits=50,
            used_credits=50,
            expires_at=None,
        )
        self.expire(paid)

        SubscriptionService.refund_credits("task-d2")

        new = self.new_buckets(paid, live).get()
        self.assertIsNone(new.expires_at)

    def test_two_charges_from_one_expired_bucket_make_one_new_bucket(self):
        paid = self.bucket(days=1)
        self.consume(100)
        self.consume(50)
        self.expire(paid)

        SubscriptionService.refund_credits("task-d2")

        new = self.new_buckets(paid).get()
        self.assertEqual(new.total_credits, 150)
        self.assertEqual(self.refund_rows().count(), 2)
        self.assertEqual(
            {r.bucket_id for r in self.refund_rows()},
            {new.pk},
        )

    def test_a_second_refund_of_the_same_task_does_nothing(self):
        paid = self.bucket(days=1)
        self.consume(100)
        self.expire(paid)
        SubscriptionService.refund_credits("task-d2")

        self.assertEqual(SubscriptionService.refund_credits("task-d2"), 0)
        self.assertEqual(self.new_buckets(paid).count(), 1)

    def test_a_live_paying_bucket_is_refunded_in_place_as_before(self):
        paid = self.bucket(days=10)
        self.consume(300)

        SubscriptionService.refund_credits("task-d2")

        paid.refresh_from_db()
        self.assertEqual(paid.used_credits, 0)
        self.assertEqual(self.new_buckets(paid).count(), 0)
        row = self.refund_rows().get()
        self.assertEqual(row.bucket_id, paid.pk)
        self.assertNotIn("original_bucket_id", row.metadata)

    def test_one_task_across_a_live_and_an_expired_bucket(self):
        expiring = self.bucket(CreditBucketType.CARRY_OVER, total=100, days=1)
        monthly = self.bucket(days=20)
        self.consume(150)  # 100 from carry-over, 50 from monthly
        self.expire(expiring)

        SubscriptionService.refund_credits("task-d2")

        monthly.refresh_from_db()
        self.assertEqual(monthly.used_credits, 0)
        new = self.new_buckets(expiring, monthly).get()
        self.assertEqual(
            (new.bucket_type, new.total_credits),
            (CreditBucketType.CARRY_OVER, 100),
        )
        # No live carry-over bucket: thirty days.
        self.assertGreater(new.expires_at, timezone.now() + timedelta(days=29))
