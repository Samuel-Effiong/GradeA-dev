"""D1 label (owner 2026-11-30, option A): a held overage bucket shows its own
status, "held", not "expired".

A removed teacher's paid overage is held for the school (expires_at = now,
held_for_school set). It is not expired: it comes back when the teacher
rejoins that school. So every bucket serializer:
- returns status "held" (checked before "expired"),
- returns is_expired False and is_held True,
and once restored the bucket shows its normal status again.

Balances and available counts still leave a held bucket out.
"""

from unittest.mock import patch

from billing.license_service import LicenseSubscriptionService
from billing.models import CreditBucket, CreditBucketType, CreditWallet
from billing.serializers import (
    BUCKET_STATUSES,
    CarryOverHistorySerializer,
    CreditBucketSerializer,
    ManualGrantBucketSerializer,
    OverageStatusSerializer,
)
from billing.tests.test_credit_requests import BLOCK, SEND, Fixture
from users.models import CustomUser

BLOCKS = 2
STATUS_SERIALIZERS = (
    CreditBucketSerializer,
    CarryOverHistorySerializer,
    ManualGrantBucketSerializer,
)


class HeldBucketStatusTests(Fixture):
    def setUp(self):
        self.make_school()
        with patch(SEND):
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService._grant_overage_offline(
                    self.license_sub,
                    performed_by=self.super_admin,
                    total_blocks=BLOCKS,
                    allocations={str(self.teacher.pk): BLOCKS},
                )
        self.overage = CreditBucket.objects.get(
            wallet__user=self.teacher, bucket_type=CreditBucketType.OVERAGE
        )

    def remove(self):
        with patch(SEND), patch("users.tasks.sync_user_to_mailerlite.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService.remove_teacher_from_license(
                    self.license_sub, CustomUser.objects.get(pk=self.teacher.pk)
                )

    def rejoin(self):
        teacher = CustomUser.objects.get(pk=self.teacher.pk)
        teacher.school = self.license_sub.school
        teacher.save(update_fields=["school"])
        with patch(SEND), patch("users.tasks.sync_user_to_mailerlite.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService.add_teacher_to_license(
                    self.license_sub, teacher.email
                )

    def bucket(self):
        return CreditBucket.objects.get(pk=self.overage.pk)

    def wallet(self):
        return CreditWallet.objects.get(user=self.teacher)

    def spend_all(self):
        CreditBucket.objects.filter(pk=self.overage.pk).update(
            used_credits=BLOCKS * BLOCK
        )

    def data(self, serializer):
        return serializer(self.bucket()).data

    # Held

    def test_a_held_bucket_shows_status_held_everywhere(self):
        self.remove()
        for serializer in STATUS_SERIALIZERS:
            with self.subTest(serializer=serializer.__name__):
                self.assertEqual(self.data(serializer)["status"], "held")

    def test_a_held_bucket_is_held_not_expired(self):
        self.remove()
        for serializer in STATUS_SERIALIZERS:
            with self.subTest(serializer=serializer.__name__):
                data = self.data(serializer)
                self.assertIs(data["is_held"], True)
                self.assertIs(data["is_expired"], False)

    def test_held_is_one_of_the_documented_statuses(self):
        self.assertIn("held", BUCKET_STATUSES)

    # Restored

    def test_a_restored_bucket_shows_its_normal_status_again(self):
        self.remove()
        self.rejoin()
        for serializer in STATUS_SERIALIZERS:
            with self.subTest(serializer=serializer.__name__):
                data = self.data(serializer)
                self.assertEqual(data["status"], "active")
                self.assertIs(data["is_held"], False)
                self.assertIs(data["is_expired"], False)

    def test_a_restored_bucket_spent_to_zero_is_exhausted(self):
        self.remove()
        self.rejoin()
        self.spend_all()
        for serializer in STATUS_SERIALIZERS:
            with self.subTest(serializer=serializer.__name__):
                self.assertEqual(self.data(serializer)["status"], "exhausted")

    # Spent before removal: nothing to hold, closed as before

    def test_a_spent_bucket_is_not_held_and_shows_expired(self):
        self.spend_all()
        self.remove()
        for serializer in STATUS_SERIALIZERS:
            with self.subTest(serializer=serializer.__name__):
                data = self.data(serializer)
                self.assertEqual(data["status"], "expired")
                self.assertIs(data["is_held"], False)
                self.assertIs(data["is_expired"], True)

    # Counts and totals leave held out

    def test_held_overage_is_not_counted_as_available(self):
        self.remove()
        wallet = self.wallet()
        self.assertEqual(wallet.total_remaining_credits(), 0)
        self.assertEqual(
            OverageStatusSerializer(wallet).data["current_overage_balance"], 0
        )

    def test_restored_overage_is_counted_again(self):
        self.remove()
        self.rejoin()
        self.assertEqual(
            OverageStatusSerializer(self.wallet()).data["current_overage_balance"],
            BLOCKS * BLOCK,
        )
