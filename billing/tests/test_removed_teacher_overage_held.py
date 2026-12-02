"""D1 (owner 2026-11-30, option A): a teacher removed from a license keeps the
overage the school bought them, held until they rejoin that school.

Before: remove_teacher_from_license expired EVERY live bucket through
expire_bucket, overage included, so paid overage was forfeited with an EXPIRE
ledger row.

Now (SM ruling 2026-11-30):
- OVERAGE buckets are HELD: expires_at = now (so every balance and spending
  path, which all read "expires_at null or in the future", treats them as
  unspendable), held_for_school = the license's school, and NO EXPIRE row.
  Other bucket types are expired as before.
- The Beat cleanup never expires a held bucket.
- Rejoining a license of the SAME school restores them (never expire again);
  a different school's license does not.
- A task refund whose paying bucket is held goes back into it and stays held.
- Hold and restore each leave a CREDIT_TRANSACTION audit event (existing
  action) naming the bucket, the school and the credits.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import RequestFactory
from django.utils import timezone

from audit.enums import AuditAction
from audit.models import AuditEvent
from billing.errors import EmptyWalletError
from billing.license_service import LicenseSubscriptionService
from billing.models import (
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditLedgerType,
    CreditWallet,
    InsufficientCreditsError,
    LicenseSubscription,
)
from billing.services import SubscriptionService
from billing.tasks import cleanup_expired_credit_buckets
from billing.tests.test_credit_requests import BLOCK, SEND, Fixture
from classrooms.models import School
from users.models import CustomUser, UserTypes
from users.permissions import HasCreditBalance

BLOCKS = 2


class FakeView:
    kwargs: dict = {}


class RemovedTeacherOverageHeldTests(Fixture):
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
        self.monthly = CreditBucket.objects.get(
            wallet__user=self.teacher, bucket_type=CreditBucketType.MONTHLY
        )

    def remove(self):
        with patch(SEND), patch("users.tasks.sync_user_to_mailerlite.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService.remove_teacher_from_license(
                    self.license_sub, CustomUser.objects.get(pk=self.teacher.pk)
                )

    def rejoin(self, license_sub=None):
        license_sub = license_sub or self.license_sub
        teacher = CustomUser.objects.get(pk=self.teacher.pk)
        teacher.school = license_sub.school
        teacher.save(update_fields=["school"])
        with patch(SEND), patch("users.tasks.sync_user_to_mailerlite.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService.add_teacher_to_license(
                    license_sub, teacher.email
                )

    def bucket(self, bucket=None):
        return CreditBucket.objects.get(pk=(bucket or self.overage).pk)

    def wallet(self):
        return CreditWallet.objects.get(user=self.teacher)

    def other_school_license(self):
        school = School.objects.create(name="Other School")
        admin = CustomUser.objects.create_user(
            email="other-admin@school.edu",
            password="test123",  # pragma: allowlist secret
            user_type=UserTypes.SCHOOL_ADMIN,
            school=school,
        )
        return LicenseSubscription.objects.create(
            school=school,
            admin_user=admin,
            plan=self.plan,
            billing_cycle_start=timezone.now(),
            billing_cycle_end=timezone.now() + timedelta(days=30),
            is_active=True,
            max_seats=3,
        )

    def hold_events(self, state):
        return AuditEvent.objects.filter(
            action=AuditAction.CREDIT_TRANSACTION,
            metadata__overage_hold=state,
        )

    # Removal

    def test_removal_keeps_the_overage_bucket_held_for_the_school(self):
        self.remove()
        bucket = self.bucket()
        self.assertEqual(bucket.held_for_school_id, self.school.pk)
        self.assertIsNotNone(bucket.held_at)
        self.assertFalse(bucket.is_processed)
        self.assertEqual(bucket.total_credits, BLOCKS * BLOCK)
        self.assertEqual(bucket.used_credits, 0)

    def test_held_overage_is_not_in_the_balance(self):
        self.remove()
        self.assertEqual(self.wallet().total_remaining_credits(), 0)

    def test_held_overage_cannot_be_spent(self):
        self.remove()
        with self.assertRaises(InsufficientCreditsError):
            self.wallet().consume_credits(
                amount=100,
                feature="Grading Assignment",
                task_type="grade_assignment",
                task_id="task-d1",
            )

    def test_the_balance_check_refuses_on_held_overage_alone(self):
        self.remove()
        request = RequestFactory().post("/")
        request.user = CustomUser.objects.get(pk=self.teacher.pk)
        with self.assertRaises(EmptyWalletError):
            HasCreditBalance().has_permission(request, FakeView())

    def test_no_expire_row_for_the_overage_but_the_monthly_still_expires(self):
        self.remove()
        expired = CreditLedger.objects.filter(ledger_type=CreditLedgerType.EXPIRE)
        self.assertFalse(expired.filter(bucket=self.overage).exists())
        self.assertTrue(expired.filter(bucket=self.monthly).exists())
        self.assertTrue(self.bucket(self.monthly).is_processed)
        self.assertIsNone(self.bucket(self.monthly).held_for_school_id)

    def test_the_beat_cleanup_leaves_a_held_bucket_alone(self):
        self.remove()
        cleanup_expired_credit_buckets.apply()
        bucket = self.bucket()
        self.assertFalse(bucket.is_processed)
        self.assertEqual(bucket.held_for_school_id, self.school.pk)
        self.assertFalse(
            CreditLedger.objects.filter(
                ledger_type=CreditLedgerType.EXPIRE, bucket=bucket
            ).exists()
        )

    def test_removal_leaves_an_audit_trace_of_the_hold(self):
        self.remove()
        event = self.hold_events("held").get()
        self.assertEqual(event.target_id, self.teacher.pk)
        self.assertEqual(event.school_id, self.school.pk)
        self.assertEqual(event.metadata["bucket_id"], str(self.overage.pk))
        self.assertEqual(event.metadata["credits"], BLOCKS * BLOCK)

    # Rejoining

    def test_rejoining_the_same_school_restores_it(self):
        self.remove()
        self.rejoin()
        bucket = self.bucket()
        self.assertIsNone(bucket.expires_at)
        self.assertIsNone(bucket.held_for_school_id)
        self.assertIsNone(bucket.held_at)
        overage_left = sum(
            b.remaining_credits
            for b in CreditBucket.objects.filter(
                wallet__user=self.teacher, bucket_type=CreditBucketType.OVERAGE
            )
        )
        self.assertEqual(overage_left, BLOCKS * BLOCK)

    def test_rejoining_leaves_an_audit_trace_of_the_restore(self):
        self.remove()
        self.rejoin()
        event = self.hold_events("restored").get()
        self.assertEqual(event.metadata["bucket_id"], str(self.overage.pk))
        self.assertEqual(event.metadata["credits"], BLOCKS * BLOCK)
        self.assertEqual(event.school_id, self.school.pk)

    def test_joining_another_schools_license_does_not_restore_it(self):
        self.remove()
        self.rejoin(self.other_school_license())
        bucket = self.bucket()
        self.assertEqual(bucket.held_for_school_id, self.school.pk)
        self.assertLessEqual(bucket.expires_at, timezone.now())
        self.assertFalse(self.hold_events("restored").exists())

    # Refunds

    def test_a_task_refund_into_a_held_bucket_stays_held(self):
        CreditBucket.objects.filter(pk=self.monthly.pk).update(
            used_credits=self.monthly.total_credits
        )
        self.wallet().consume_credits(
            amount=300,
            feature="Grading Assignment",
            task_type="grade_assignment",
            task_id="task-d1",
        )
        self.assertEqual(self.bucket().used_credits, 300)
        self.remove()

        SubscriptionService.refund_credits("task-d1")

        bucket = self.bucket()
        self.assertEqual(bucket.used_credits, 0)
        self.assertEqual(bucket.held_for_school_id, self.school.pk)
        self.assertEqual(
            CreditBucket.objects.filter(
                wallet__user=self.teacher, bucket_type=CreditBucketType.OVERAGE
            ).count(),
            1,
        )
        self.assertEqual(self.wallet().total_remaining_credits(), 0)

    # The school row going away

    def test_a_bucket_whose_school_is_gone_expires_normally(self):
        self.remove()
        CreditBucket.objects.filter(pk=self.overage.pk).update(held_for_school=None)
        cleanup_expired_credit_buckets.apply()
        self.assertTrue(self.bucket().is_processed)
