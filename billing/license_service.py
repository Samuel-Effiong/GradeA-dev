"""
LicenseSubscriptionService

Handles all business logic for institutional License subscriptions.

A License subscription is a school-level subscription that covers multiple teachers.
Each teacher gets an individual credit allocation from their school's license,
but cannot modify billing settings themselves. The school admin manages the license.

Key principles:
- One License per school
- Each teacher gets individual CreditWallet (NOT shared)
- Each teacher gets SchoolCreditAllocation (tracks their monthly allocation)
- Teachers are independent (one's exhausted credits don't affect others)
- All logic isolated from SubscriptionService (for Individual subscriptions)
"""

import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Dict, List, Optional

from dateutil.relativedelta import relativedelta  # type: ignore
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, models, transaction
from django.db.models import F, Q
from django.template.loader import render_to_string
from django.utils import timezone

from audit.enums import AuditAction, ReasonCode
from AutoGrader.dispatch import safe_delay
from AutoGrader.error_messages import describe_user_error, stripe_error_label
from AutoGrader.reason_codes import CodedError, coded_entry
from AutoGrader.tasks import send_email_task
from billing.errors import BillingRequestError
from billing.license_admins import is_license_admin
from classrooms.models import School
from users.admin_power import holds_admin_power
from users.mailerlite_service import queue_sync
from users.models import CustomUser, RegistrationMethod, UserTypes
from users.services import generate_temporary_password
from users.utils import is_business_email, is_exempt_email_domain

from . import departed_share_refund, license_stripe_mutation
from .billing_transaction_service import BillingTransactionService
from .context import clear_license_invitation_context, set_license_invitation_context
from .imports import stripe
from .locks import lock_wallet_first
from .models import (  # CONVERSION_FACTOR,; UserSubscription,
    CONVERSION_FACTOR,
    BillingTransactionMethod,
    BillingTransactionSource,
    BillingTransactionStatus,
    BillingTransactionType,
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditLedgerType,
    CreditWallet,
    LicenseBillingMethod,
    LicenseBillingRecord,
    LicenseBillingRecordType,
    LicenseOverageOfflineRequest,
    LicenseOverageOfflineRequestStatus,
    LicenseOveragePurchaseIntent,
    LicenseOveragePurchaseStatus,
    LicenseStripeMutationOperation,
    LicenseSubscription,
    PlanCategory,
    PlanTier,
    SchoolCreditAllocation,
    StripeSubscriptionStatus,
    SubscriptionPlan,
)
from .overage_pricing import assert_overage_price_in_sync
from .refresh_timing import allocation_anchor, grants_owed, latest_monthly_point
from .refresh_timing import monthly_bucket_expiry as grace_expiry
from .refresh_timing import next_monthly_grant, refresh_due_by

logger = logging.getLogger(__name__)

_DEFAULT_LICENSE_BILLING_METHOD: str = str(LicenseBillingMethod.STRIPE)


def _close_credit_requests(license_sub: LicenseSubscription) -> None:
    """Epic B1c (STEP0_PLAN A2, A4, A5, A7): the license ended, so every open
    credit request on it closes, in the caller's transaction."""
    from . import credit_requests

    credit_requests.close_open_requests(
        license_sub, reason=credit_requests.LICENSE_ENDED
    )


def sync_teachers_under_license_to_mailerlite(license_sub: LicenseSubscription) -> None:
    """
    Re-syncs every teacher still allocated under `license_sub` to MailerLite.

    Call this after flipping a LicenseSubscription's is_active flag, or
    changing its plan - either one alters what get_active_subscription()
    and subscription_tier return for every teacher under it, so their
    MailerLite fields go stale unless re-synced explicitly.

    user__is_active=True is a safety net for teachers an admin has since
    deactivated - same rule queue_sync() applies for a single user (see
    users/mailerlite_service.py). License-invited teachers are active
    immediately, so this no longer excludes an "invited but not yet
    activated" cohort.
    """
    from users.tasks import sync_user_to_mailerlite

    teacher_ids = license_sub.allocations.filter(
        is_active=True, user__is_active=True
    ).values_list("user_id", flat=True)
    for user_id in teacher_ids:
        safe_delay(sync_user_to_mailerlite, str(user_id))


class IndividualSubscriptionConflictError(Exception):
    """Raised when a teacher has an active individual subscription and cannot
    be added to a license
    """

    pass


#: What a school admin is told when the teacher they add has an active
#: individual subscription (H-85). One fixed sentence: no address, and no
#: mention of a subscription, which would tell any admin who types an
#: address that its owner pays for a plan. The log line beside each raise
#: gives support the reason, by id.
TEACHER_HAS_INDIVIDUAL_SUBSCRIPTION = (
    "This teacher can't be added to your school yet. "
    "Please ask them to contact support."
)


class LicenseRequestError(ValueError):
    """A license request the caller can fix (seat count, plan choice, admin).

    A ValueError subclass so every existing `except ValueError` caller and
    test keeps working, but distinct from a bare ValueError: API layers
    turn THIS into a 400 with its message, while any other ValueError is a
    programming error and must stay a loud 500.
    """


class LicenceTeachersRefused(CodedError, LicenseRequestError):
    """A coded refusal of a whole add-teachers request, before anything is
    written (QA catalogue E1, Epic A S7d): LICENCE_INACTIVE or
    LICENCE_SEATS_EXCEEDED. Still a LicenseRequestError for every existing
    handler."""


#: _get_or_invite_teacher's refusals whose texts ARE the approved catalogue
#: texts (the add-teachers fix and H-78, carried byte-identical from beta).
#: The raise sites keep their literals so the merge-down stays trivial; the
#: code is chosen from them here (pinned through the real paths by
#: billing/tests/test_s7d_licence_teacher_codes.py).
TEACHER_OTHER_ROLE_TEXT = "This email can't be added as a teacher."
TEACHER_OTHER_SCHOOL_TEXT = "This teacher already belongs to another school."


def _not_business_text(email):
    return f"Email {email} is not a business email. Only business emails are allowed."


def teacher_failure(exc, email):
    """The coded per-teacher failure (QA catalogue E2) for what adding one
    teacher raised. Anything not recognised is TEACHER_ADD_FAILED; its own
    text never reaches the result."""
    if isinstance(exc, IndividualSubscriptionConflictError):
        # H-85: no address and no reason. The raise's own log line gives
        # support the reason, by id.
        return CodedError(ReasonCode.TEACHER_CANNOT_JOIN_YET)
    if isinstance(exc, ValueError):
        text = str(exc)
        if text == _not_business_text(email):
            return CodedError(
                ReasonCode.TEACHER_EMAIL_NOT_BUSINESS, params={"email": email}
            )
        if text == TEACHER_OTHER_ROLE_TEXT:
            return CodedError(ReasonCode.TEACHER_EMAIL_OTHER_ROLE)
        if text == TEACHER_OTHER_SCHOOL_TEXT:
            return CodedError(ReasonCode.TEACHER_IN_OTHER_SCHOOL)
    return CodedError(ReasonCode.TEACHER_ADD_FAILED)


class LicenseSubscriptionService:
    """
    Service for managing institutional License subscriptions.

    All operations are atomic and include comprehensive audit logging.
    """

    # Fixed monthly AI-credit allowance granted to a license's admin_user
    # (school admin), separate from teacher allocations. School admins
    # cannot grade/perform AI tasks themselves, but their dashboard uses AI
    # to generate analytics, which requires credits the same way any other
    # AI feature does.

    ADMIN_ANALYTICS_CREDITS_DISPLAY = 5_000
    ADMIN_ANALYTICS_CREDITS_RAW = 5_000 * CONVERSION_FACTOR

    _OVERAGE_LOCK_TIMEOUT_SECONDS = 30
    # Defensive cap against a fat-finger/typo purchase, per purchase. D5
    # (owner 2026-11-30): school admins have no overage LIMIT, and the plan's
    # max_overage_blocks never applies to a license. This guard stays at 1000
    # (owner 2026-11-30); None would lift it everywhere it is read.
    MAX_BLOCKS_PER_PURCHASE: Optional[int] = 1000

    @staticmethod
    def _is_superadmin_actor(user) -> bool:
        return bool(user.is_superuser and user.user_type == UserTypes.SUPER_ADMIN)

    @staticmethod
    def _is_license_school_admin_actor(license_sub: LicenseSubscription, user) -> bool:
        # D8 (owner 2026-11-30): any active school admin of the license's
        # school, not only the named admin_user.
        return is_license_admin(license_sub, user)

    @staticmethod
    def _overage_eligible_allocations_q(license_sub: LicenseSubscription):
        """
        Q object selecting SchoolCreditAllocation rows eligible to receive
        overage blocks under this license: every regular teacher
        allocation, PLUS the license's own admin_user's analytics
        allocation (is_admin_allocation=True) — the admin can buy overage
        for their own analytics allocation same as for any teacher. No
        OTHER admin-flagged allocation ever qualifies, since a license has
        exactly one admin_user.

        Shared by every place that validates or grants overage
        (_validate_overage_purchase_request, _grant_overage_offline, the
        Stripe checkout-completed webhook, and
        approve_overage_offline_request) so the eligibility rule can't
        drift between them.
        """
        return models.Q(is_admin_allocation=False) | models.Q(
            is_admin_allocation=True, user_id=license_sub.admin_user_id
        )

    @staticmethod
    def _validate_overage_purchase_request(
        license_sub: LicenseSubscription, allocations: dict, total_blocks: int
    ) -> None:
        """
        Shared, read-only validation used by both branches BEFORE any lock
        is taken or any Stripe call is made. Raises ValueError on any
        problem. Does not check per-teacher activity under lock — callers
        that mutate state must re-validate that under select_for_update()
        themselves, since a teacher's status can change between this check
        and the actual grant.
        """
        if not license_sub.is_active:
            raise BillingRequestError("License is not active.")

        if total_blocks <= 0:
            raise BillingRequestError("total_blocks must be a positive integer.")

        limit = LicenseSubscriptionService.MAX_BLOCKS_PER_PURCHASE
        if limit is not None and total_blocks > limit:
            raise BillingRequestError(
                f"total_blocks ({total_blocks}) exceeds the maximum of "
                f"{limit} blocks "
                f"per purchase. Split this into multiple purchases if needed."
            )

        if not allocations:
            raise BillingRequestError("allocations cannot be empty.")

        for teacher_id, blocks in allocations.items():
            if not isinstance(blocks, int) or blocks <= 0:
                raise BillingRequestError(
                    f"Invalid block count for teacher {teacher_id}: {blocks!r}."
                )

        allocated_sum = sum(allocations.values())
        if allocated_sum != total_blocks:
            raise BillingRequestError(
                f"Sum of allocated blocks ({allocated_sum}) must equal "
                f"total_blocks ({total_blocks})."
            )

        plan = license_sub.plan
        if not plan.overage_block_price or plan.overage_block_price <= 0:
            raise ValueError("This plan has no overage pricing configured.")
        if not plan.overage_block_size or plan.overage_block_size <= 0:
            raise ValueError("This plan has no overage block size configured.")

        teacher_ids = list(allocations.keys())
        active_ids = {
            str(uid)
            for uid in SchoolCreditAllocation.objects.filter(
                LicenseSubscriptionService._overage_eligible_allocations_q(license_sub),
                license_subscription=license_sub,
                user_id__in=teacher_ids,
                is_active=True,
            ).values_list("user_id", flat=True)
        }
        missing = {str(t) for t in teacher_ids} - active_ids
        if missing:
            raise BillingRequestError(
                f"Teachers not active under this license: {', '.join(sorted(missing))}"
            )

        # LAST, deliberately: this one reaches Stripe. Everything above is
        # a local check, and a request that is going to be rejected for a
        # bad allocation or an inactive teacher should be rejected cheaply
        # with a message that says so — not spend a Stripe call first and
        # then fail with a pricing error that explains nothing.
        #
        # Every school overage path — Stripe checkout, offline request and
        # the quote each one returns — is priced from
        # `plan.overage_block_price`, while Stripe charges whatever
        # `stripe_overage_price_id` says. Measured drift between the two
        # had schools quoted 897 and charged 1200. Refuse rather than
        # quote a number we would not honour. See billing/overage_pricing.
        assert_overage_price_in_sync(plan)

    @staticmethod
    def _resolve_effective_price(
        license_sub, new_plan, custom_price_cents=None, remove_custom_price=False
    ):
        old_effective_price = (
            license_sub.custom_price_cents or license_sub.plan.price_cents
        )

        if remove_custom_price:
            # Remove custom price; use plan default
            new_effective_price = new_plan.price_cents
            new_custom_price_cents = None
        elif custom_price_cents is not None:
            # Use provided custom price
            new_effective_price = custom_price_cents
            new_custom_price_cents = custom_price_cents
        else:
            # Keep existing custom setting (if any) or use plan default
            if license_sub.custom_price_cents is not None:
                new_effective_price = license_sub.custom_price_cents
                new_custom_price_cents = license_sub.custom_price_cents
            else:
                new_effective_price = new_plan.price_cents
                new_custom_price_cents = None

        return old_effective_price, new_effective_price, new_custom_price_cents

    @staticmethod
    def validate_license_plan(plan: SubscriptionPlan) -> None:
        """
        Validates that a plan is suitable for License subscriptions.

        Args:
            plan: SubscriptionPlan to validate

        Raises:
            ValueError: If plan is not configured for LICENSE category
        """
        if plan.category != PlanCategory.LICENSE:
            raise LicenseRequestError(
                f"Plan {plan.name} has category={plan.category}, "
                f"but only LICENSE plans are allowed for license subscriptions."
            )

        if plan.monthly_credits is None or plan.monthly_credits == 0:
            raise LicenseRequestError(
                f"License plan {plan.name} must define monthly_credits. "
                f"Custom/contact-sales plans cannot be activated directly."
            )

        if plan.tier == PlanTier.STANDARD:
            raise LicenseRequestError(
                "Standard Grader tier is not available under License subscription"
            )

    @staticmethod
    def check_seat_capacity(
        *,
        existing_license: Optional[LicenseSubscription],
        teacher_emails: Optional[List[str]],
        max_seats: int,
        carry_forward_teachers: bool,
    ) -> tuple[set, list]:
        """Split the requested teachers into (carried forward, genuinely new)
        and refuse the request if together they exceed max_seats.

        Teachers carried forward from the school's current license are
        matched by email against teacher_emails, so a teacher listed in both
        is counted (and processed) once. Shared by create_license_subscription
        and the Stripe checkout, so an impossible seat count is refused
        before the school pays, not in the webhook after.

        Every address is compared lower-cased and counted once (H-58): the
        same teacher listed twice, or listed again under a differently-cased
        stored address when carried forward, is one seat.

        Raises:
            LicenseRequestError: no seats (H-59: refused here so the Stripe
                checkout refuses it before payment, not the webhook after),
                or more teachers than seats.
        """
        if max_seats <= 0:
            raise LicenseRequestError("max_seats must be a positive integer")

        carry_forward_emails: set = set()
        if existing_license and carry_forward_teachers:
            carried_user_ids = existing_license.allocations.filter(
                is_active=True, is_admin_allocation=False
            ).values_list("user_id", flat=True)
            carry_forward_emails = {
                email.strip().lower()
                for email in CustomUser.objects.filter(
                    id__in=list(carried_user_ids)
                ).values_list("email", flat=True)
            }

        genuinely_new_emails = [
            e
            for e in LicenseSubscriptionService.normalize_teacher_emails(teacher_emails)
            if e not in carry_forward_emails
        ]

        total_requested = len(carry_forward_emails) + len(genuinely_new_emails)
        if total_requested > max_seats:
            seats = f"{max_seats} seat{'' if max_seats == 1 else 's'}"
            added = (
                f"{total_requested} teacher{'' if total_requested == 1 else 's'} "
                f"{'was' if total_requested == 1 else 'were'} added"
            )
            if carry_forward_emails:
                added += (
                    f" ({len(carry_forward_emails)} carried over from the current "
                    f"license + {len(genuinely_new_emails)} new)"
                )
            raise LicenseRequestError(
                f"This license has {seats}, but {added}. "
                "Remove a teacher or increase max seats."
            )

        return carry_forward_emails, genuinely_new_emails

    @staticmethod
    def normalize_teacher_emails(teacher_emails: Optional[List[str]]) -> List[str]:
        """Lower-cased, stripped, blanks dropped, each address once, in the
        order given - so one teacher is only ever counted as one seat."""
        return list(
            dict.fromkeys(
                e.strip().lower() for e in (teacher_emails or []) if e and e.strip()
            )
        )

    @staticmethod
    def teacher_account_for_email(email: str) -> Optional[CustomUser]:
        """The account for `email`, matched case-insensitively: an address
        stored with capitals ("T@x.edu") is the same person as "t@x.edu",
        and must not get a second account. An exact match wins if legacy
        rows differ only by case."""
        return (
            CustomUser.objects.filter(email=email).first()
            or CustomUser.objects.filter(email__iexact=email).order_by("email").first()
        )

    @staticmethod
    def validate_admin_user(admin_user: CustomUser, school: School) -> None:
        """
        Validates that admin_user is authorized to manage licenses for the school.

        admin_user is not just a bookkeeping field: it decides who receives
        the school's admin credit allocation, whose email is reported as the
        school's billing contact, and who may request/approve overage. So it
        has to be someone who actually belongs to the school.

        Membership is required, not merely "not contradicted". This used to
        only reject an admin_user whose school was set AND different, which
        let any user with school=None through - a SUPER_ADMIN is exactly
        that, so a superadmin could name themselves as a school's license
        admin, divert that school's admin credit allocation to their own
        wallet, and (see IsSchoolAdminOrSuperAdmin.has_object_permission)
        displace the school's real admin.

        Args:
            admin_user: User being named as the license's managing admin
            school: School the license belongs to

        Raises:
            ValueError: If admin_user is not authorized
        """
        if admin_user.user_type == UserTypes.STUDENT:
            raise LicenseRequestError(
                "Student users cannot manage license subscriptions."
            )

        # A superadmin is platform staff, not a tenant member. They create
        # and administer licenses through their own elevated permissions and
        # never need to be named as the license's admin_user to do so.
        if admin_user.user_type == UserTypes.SUPER_ADMIN or admin_user.is_superuser:
            raise LicenseRequestError(
                f"User {admin_user.email} is a super admin and cannot be set "
                f"as the license admin for school {school.name}. Name a school "
                "admin belonging to that school instead."
            )

        if admin_user.school_id is None:
            raise LicenseRequestError(
                f"User {admin_user.email} does not belong to any school and "
                f"cannot manage licenses for school {school.name}."
            )

        if admin_user.school_id != school.id:
            raise LicenseRequestError(
                f"User {admin_user.email} is not authorized to manage "
                f"licenses for school {school.name}."
            )

    @staticmethod
    def resolve_admin_user(school: School, admin_user=None) -> CustomUser:
        """Return the user who should manage `school`'s license.

        A license belongs to a school, and a school already knows who its
        admin is - so the caller shouldn't have to tell us, and getting it
        wrong shouldn't be possible. When admin_user is omitted this derives
        it from the school; when one IS supplied (a school with several
        admins may legitimately designate which of them holds billing) it's
        still put through validate_admin_user().

        Ordering mirrors the "first admin" convention the school list and
        detail views already use (classrooms/views.py), with one addition:
        an active admin outranks an inactive one. A school admin who was
        invited but hasn't completed registration yet is a real, expected
        state - schools are onboarded before they buy - so inactive admins
        are still eligible rather than skipped; they're just not preferred
        over someone who can actually sign in today.

        Raises:
            ValueError: If admin_user is invalid, or the school has no
                school admin to fall back on.
        """
        if admin_user is not None:
            LicenseSubscriptionService.validate_admin_user(admin_user, school)
            return admin_user

        resolved = (
            CustomUser.objects.filter(school=school, user_type=UserTypes.SCHOOL_ADMIN)
            .order_by("-is_active", "date_joined")
            .first()
        )

        if resolved is None:
            raise LicenseRequestError(
                f"School {school.name} has no school admin, so there is "
                "nobody to manage its license. Create the school's admin "
                "first (POST /schools/create_with_admin/), then create the "
                "license."
            )

        # Belt and braces: the derived user goes through exactly the same
        # gate an explicitly-passed one does, so the two paths can never
        # drift apart in what they accept.
        LicenseSubscriptionService.validate_admin_user(resolved, school)
        return resolved

    @staticmethod
    def _rollover_and_grant_monthly_bucket(
        teacher: CustomUser,
        wallet: CreditWallet,
        plan: SubscriptionPlan,
        grant_amount: int,
        new_expiry,
        now,
        reference: str,
        metadata: dict,
    ) -> CreditBucket:
        """
        Expires whichever MONTHLY bucket is CURRENTLY ACTIVE for the teacher
        (rolling over its unused balance per `plan`'s carry_over rules), then
        creates a fresh MONTHLY bucket with `grant_amount` credits expiring
        at `new_expiry`.

        Deliberately looks up the bucket by "currently active"
        (expires_at IS NULL OR expires_at > now) rather than "already
        expired" (expires_at <= now). The latter is only safe when the
        caller is guaranteed to run AFTER the natural cycle end (true for
        the Stripe/Celery renewal path) — it is NOT safe for a superadmin
        renewing an offline license EARLY, where the current bucket is
        still live. Using the expired-only filter there would silently
        skip rollover and leave the teacher holding both the old live
        bucket and a new one simultaneously (a double-grant). This version
        is safe for both callers.

        H-181: the wallet row is locked BEFORE the bucket, the order
        consume_credits uses (billing/locks.py); the callers hold the
        licence row (or, for the monthly refresh, update it) first, so the
        order is licence, wallet, bucket. None of the three callers holds a
        bucket lock before calling this.
        """
        wallet = lock_wallet_first(wallet)
        current_bucket = (
            wallet.buckets.select_for_update()
            .filter(bucket_type=CreditBucketType.MONTHLY, is_processed=False)
            .order_by("-created_at")
            .first()
        )

        if current_bucket:
            unused = max(0, current_bucket.total_credits - current_bucket.used_credits)
            if unused > 0:
                rollover_amount, cap_meta = wallet.compute_capped_rollover(
                    plan, unused, monthly_amount=grant_amount, now=now
                )
                if rollover_amount > 0:
                    expiry = now + relativedelta(
                        months=1 * plan.carry_over_expiry_months
                    )
                    carry_bucket = CreditBucket.objects.create(
                        wallet=wallet,
                        bucket_type=CreditBucketType.CARRY_OVER,
                        total_credits=rollover_amount,
                        used_credits=0,
                        expires_at=expiry,
                    )
                    CreditLedger.record(
                        user=teacher,
                        bucket=carry_bucket,
                        ledger_type=CreditLedgerType.GRANT,
                        amount=rollover_amount,
                        reference=f"Rollover — {reference}",
                        metadata={**metadata, "previous_unused": unused, **cap_meta},
                    )
                elif cap_meta["requested_rollover"] > 0:
                    # Ids only: the teacher's email here was a BE-A-04 PII
                    # leak (Epic A S3, SM ruling).
                    logger.info(
                        "License rollover fully suppressed by max_bank for "
                        "teacher %s: requested %d (%s).",
                        teacher.id,
                        cap_meta["requested_rollover"],
                        cap_meta,
                    )

            current_bucket.expires_at = now
            current_bucket.is_processed = True
            current_bucket.save(
                update_fields=["expires_at", "is_processed", "updated_at"]
            )

        new_bucket = CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=grant_amount,
            used_credits=0,
            expires_at=new_expiry,
        )
        CreditLedger.record(
            user=teacher,
            bucket=new_bucket,
            ledger_type=CreditLedgerType.GRANT,
            amount=grant_amount,
            reference=reference,
            metadata=metadata,
        )
        return new_bucket

    @staticmethod
    def _grant_admin_allocation(
        license_sub: LicenseSubscription,
    ) -> SchoolCreditAllocation:
        """
        Grants the license's admin_user their own fixed, recurring
        analytics-only credit allocation, so their dashboard's AI-generated
        analytics have credits to draw from — school admins can't grade or
        run other AI teacher features, but the dashboard shown to them
        still calls AI to build those analytics.

        Reuses SchoolCreditAllocation/CreditBucket/CreditLedger exactly as
        teacher allocations do, which is what makes this allocation "just
        work" with the existing monthly-refresh task
        (process_license_monthly_credit_refreshes), contract renewal
        (process_license_renewal / process_offline_renewal — both iterate
        every active allocation generically), and the overage-purchase
        endpoints (purchase_teacher_overage / grant_manual_teacher_overage
        both validate beneficiaries purely via an active
        SchoolCreditAllocation row under the license) with no further code
        changes needed in any of those paths.

        Marked is_admin_allocation=True so it is excluded from:
          - LicenseSubscription.teacher_count / seats_remaining
          - active_teacher_count wherever it's computed (license_views.py,
            serializers.py)
          - the monthly_allocation overwrite in change_license_plan /
            update_license_plan (this allowance is fixed, not tied to plan)
          - LicenseSubscription.total_credits_consumed increments (see
            billing/signals.py: update_license_consumption)

        Idempotent: safe to call multiple times for the same license (e.g.
        to backfill an existing license created before this feature
        existed) — reuses get_or_create on the (license_subscription, user)
        unique-together pair and only ever creates one CreditBucket/GRANT
        per allocation. Deliberately NOT called from
        process_license_renewal / process_offline_renewal: those methods
        already iterate every currently-active allocation and would grant
        this SAME allocation a second time in the same renewal cycle if
        this method both created it AND the iteration below picked it up —
        backfilling a pre-existing license is therefore a separate,
        explicit action (e.g. a one-off management command), not something
        that happens implicitly as a side effect of a renewal.

        Args:
            license_sub: The license subscription whose admin should be
                granted the allowance. Uses license_sub.admin_user.

        Returns:
            SchoolCreditAllocation: The admin's allocation (existing or
                newly created).
        """

        admin_user = license_sub.admin_user
        now = timezone.now()
        next_refresh = now + relativedelta(months=1)
        raw_amount = LicenseSubscriptionService.ADMIN_ANALYTICS_CREDITS_RAW

        # Ensure the admin has a CreditWallet (should already exist via
        # users/signals.py on account creation, but defensive).
        wallet, _ = CreditWallet.objects.get_or_create(user=admin_user)

        allocation, created = SchoolCreditAllocation.objects.get_or_create(
            license_subscription=license_sub,
            user=admin_user,
            defaults={
                "monthly_allocation": raw_amount,
                "is_active": True,
                "is_admin_allocation": True,
                "next_credit_grant_at": next_refresh,
                "grant_anchor_at": now,
            },
        )

        if not created:
            if allocation.is_active:
                # Already active — nothing to do. Do NOT create another
                # bucket/ledger entry here; the normal monthly-refresh /
                # renewal machinery is what grants subsequent cycles.
                logger.debug(
                    "Admin allocation for license %s (admin %s) already "
                    "active — skipping duplicate grant.",
                    license_sub.id,
                    admin_user.id,
                )
                return allocation

            # Reactivating a previously deactivated admin allocation (e.g.
            # the license was cancelled and is being reinstated).
            allocation.is_active = True
            allocation.is_admin_allocation = True
            allocation.monthly_allocation = raw_amount
            allocation.next_credit_grant_at = next_refresh
            allocation.grant_anchor_at = now
            allocation.save(
                update_fields=[
                    "is_active",
                    "is_admin_allocation",
                    "monthly_allocation",
                    "next_credit_grant_at",
                    "grant_anchor_at",
                    "updated_at",
                ]
            )

            logger.info(
                "Reactivated admin analytics allocation for license %s (admin %s)",
                license_sub.id,
                admin_user.id,
            )

        # Create the initial MONTHLY bucket for the admin's allowance
        monthly_bucket = CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=raw_amount,
            used_credits=0,
            expires_at=grace_expiry(next_refresh, license_sub.billing_cycle_end),
        )

        CreditLedger.record(
            user=admin_user,
            bucket=monthly_bucket,
            ledger_type=CreditLedgerType.GRANT,
            amount=raw_amount,
            reference=(
                f"Admin analytics allocation for LICENSE subscription {license_sub.id}"
            ),
            metadata={
                "license_subscription_id": str(license_sub.id),
                "allocation_id": str(allocation.id),
                "grant_type": "LICENSE_ADMIN_ANALYTICS",
                "display_amount": LicenseSubscriptionService.ADMIN_ANALYTICS_CREDITS_DISPLAY,
                "raw_amount": raw_amount,
            },
        )

        # Reset overage counter for the new cycle, mirroring teacher
        # enrollment (_enrollment_teacher_internal) for consistency
        wallet.overage_blocks_used = 0
        wallet.save(update_fields=["overage_blocks_used", "updated_at"])

        logger.info(
            "Granted admin analytics allocation (%d display credits) to %s "
            "for license %s",
            LicenseSubscriptionService.ADMIN_ANALYTICS_CREDITS_DISPLAY,
            admin_user.id,
            license_sub.id,
        )

        return allocation

    @staticmethod
    def _invite_and_enroll_one_teacher(
        license_sub: LicenseSubscription,
        school: School,
        admin_user: CustomUser,
        email: str,
    ) -> dict:
        """
        Full enroll for ONE teacher — resolve/create + invite (best-effort,
        deferred email) + SchoolCreditAllocation creation under
        license_sub. NEVER raises; every failure mode is captured and
        returned so every caller (create_license_subscription,
        add_teachers_batch) gets a UNIFORM result shape rather than each
        maintaining its own slightly different try/except (which is how
        this bug family accumulated in the first place — one code path,
        one place to get it right).

        Returns:
            dict: {"email": str, "successful": bool,
                   "teacher_id": str | None, "error": str | None}
        """
        try:
            teacher = LicenseSubscriptionService._get_or_invite_teacher(
                email, school, admin_user, raise_on_conflict=True
            )
            if teacher is None:
                # Only reachable if raise_on_conflict=False, which we
                # never pass here — defensive, not expected in practice.
                return {
                    "email": email,
                    "successful": False,
                    "teacher_id": None,
                    "error": "Teacher could not be resolved or created.",
                }

            LicenseSubscriptionService._enroll_teacher_internal(license_sub, teacher)
            return {
                "email": email,
                "successful": True,
                "teacher_id": str(teacher.id),
                "error": None,
            }
        except (IndividualSubscriptionConflictError, ValueError) as exc:
            # Class and ids only, never the refusal's text (H-78): the
            # not-business refusal carries the address. (The
            # individual-subscription refusal did too, until H-85 made it
            # one neutral sentence.) Each refusal logs its own ids-only line.
            logger.warning(
                "Skipped enrolling a teacher in license %s (school %s): %s",
                license_sub.id,
                school.id,
                type(exc).__name__,
            )
            return {
                "email": email,
                "successful": False,
                "teacher_id": None,
                "error": str(exc),
            }
        except Exception as exc:
            logger.error(
                "Unexpected error enrolling a teacher in license %s (school %s): %s",
                license_sub.id,
                school.id,
                type(exc).__name__,
                exc_info=True,
            )
            return {
                "email": email,
                "successful": False,
                "teacher_id": None,
                "error": describe_user_error(
                    exc,
                    fallback_message=(
                        "We couldn't enroll this teacher. Please try again."
                    ),
                ),
            }

    @staticmethod
    def _carry_forward_teacher_allocations(
        old_license: LicenseSubscription,
        new_license: LicenseSubscription,
    ) -> list:
        """
        Re-enrolls every currently-active, non-admin teacher from
        old_license into new_license, used when a superadmin replaces a
        school's license — without this, a teacher whose allocation still
        points at the old (about-to-be-deactivated) license would
        silently lose all billing/grading access (see
        resolve_user_billing_context, which filters on
        license_subscription__is_active=True).

        Goes through _enroll_teacher_internal directly (NOT
        _invite_and_enroll_one_teacher) since these are already-onboarded
        CustomUser objects, not raw emails — no invitation email should
        be sent. _enroll_teacher_internal already handles rolling over
        any still-unexpired MONTHLY bucket into a CARRY_OVER bucket, so
        no separate rollover call is needed here.

        NEVER raises; mirrors _invite_and_enroll_one_teacher's per-item
        try/except so one teacher's failure doesn't abort the whole
        batch. Returns the same result shape (plus a "carried_forward"
        marker) so it can be concatenated with invite results into a
        single enrollment_results list.

        Returns:
            list[dict]: [{"email": str, "successful": bool,
                          "teacher_id": str | None, "error": str | None,
                          "carried_forward": True}, ...]
        """
        carried_user_ids = old_license.allocations.filter(
            is_active=True, is_admin_allocation=False
        ).values_list("user_id", flat=True)
        carried_teachers = CustomUser.objects.filter(id__in=list(carried_user_ids))

        results = []
        for teacher in carried_teachers:
            try:
                LicenseSubscriptionService._enroll_teacher_internal(
                    new_license, teacher
                )
                results.append(
                    {
                        "email": teacher.email,
                        "successful": True,
                        "teacher_id": str(teacher.id),
                        "error": None,
                        "carried_forward": True,
                    }
                )
            except (IndividualSubscriptionConflictError, ValueError) as exc:
                logger.warning(
                    "Failed to carry forward teacher %s from license %s " "to %s: %s",
                    teacher.id,
                    old_license.id,
                    new_license.id,
                    type(exc).__name__,
                )
                results.append(
                    {
                        "email": teacher.email,
                        "successful": False,
                        "teacher_id": None,
                        "error": str(exc),
                        "carried_forward": True,
                    }
                )
            except Exception as exc:
                logger.error(
                    "Unexpected error carrying forward teacher %s from "
                    "license %s to %s: %s",
                    teacher.id,
                    old_license.id,
                    new_license.id,
                    type(exc).__name__,
                    exc_info=True,
                )
                results.append(
                    {
                        "email": teacher.email,
                        "successful": False,
                        "teacher_id": None,
                        "error": describe_user_error(
                            exc,
                            fallback_message=(
                                "We couldn't carry this teacher's access "
                                "forward to the new license. They may need "
                                "to be re-added manually."
                            ),
                        ),
                        "carried_forward": True,
                    }
                )
        return results

    @staticmethod
    @transaction.atomic
    def create_license_subscription(
        school: School,
        plan: SubscriptionPlan,
        admin_user: Optional[CustomUser] = None,
        teacher_emails: Optional[List[str]] = None,
        contract_months: int = 12,
        max_seats: int = 0,
        custom_price_cents: Optional[int] = None,
        is_active: bool = True,
        auto_renew: bool = True,
        billing_method: str = _DEFAULT_LICENSE_BILLING_METHOD,
        carry_forward_teachers: bool = True,
    ) -> LicenseSubscription:
        """
        Creates a new License subscription for a school.

        This is a comprehensive operation that:
        1. Validates the plan and admin user
        2. Validates contract_months (must be 9, 10, or 12)
        3. Creates the LicenseSubscription with the correct billing period
        4. Creates SchoolCreditAllocations for specified teachers (seat cap enforced)
        5. Initializes CreditWallets for teachers (if they don't exist)
        6. Creates MONTHLY credit buckets for each teacher
        7. Deactivates any conflicting INDIVIDUAL subscriptions
        8. Logs the entire operation

        Args:
            school: School receiving the license
            plan: LICENSE category plan
            admin_user: User managing the license. Optional - when omitted,
                the school's own admin is resolved (see resolve_admin_user).
                Pass one only to designate a specific admin at a school that
                has several.
            teacher_emails: Optional list of teacher emails to enroll immediately
            contract_months: Billing period length (9, 10, or 12). Default 12.
            max_seats: Maximum number of teacher seats; must be positive
                (check_seat_capacity refuses 0).
            carry_forward_teachers: If this school already has an active
                license, re-enroll its currently-active teachers (and the
                admin's analytics allocation stays untouched — a fresh
                one is always granted below) under the new license with
                no invitation email, instead of silently stranding them
                on the about-to-be-deactivated old license. Default True;
                pass False for an intentional clean-slate replacement.

        Returns:
            LicenseSubscription: The newly created license

        Raises:
            ValueError: If plan or admin validation fails, or contract_months is invalid
            School.DoesNotExist: If school doesn't exist
        """
        # 1. Validate inputs. admin_user may be omitted - the school's own
        # admin is then used, which is what it should be in every ordinary
        # case anyway.
        LicenseSubscriptionService.validate_license_plan(plan)
        admin_user = LicenseSubscriptionService.resolve_admin_user(school, admin_user)

        now = timezone.now()
        # Use contract_months to compute the billing window (e.g. 12 months for annual)
        billing_end = now + relativedelta(months=contract_months)

        # 2. Check for existing active license (only one per school) — a
        # plain read, looked up early (before any mutation) so it can
        # inform both the carry-forward set and the combined seat check
        # below.
        existing_license = LicenseSubscription.objects.filter(
            school=school, is_active=True
        ).first()

        # Rejects the WHOLE creation rather than truncating — since this
        # method is @transaction.atomic, raising here leaves the old license
        # untouched and active.
        carry_forward_emails, genuinely_new_emails = (
            LicenseSubscriptionService.check_seat_capacity(
                existing_license=existing_license,
                teacher_emails=teacher_emails,
                max_seats=max_seats,
                carry_forward_teachers=carry_forward_teachers,
            )
        )

        if existing_license:
            logger.warning(
                "School %s already has active license subscription %s. "
                "Deactivating old license before creating new one.",
                school.id,
                existing_license.id,
            )

            # Auto-reject any PENDING offline overage requests against
            # the license about to be deactivated — otherwise they'd sit
            # PENDING forever and only fail confusingly later when a
            # superadmin tries to approve them against an inactive
            # license (see the inactive-license auto-reject branch in
            # approve_overage_offline_request). Uses
            # reject_overage_offline_request (not that inline branch)
            # because it notifies the school admin, which is desired
            # here — they need to know to re-request under the new
            # license.
            pending_overage_requests = list(
                existing_license.overage_offline_requests.filter(
                    status=LicenseOverageOfflineRequestStatus.PENDING
                )
            )
            for pending_request in pending_overage_requests:
                try:
                    LicenseSubscriptionService.reject_overage_offline_request(
                        pending_request,
                        performed_by=admin_user,
                        rejection_reason=(
                            "Automatically rejected: a new license "
                            "subscription was created for this school, "
                            "replacing the license this overage request "
                            "was against. Please submit a new offline "
                            "overage request under the new license if "
                            "still needed."
                        ),
                    )
                except Exception as exc:
                    # Never let a stale/racy overage request block
                    # license creation — log and continue, same
                    # defensive posture as the per-teacher enrollment
                    # loop below.
                    logger.error(
                        "Failed to auto-reject pending overage request %s "
                        "while replacing license %s: %s",
                        pending_request.id,
                        existing_license.id,
                        type(exc).__name__,
                        exc_info=True,
                    )

            existing_license.is_active = False
            existing_license.save(update_fields=["is_active", "updated_at"])
            _close_credit_requests(existing_license)

        # 3. Create the LicenseSubscription
        license_sub = LicenseSubscription.objects.create(
            school=school,
            admin_user=admin_user,
            plan=plan,
            contract_months=contract_months,
            max_seats=max_seats,
            billing_cycle_start=now,
            billing_cycle_end=billing_end,
            is_active=True,
            auto_renew=auto_renew,
            custom_price_cents=custom_price_cents,
            total_credits_consumed=0,
            billing_method=billing_method,
        )

        logger.info(
            "Created LicenseSubscription %s for school %s with plan %s "
            "(contract: %d months, max_seats: %s, billing cycle: %s to %s)",
            license_sub.id,
            school.name,
            plan.name,
            contract_months,
            max_seats if max_seats > 0 else "unlimited",
            now,
            billing_end,
        )

        # 4. Grant the admin their own fixed analytics-credit allocation.
        # Deliberately NOT wrapped in a try/except (unlike the per-teacher
        # loop below) — a failure here should fail the whole license
        # creation rather than silently leave the admin without any
        # credits for their dashboard's AI-generated analytics.
        LicenseSubscriptionService._grant_admin_allocation(license_sub)

        enrollment_results = []

        # Carry forward active teachers from the old license (if any,
        # and not opted out) BEFORE the new-invite loop, so that loop
        # only ever processes genuinely_new_emails — teachers already
        # carried forward never receive a duplicate enrollment or an
        # invitation email.
        if existing_license and carry_forward_teachers and carry_forward_emails:
            enrollment_results.extend(
                LicenseSubscriptionService._carry_forward_teacher_allocations(
                    existing_license, license_sub
                )
            )

        for email in genuinely_new_emails:
            enrollment_results.append(
                LicenseSubscriptionService._invite_and_enroll_one_teacher(
                    license_sub, school, admin_user, email
                )
            )

        successful_count = sum(1 for r in enrollment_results if r["successful"])
        failed_results = [r for r in enrollment_results if not r["successful"]]

        if failed_results:
            logger.error(
                "License %s creation: %d/%d teacher invitations FAILED.",
                license_sub.id,
                len(failed_results),
                len(enrollment_results),
            )

        # Transient, non-persisted summary attached to this in-memory
        # instance only — lets BOTH callers (the OFFLINE view branch,
        # and the STRIPE webhook handler) report or log exactly what
        # happened per teacher, without changing this method's return
        # type (which must stay a bare model instance — the
        # DRF-serializer call site depends on that contract).
        license_sub._teacher_enrollment_results = {
            "successful": successful_count,
            "failed": len(failed_results),
            "errors": [
                {"email": r["email"], "error": r["error"]} for r in failed_results
            ],
        }

        logger.info(
            "LicenseSubscription %s creation complete. Enrolled %d/%d "
            "requested teachers.",
            license_sub.id,
            successful_count,
            len(enrollment_results),
        )

        return license_sub

    @staticmethod
    @transaction.atomic
    def _get_or_invite_teacher(
        email: str,
        school: School,
        admin_user: CustomUser,
        raise_on_conflict: bool = False,
    ) -> CustomUser | None:
        """
        Find an existing teacher by email, or create an active teacher account
        with a temporary password and email them a login link.

        Raises ValueError if email is invalid, teacher belongs to a different school,
        or the email is already used by a non-teacher account
        """

        email = email.strip().lower()
        if not email:
            raise BillingRequestError("Teacher email is required")

        # 1. Business email validation
        if not is_exempt_email_domain(email) and not is_business_email(email):
            error_msg = f"Email {email} is not a business email. Only business emails are allowed."
            logger.warning("Not a business email: teacher not enrolled.")
            if raise_on_conflict:
                raise BillingRequestError(error_msg)
            return None

        # Check if user with this email already exists, whatever its case
        user = LicenseSubscriptionService.teacher_account_for_email(email)

        if user:
            # 2. Validate user type
            if user.user_type != UserTypes.TEACHER:
                # Generic on purpose (SM ruling): naming the account's role
                # told any school admin what kind of account an arbitrary
                # address has on the platform. The log carries ids only.
                error_msg = "This email can't be added as a teacher."
                logger.warning("User %s is not a teacher: not enrolled.", user.id)
                if raise_on_conflict:
                    raise BillingRequestError(error_msg)
                return None

            # H-203, THE PRINCIPLE (users/admin_power.py): this road sets a
            # fresh password and mails it to an account that has never signed
            # in, so it proves only control of a mailbox. An account that holds
            # admin power and was never verified, or that was switched off after
            # it verified (H-202), gets no password and no mail: the answer for
            # an email that cannot be added, nothing written, no seat used.
            # Before the school and subscription checks, so it tells a school
            # admin nothing about the row.
            if (holds_admin_power(user) and user.email_verified_at is None) or (
                user.email_verified_at is not None and not user.is_active
            ):
                error_msg = "This email can't be added as a teacher."
                logger.warning(
                    "User %s may not be invited by licence: not enrolled.", user.id
                )
                if raise_on_conflict:
                    raise BillingRequestError(error_msg)
                return None

            # 3. School validation. Before the subscription check (H-78): another
            # school's teacher's billing status is not this admin's to learn.
            if user.school and user.school != school:
                # Generic on purpose: naming the other school told any school
                # admin which school an arbitrary address belongs to (a
                # cross-tenant disclosure). The log carries ids only.
                error_msg = "This teacher already belongs to another school."
                logger.warning(
                    "Teacher %s belongs to school %s, not %s: not enrolled.",
                    user.id,
                    user.school_id,
                    school.id,
                )
                if raise_on_conflict:
                    raise BillingRequestError(error_msg)
                return None

            # 4. Check for active individual subscription
            has_individual_sub = user.subscriptions.filter(is_active=True).exists()

            if has_individual_sub:
                logger.warning(
                    "Teacher %s has an individual subscription: not enrolled.",
                    user.id,
                )
                if raise_on_conflict:
                    raise IndividualSubscriptionConflictError(
                        TEACHER_HAS_INDIVIDUAL_SUBSCRIPTION
                    )
                return None

            # Associate the teacher with the school if they don't have one
            if not user.school:
                user.school = school
                user.save(update_fields=["school"])

            # 5. If the teacher still hasn't logged in and set their own
            # password, ALWAYS (re-)send the login email with a fresh
            # temporary password. Once must_change_password is False
            # they've already onboarded, so re-adding them here is just
            # the school-attach above - no reset, no resend.
            if user.must_change_password:
                # A fresh password every resend: the previous one's plaintext
                # can't be recovered from the stored hash to put in this
                # email, so there's nothing to reuse.
                generated_password = generate_temporary_password(user)
                user.set_password(generated_password)
                user.must_change_password = True
                user.save(update_fields=["password", "must_change_password"])

                LicenseSubscriptionService._send_teacher_invitation(
                    user, school, admin_user, generated_password
                )

            return user

        try:
            # Create new teacher account, active immediately - a
            # license-invited teacher logs straight in with the temporary
            # password below, no activation link/token to click through
            # first (unlike self-registration/student/school-admin invites,
            # which this change does not touch).
            set_license_invitation_context(True)
            user = CustomUser.objects.create(
                email=email,
                user_type=UserTypes.TEACHER,
                school=school,
                is_active=True,
                registration_method=RegistrationMethod.EMAIL,
            )

            # Generate a real password so the teacher can log in (and so the
            # forced-change flow below has something to force them off of),
            # instead of set_unusable_password() leaving them with no way to
            # ever authenticate.
            generated_password = generate_temporary_password(user)
            user.set_password(generated_password)
            user.must_change_password = True
            user.save()
        finally:
            clear_license_invitation_context()

        # Send invitation email
        LicenseSubscriptionService._send_teacher_invitation(
            user, school, admin_user, generated_password
        )
        return user

    @staticmethod
    def _send_teacher_invitation(
        teacher: CustomUser,
        school: School,
        admin_user: CustomUser,
        generated_password: str,
    ) -> None:

        frontend_domain = settings.FRONTEND_DOMAIN
        login_url = f"https://{frontend_domain}/login"

        merge_data = {
            "title": f"You have been added to {school.name} as a teacher",
            "name": teacher.get_full_name() or "Teacher",
            "top_content": (
                f"{admin_user.get_full_name()} has invited you to teach at {school.name}.\n\n"
                "Your account is ready - log in below with your email and the "
                f"temporary password: {generated_password}"
            ),
            "bottom_content": "",
            # Shared merge key with the school-admin invite email
            # (classrooms/serializers.py) on this same template - the key
            # name is the CTA button's merge tag, so it stays "activation_url"
            # even though it now points at the login page.
            "activation_url": login_url,
            "current_year": timezone.now().year,
            "support_email": settings.SUPPORT_EMAIL,
        }

        teacher_email = teacher.email
        teacher_id = teacher.id
        school_name = school.name

        def _dispatch():
            try:
                send_email_task.delay(
                    subject=f"Invitation to teach at {school_name}",
                    message="",
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[teacher_email],
                    html_message=None,
                    template_id="ynrw7gy0ye2l2k8e",
                    merge_data=merge_data,
                )
                logger.info(
                    "Queued teacher invitation email to teacher %s for school %s.",
                    teacher_id,
                    school_name,
                )
            except Exception:
                logger.exception(
                    "Failed to queue teacher invitation email to teacher %s for "
                    "school %s. The teacher account/allocation were still "
                    "created successfully — this can be resolved by "
                    "re-inviting the same email via add-teachers.",
                    teacher_id,
                    school_name,
                )

        transaction.on_commit(_dispatch)

    @staticmethod
    def _enroll_teacher_internal(
        license_sub: LicenseSubscription, teacher: CustomUser
    ) -> SchoolCreditAllocation:
        """
        Internal method to enroll a single teacher in a license.

        Handles:
        1. Creating SchoolCreditAllocation
        2. Ensuring CreditWallet exists
        3. Computing capped grant based on global consumption cap
        4. Creating MONTHLY bucket (capped amount)
        5. Deactivating conflicting INDIVIDUAL subscriptions
        6. Rollover from previous MONTHLY bucket if transitioning
        7. Audit logging

        Args:
            license_sub: License to enroll teacher into
            teacher: Teacher to enroll

        Returns:
            SchoolCreditAllocation: The created allocation

        Raises:
            ValueError: If allocation already exists or teacher validation fails
        """

        license_sub = LicenseSubscription.objects.select_for_update().get(
            pk=license_sub.pk
        )

        if teacher.school != license_sub.school:
            logger.warning(
                "Teacher %s belongs to school %s, not licence %s's school %s: "
                "not enrolled.",
                teacher.id,
                teacher.school_id,
                license_sub.id,
                license_sub.school_id,
            )
            raise BillingRequestError(
                f"Teacher {teacher.email} does not belong to school "
                f"{license_sub.school.name}. Cannot enroll."
            )

        # 4. Check for and handle existing INDIVIDUAL subscriptions
        active_individual_sub = teacher.subscriptions.filter(is_active=True).exists()
        if active_individual_sub:
            logger.warning(
                "Teacher %s has an individual subscription: not enrolled.",
                teacher.id,
            )
            raise IndividualSubscriptionConflictError(
                TEACHER_HAS_INDIVIDUAL_SUBSCRIPTION
            )

        now = timezone.now()

        # 1. Check if teacher is already enrolled
        existing = SchoolCreditAllocation.objects.filter(
            license_subscription=license_sub, user=teacher
        ).first()

        if existing and existing.is_active:
            logger.warning(
                "Teacher %s is already actively enrolled in license %s. Skipping.",
                teacher.id,
                license_sub.id,
            )
            return existing

        # 1b. Enforce max_seats cap (skip cap check if this is a reactivation)
        if not (existing and not existing.is_active):
            seats_remaining = license_sub.seats_remaining
            if seats_remaining is not None and seats_remaining <= 0:
                logger.warning(
                    "License %s is at its seat limit of %s: teacher %s not "
                    "enrolled.",
                    license_sub.id,
                    license_sub.max_seats,
                    teacher.id,
                )
                raise BillingRequestError(
                    f"License {license_sub.id!r} for school {license_sub.school.name!r} "
                    f"has reached its seat limit of {license_sub.max_seats!r}. "
                    f"Upgrade the license or remove an existing teacher to enroll a new one."
                )

        # 2. Create or reactivate allocation
        allocation, created = SchoolCreditAllocation.objects.get_or_create(
            license_subscription=license_sub,
            user=teacher,
            defaults={
                "monthly_allocation": license_sub.plan.monthly_credits,
                "is_active": True,
            },
        )

        if not created and not allocation.is_active:
            # Reactivating a previously removed teacher
            allocation.is_active = True
            allocation.monthly_allocation = license_sub.plan.monthly_credits
            allocation.save(
                update_fields=["is_active", "monthly_allocation", "updated_at"]
            )
            logger.info(
                "Reactivated teacher %s in license %s",
                teacher.id,
                license_sub.id,
            )
        elif created:
            logger.info(
                "Enrolled teacher %s in license %s with allocation %d credits",
                teacher.id,
                license_sub.id,
                allocation.monthly_allocation,
            )

        queue_sync(teacher)

        # D1: overage this school held when the teacher left comes back.
        LicenseSubscriptionService._restore_held_overage(license_sub, teacher)

        # 3. Ensure teacher's CreditWallet exists
        wallet, wallet_created = CreditWallet.objects.get_or_create(user=teacher)
        if wallet_created:
            logger.info("Created CreditWallet for teacher %s", teacher.id)

        max_seats = license_sub.max_seats

        if max_seats == 0:
            # Unlimited seats - no cap, grant full allocation
            grant_amount = allocation.monthly_allocation
            total_budget = None
            consumed = None
        else:
            total_budget = max_seats * license_sub.plan.monthly_credits
            consumed = license_sub.total_credits_consumed
            remaining_budget = total_budget - consumed

            if remaining_budget <= 0:
                # No budget left - no credits to grant. WARNING, not INFO:
                # this hands the teacher an empty month, and the only other
                # trace is an is_capped ledger entry. It should never look
                # routine in the logs.
                grant_amount = 0
                logger.warning(
                    "License %s has no monthly budget left (%d of %d raw "
                    "credits consumed this window); teacher %s is being "
                    "enrolled with a 0-credit bucket and will receive "
                    "nothing until the next monthly refresh.",
                    license_sub.id,
                    consumed,
                    total_budget,
                    teacher.id,
                )
            else:
                grant_amount = min(allocation.monthly_allocation, remaining_budget)

        # 5. Handle existing MONTHLY bucket (from previous subscription or license)
        existing_monthly = wallet.buckets.filter(
            bucket_type=CreditBucketType.MONTHLY,
            expires_at__gt=now,
        ).first()

        if existing_monthly and created:
            # New allocation but teacher had credits from previous subscription
            # Expire the old bucket and create rollover
            unused = existing_monthly.remaining_credits
            if unused > 0:
                rollover_amount, cap_meta = wallet.compute_capped_rollover(
                    license_sub.plan, unused, monthly_amount=grant_amount, now=now
                )

                if rollover_amount > 0:
                    expiry = now + relativedelta(
                        months=license_sub.plan.carry_over_expiry_months
                    )
                    carry_bucket = CreditBucket.objects.create(
                        wallet=wallet,
                        bucket_type=CreditBucketType.CARRY_OVER,
                        total_credits=rollover_amount,
                        used_credits=0,
                        expires_at=expiry,
                    )

                    CreditLedger.record(
                        user=teacher,
                        bucket=carry_bucket,
                        ledger_type=CreditLedgerType.GRANT,
                        amount=rollover_amount,
                        reference=(
                            f"Rollover from previous subscription "
                            f"when transitioning to LICENSE {license_sub.id}"
                        ),
                        metadata={
                            "previous_unused": unused,
                            "rollover_percent": str(
                                license_sub.plan.carry_over_percent
                            ),
                            "license_id": str(license_sub.id),
                            **cap_meta,
                        },
                    )
                    logger.info(
                        "Carried over %d credits for teacher %s when "
                        "transitioning to license",
                        rollover_amount,
                        teacher.id,
                    )
                elif cap_meta["requested_rollover"] > 0:
                    logger.info(
                        "Rollover fully suppressed by max_bank for teacher "
                        "%s transitioning to license %s: requested %d (%s).",
                        teacher.id,
                        license_sub.id,
                        cap_meta["requested_rollover"],
                        cap_meta,
                    )

            # Expire the old bucket, retired like the plan change's (H-76):
            # without is_processed the 05:00 cleanup expired its unused
            # credits again, after they had been rolled over above.
            existing_monthly.expires_at = now
            existing_monthly.is_processed = True
            existing_monthly.save(
                update_fields=["expires_at", "is_processed", "updated_at"]
            )
            logger.info(
                "Expired old MONTHLY bucket for teacher %s",
                teacher.id,
            )

        now = timezone.now()

        # The first refresh is due a month from now, and every later one is
        # counted from this moment (H-88): enrolment, re-enrolment and
        # reactivation each restart the teacher's month here.
        next_refresh = now + relativedelta(months=1)

        allocation.next_credit_grant_at = next_refresh
        allocation.grant_anchor_at = now
        allocation.save(
            update_fields=["next_credit_grant_at", "grant_anchor_at", "updated_at"]
        )

        # 6. Create new MONTHLY bucket for the license allocation
        monthly_bucket = CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=grant_amount,
            used_credits=0,
            expires_at=grace_expiry(next_refresh, license_sub.billing_cycle_end),
        )

        # 7. Create audit ledger entry with the actual grant amount
        is_capped = grant_amount < allocation.monthly_allocation
        CreditLedger.record(
            user=teacher,
            bucket=monthly_bucket,
            ledger_type=CreditLedgerType.GRANT,
            amount=grant_amount,
            reference=(
                f"Allocation for LICENSE subscription {license_sub.id} "
                f"({license_sub.plan.display_name or license_sub.plan.name})"
                f"{' (capped)' if is_capped else ''}"
            ),
            metadata={
                "license_subscription_id": str(license_sub.id),
                "school_id": str(license_sub.school.id),
                "allocation_id": str(allocation.id),
                "teacher_email": teacher.email,
                "global_budget": total_budget if max_seats != 0 else None,
                "consumed_before": consumed if max_seats != 0 else None,
                "grant_amount": grant_amount,
                "is_capped": is_capped,
            },
        )

        logger.info(
            "Created MONTHLY credit bucket with %d credits for teacher %s "
            "under license %s (capped=%s)",
            grant_amount,
            teacher.id,
            license_sub.id,
            is_capped,
        )

        # 8. Reset overage blocks (if transitioning from individual)
        wallet.overage_blocks_used = 0
        wallet.save(update_fields=["overage_blocks_used"])

        return allocation

    @staticmethod
    @transaction.atomic
    def add_teacher_to_license(
        license_sub: LicenseSubscription,
        teacher_email: str,
    ) -> SchoolCreditAllocation:
        """
        Adds a teacher to an existing License subscription.

        Args:
            license_sub: License subscription to add teacher to
            teacher: Teacher to add

        Returns:
            SchoolCreditAllocation: The allocation

        Raises:
            ValueError: If license is not active
        """
        if not license_sub.is_active:
            raise ValueError(
                f"Cannot add teachers to inactive license subscription {license_sub.id}"
            )

        # Lock license row
        license_sub = LicenseSubscription.objects.select_for_update().get(
            pk=license_sub.pk
        )

        # Check if already active
        user = CustomUser.objects.filter(email=teacher_email).first()
        if user and license_sub.allocations.filter(user=user, is_active=True).exists():
            raise ValueError(
                f"Teacher {teacher_email} is already active under this license."
            )

        # Check seats
        seats_remaining = license_sub.seats_remaining
        if seats_remaining is not None and seats_remaining <= 0:
            raise ValueError("No seats remaining to add a new teacher.")

        teacher = LicenseSubscriptionService._get_or_invite_teacher(
            teacher_email,
            license_sub.school,
            license_sub.admin_user,
            raise_on_conflict=True,
        )

        return LicenseSubscriptionService._enroll_teacher_internal(license_sub, teacher)

    @staticmethod
    def _seats_exceeded(license_sub, adding: int, remaining: int):
        """LICENCE_SEATS_EXCEEDED (QA catalogue E1). The numbers stay
        machine-readable in params; the message reads as the approved text
        in its two forms, "{remaining} seats left, but you're adding
        {adding} teachers" and "no seats left" (with one seat left, "1 seat
        left")."""
        if remaining:
            availability = (
                f"{remaining} seat{'' if remaining == 1 else 's'} left, but "
                f"you're adding {adding} teachers"
            )
        else:
            availability = "no seats left"
        return LicenceTeachersRefused(
            ReasonCode.LICENCE_SEATS_EXCEEDED,
            params={
                "remaining": int(remaining),
                "adding": int(adding),
                "in_use": int(license_sub.teacher_count),
                "max_seats": int(license_sub.max_seats),
            },
            display={"availability": availability},
        )

    @staticmethod
    def _add_one_teacher(license_sub: LicenseSubscription, email: str):
        """add_teachers_batch's unit for one teacher: (teacher, None) or
        (None, CodedError).

        One savepoint around the whole unit (Epic A S7d, SM ruling Q2): the
        account, the school link, the seat and the on_commit invitation
        commit together or not at all. A database error no longer aborts the
        batch's transaction (losing the good teachers too), and a failure
        after the account exists leaves no account, no seat and no invite:
        Django discards on_commit callbacks registered in a rolled-back
        savepoint. The log carries ids and the code, never the address or
        the exception's text (SM condition b)."""
        try:
            with transaction.atomic():
                teacher = LicenseSubscriptionService._get_or_invite_teacher(
                    email,
                    license_sub.school,
                    license_sub.admin_user,
                    raise_on_conflict=True,
                )
                if teacher is None:  # never with raise_on_conflict=True
                    raise ValueError("Teacher could not be resolved or created.")
                LicenseSubscriptionService._enroll_teacher_internal(
                    license_sub, teacher
                )
        except Exception as exc:
            failure = teacher_failure(exc, email)
            if isinstance(exc, (IndividualSubscriptionConflictError, ValueError)):
                # The same ids-only line as the copied
                # _invite_and_enroll_one_teacher (H-78), so both lines log a
                # refused teacher alike: the exception's class, never its
                # text (the not-business refusal carries the address; the
                # individual-subscription refusal did too, until H-85 made
                # it one neutral sentence).
                logger.warning(
                    "Skipped enrolling a teacher in license %s (school %s): %s",
                    license_sub.id,
                    license_sub.school_id,
                    type(exc).__name__,
                )
            else:
                logger.error(
                    "Unexpected error adding a teacher to license %s (school %s): %s",
                    license_sub.id,
                    license_sub.school_id,
                    type(exc).__name__,
                )
            # Epic A only: the reason code, on its own line (SM ruling).
            logger.info(
                "Teacher not added to license %s (school %s): %s",
                license_sub.id,
                license_sub.school_id,
                failure.reason_code,
            )
            return None, failure
        return teacher, None

    @staticmethod
    @transaction.atomic
    def add_teachers_batch(
        license_sub: LicenseSubscription,
        teacher_emails: List[str],
    ) -> dict:
        """
        Adds multiple teachers to a License subscription in a single transaction.

        Args:
            license_sub: License subscription
            teacher_emails: List of teacher emails

        Returns (QA catalogue E2, Epic A S7d):
            dict: {
                'successful': int,
                'failed': int,
                'errors': [coded entry per teacher not added],
                'added': [{'teacher_email', 'teacher_id', 'status': 'added'}],
                'skipped': [coded entry per teacher already on the licence],
            }

        Raises LicenceTeachersRefused (LICENCE_INACTIVE,
        LICENCE_SEATS_EXCEEDED) before anything is written.
        """
        if not license_sub.is_active:
            raise LicenceTeachersRefused(ReasonCode.LICENCE_INACTIVE)

        # Lock License row to prevent concurrent modification
        license_sub = LicenseSubscription.objects.select_for_update().get(
            pk=license_sub.pk
        )

        # Get active teacher IDs under this license
        active_teacher_ids = set(
            license_sub.allocations.filter(is_active=True).values_list(
                "user_id", flat=True
            )
        )

        # Determine which emails are NOT already active. Each address once,
        # matched case-insensitively (H-58), so one teacher is one seat.
        new_teacher_emails = []
        results: Dict[str, Any] = {
            "successful": 0,
            "failed": 0,
            "errors": [],
            "added": [],
            "skipped": [],
        }

        for email in LicenseSubscriptionService.normalize_teacher_emails(
            teacher_emails
        ):
            user = LicenseSubscriptionService.teacher_account_for_email(email)
            if user and user.id in active_teacher_ids:
                # Already active - skipped, and now said so (it was silent);
                # they won't consume a seat.
                results["skipped"].append(
                    coded_entry(
                        CodedError(
                            ReasonCode.TEACHER_ALREADY_ON_LICENCE,
                            params={"email": email},
                        ),
                        teacher_email=email,
                        status="skipped",
                    )
                )
                continue
            new_teacher_emails.append(email)

        # Check seats
        seats_remaining = license_sub.seats_remaining
        if seats_remaining is not None and len(new_teacher_emails) > seats_remaining:
            raise LicenseSubscriptionService._seats_exceeded(
                license_sub, len(new_teacher_emails), seats_remaining
            )

        for email in new_teacher_emails:
            teacher, failure = LicenseSubscriptionService._add_one_teacher(
                license_sub, email
            )
            if failure is None:
                results["successful"] += 1
                results["added"].append(
                    {
                        "teacher_email": email,
                        "teacher_id": str(teacher.id),
                        "status": "added",
                    }
                )
            else:
                results["failed"] += 1
                results["errors"].append(
                    coded_entry(failure, teacher_email=email, status="failed")
                )

        logger.info(
            "Batch added teachers to license %s: %d successful, %d failed",
            license_sub.id,
            results["successful"],
            results["failed"],
        )

        return results

    @staticmethod
    @transaction.atomic
    def remove_teacher_from_license(
        license_sub: LicenseSubscription,
        teacher: CustomUser,
    ) -> None:
        """
        Removes a teacher from a License subscription.

        1. Marks the SchoolCreditAllocation as inactive.
        2. Clears `teacher.school` so the teacher is individual-track again.
        3. Expires all active credit buckets (MONTHLY, CARRY_OVER, OVERAGE, etc.)
           so the teacher cannot use them.
        4. Logs the operation.

        The teacher's wallet and historical buckets remain for audit purposes.
        If the teacher later re‑enrolls (via license or individual subscription),
        new buckets will be created.
        """

        # Lock the allocation row to prevent race conditions
        allocation = (
            SchoolCreditAllocation.objects.filter(
                license_subscription=license_sub,
                user=teacher,
                is_active=True,
            )
            .select_for_update()
            .first()
        )

        if not allocation:
            raise LicenseRequestError(
                "This teacher isn't an active teacher on this license."
            )

        # 1. Deactivate allocation
        allocation.is_active = False
        allocation.save(update_fields=["is_active", "updated_at"])

        # 2. Clear the school link `add_teachers` set (H-38). Left in place,
        # this stale `school_id` is what let the teacher keep reading and
        # writing the school's courses (CourseViewSet.get_queryset scopes a
        # SCHOOL-session course by the teacher's CURRENT school) and what a
        # newly-enrolled private student inherited
        # (`_create_pending_student` reads `course.teacher.school`). Guarded
        # by equality so a teacher already re-pointed at a different school
        # by the time this runs is never clobbered.
        # Epic F1 (plan 6.2): the teacher's department memberships end here,
        # after the allocation row and with the teacher row locked, before the
        # school link goes and before any wallet lock. Not swallowed: a failure
        # undoes the whole removal.
        from departments import service as department_service

        CustomUser.objects.select_for_update().filter(pk=teacher.pk).first()
        department_service.end_memberships(
            teacher.pk,
            (None if teacher.school_id == license_sub.school_id else teacher.school_id),
            teacher.user_type,
            source=department_service.SOURCE_LEFT_LICENSE,
        )
        if teacher.school_id == license_sub.school_id:
            teacher.school = None
            teacher.save(update_fields=["school"])

        from users.tasks import sync_user_to_mailerlite

        safe_delay(sync_user_to_mailerlite, str(teacher.id))

        # Epic B1c (A1): the teacher's open credit request closes.
        from . import credit_requests

        credit_requests.close_open_requests(
            license_sub, teacher=teacher, reason=credit_requests.TEACHER_LEFT
        )

        # 2. Expire all active credit buckets for this teacher - through the
        # ledger (Epic A S3, G7 / D4), exactly as the Beat cleanup records a
        # normal expiry: an EXPIRE row per bucket with credits left, so the
        # books balance and each gets a CREDIT_TRANSACTION naming whoever
        # removed the teacher. It used to be a bare .update() with no ledger
        # row and no event. Local import: this module stays free of
        # SubscriptionService at import time (see the module docstring).
        from .services import SubscriptionService

        # H-222: the wallet row before any bucket row (billing/locks.py). The
        # allocation row locked above comes first; no path locks a wallet and
        # then an allocation (the licence roll-up runs after commit, H-182).
        wallet = lock_wallet_first(teacher.credit_wallet)
        now = timezone.now()
        buckets = list(
            wallet.buckets.select_for_update().filter(
                models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now),
                is_processed=False,
            )
        )
        held = 0
        for bucket in buckets:
            bucket.expires_at = now
            if (
                bucket.bucket_type == CreditBucketType.OVERAGE
                and bucket.total_credits > bucket.used_credits
            ):
                # D1 (owner 2026-11-30): paid overage is HELD for this
                # school, not forfeited. Unspendable from now (expires_at),
                # never expired by Beat (held_for_school), no EXPIRE row;
                # rejoining this school's license restores it. A spent
                # bucket has nothing to hold and is closed as before.
                bucket.held_for_school_id = license_sub.school_id
                bucket.held_at = now
                bucket.save(
                    update_fields=[
                        "expires_at",
                        "held_for_school",
                        "held_at",
                        "updated_at",
                    ]
                )
                LicenseSubscriptionService._emit_overage_hold(
                    teacher, bucket, license_sub.school_id, "held"
                )
                held += 1
                continue
            bucket.save(update_fields=["expires_at", "updated_at"])
            SubscriptionService.expire_bucket(
                bucket,
                reference=(
                    f"Removed from licence {license_sub.id}: "
                    f"{bucket.bucket_type} bucket expired."
                ),
            )

        # Ids only: the teacher's email here was a BE-A-04 PII leak.
        logger.info(
            "Removed teacher %s from license %s. Expired %d credit buckets, "
            "held %d overage bucket(s).",
            teacher.id,
            license_sub.id,
            len(buckets) - held,
            held,
        )

    @staticmethod
    def _emit_overage_hold(teacher, bucket, school_id, state):
        """D1: the trace a hold or restore leaves, since neither writes a
        ledger row. The existing CREDIT_TRANSACTION action; ids and amounts
        only."""
        from audit.context import current_request_actor
        from audit.emitter import emit

        emit(
            AuditAction.CREDIT_TRANSACTION,
            actor=current_request_actor(),
            target_type="CustomUser",
            target_id=teacher.pk,
            school_id=school_id,
            metadata={
                "overage_hold": state,
                "bucket_id": str(bucket.pk),
                "credits": max(0, bucket.total_credits - bucket.used_credits),
            },
        )

    @staticmethod
    def _restore_held_overage(license_sub, teacher):
        """D1: a teacher back on a license of the school that held their
        overage gets it back (overage never expires)."""
        wallet = CreditWallet.objects.filter(user=teacher).first()
        if wallet is None:
            return 0
        wallet = lock_wallet_first(wallet)
        held = list(
            CreditBucket.objects.select_for_update().filter(
                wallet=wallet,
                bucket_type=CreditBucketType.OVERAGE,
                held_for_school_id=license_sub.school_id,
            )
        )
        for bucket in held:
            bucket.expires_at = None
            bucket.held_for_school = None
            bucket.held_at = None
            bucket.save(
                update_fields=["expires_at", "held_for_school", "held_at", "updated_at"]
            )
            LicenseSubscriptionService._emit_overage_hold(
                teacher, bucket, license_sub.school_id, "restored"
            )
        if held:
            logger.info(
                "Restored %d held overage bucket(s) to teacher %s on license %s.",
                len(held),
                teacher.id,
                license_sub.id,
            )
        return len(held)

    @staticmethod
    @transaction.atomic
    def process_license_renewal(license_sub: LicenseSubscription) -> None:
        """
        Processes renewal for a License subscription at the end of billing cycle.

        For each enrolled teacher, this operation:
        1. Applies rollover % to their unused credits
        2. Expires old MONTHLY bucket
        3. Creates new MONTHLY bucket with fresh allocation
        4. Logs all transitions

        This is called by Celery tasks and handles renewal atomically
        across all enrolled teachers, with per‑teacher savepoints to prevent
        total failure if one teacher encounters an error.
        """
        now = timezone.now()

        # Lock the license row to prevent concurrent renewals
        license_sub = LicenseSubscription.objects.select_for_update().get(
            pk=license_sub.pk
        )

        # Idempotency check: if already renewed (billing_cycle_end in the future), skip
        if license_sub.billing_cycle_end > now:
            logger.info(
                "License %s already renewed (billing_cycle_end=%s > now). Skipping.",
                license_sub.id,
                license_sub.billing_cycle_end,
            )
            return

        if not license_sub.is_active:
            logger.warning(
                "Renewal requested for inactive license %s. Skipping.",
                license_sub.id,
            )
            return

        if not license_sub.auto_renew:
            logger.info(
                "License %s has auto_renew=False. Deactivating.",
                license_sub.id,
            )
            license_sub.is_active = False
            license_sub.save(update_fields=["is_active", "updated_at"])
            sync_teachers_under_license_to_mailerlite(license_sub)
            _close_credit_requests(license_sub)
            return

        # Get all active allocations
        active_allocations = list(
            license_sub.allocations.filter(is_active=True).select_related(
                "user__credit_wallet"
            )
        )

        LicenseSubscriptionService._report_owed_refreshes(
            license_sub, active_allocations, now
        )

        renewal_start = now
        renewal_end = now + relativedelta(months=license_sub.contract_months)

        renewal_count = 0
        failed_teachers = []

        for allocation in active_allocations:
            # Per-teacher savepoint so one teacher's failure doesn't roll back
            # the whole renewal.
            #
            # The `try` MUST sit OUTSIDE `atomic()`, not inside it. Catching
            # the exception inside means it never reaches `atomic.__exit__`,
            # so Django sees a clean exit and COMMITS the savepoint — the
            # failed teacher's partial writes (carry-over bucket, its ledger
            # row, and the retired old MONTHLY bucket) survive while the
            # teacher is recorded as failed and skipped. Because
            # _rollover_and_grant_monthly_bucket retires the old bucket
            # BEFORE creating the replacement, that left the teacher short a
            # whole cycle's credits, and the license still advanced its
            # billing_cycle_end so nothing ever revisited them.
            # See billing/tests/test_license_renewal_partial_failure.py.
            try:
                with transaction.atomic():
                    teacher = allocation.user
                    wallet = teacher.credit_wallet

                    LicenseSubscriptionService._rollover_and_grant_monthly_bucket(
                        teacher=teacher,
                        wallet=wallet,
                        plan=license_sub.plan,
                        grant_amount=allocation.monthly_allocation,
                        new_expiry=grace_expiry(
                            now + relativedelta(months=1), renewal_end
                        ),
                        now=now,
                        reference=(
                            f"Renewal allocation for LICENSE subscription {license_sub.id} "
                            f"(cycle {renewal_start} to {renewal_end})"
                        ),
                        metadata={
                            "license_subscription_id": str(license_sub.id),
                            "allocation_id": str(allocation.id),
                            "cycle_start": renewal_start.isoformat(),
                            "cycle_end": renewal_end.isoformat(),
                        },
                    )

                    # The renewal restarts the teacher's month (H-88).
                    allocation.next_credit_grant_at = now + relativedelta(months=1)
                    allocation.grant_anchor_at = now
                    allocation.save(
                        update_fields=[
                            "next_credit_grant_at",
                            "grant_anchor_at",
                            "updated_at",
                        ]
                    )

                    wallet.overage_blocks_used = 0
                    wallet.save(update_fields=["overage_blocks_used", "updated_at"])

                # Counted only once the savepoint has actually been released,
                # so a teacher whose writes were rolled back is never reported
                # as renewed.
                renewal_count += 1

            except Exception as e:
                logger.error(
                    "Failed to renew credits for teacher %s under license %s: %s",
                    allocation.user_id,
                    license_sub.id,
                    type(e).__name__,
                    exc_info=True,
                )
                failed_teachers.append(allocation.user_id)

        # 4. Update license cycle dates only if at least one teacher renewed successfully
        # (or you may choose to update even if all failed, but that would be odd)
        if renewal_count > 0 or not active_allocations:
            license_sub.billing_cycle_start = renewal_start
            license_sub.billing_cycle_end = renewal_end
            license_sub.save(
                update_fields=["billing_cycle_start", "billing_cycle_end", "updated_at"]
            )

            license_sub.total_credits_consumed = 0
            # Open a fresh consumption window alongside the reset, so the
            # monthly sweep does not immediately reset again on top of it.
            license_sub.consumption_window_start = renewal_start
            license_sub.save(
                update_fields=[
                    "total_credits_consumed",
                    "consumption_window_start",
                    "updated_at",
                ]
            )
        else:
            # No teacher could be renewed – deactivate the license to avoid endless retries
            logger.error(
                "License %s renewal failed for all %d teachers. Deactivating license.",
                license_sub.id,
                len(active_allocations),
            )
            license_sub.is_active = False
            license_sub.save(update_fields=["is_active", "updated_at"])
            sync_teachers_under_license_to_mailerlite(license_sub)
            _close_credit_requests(license_sub)
            raise RuntimeError(
                f"License {license_sub.id} renewal failed for all teachers."
            )

        logger.info(
            "Completed renewal for license %s: renewed credits for %d teachers. Failed: %s",
            license_sub.id,
            renewal_count,
            failed_teachers,
        )

    @staticmethod
    @transaction.atomic
    def update_license_plan(
        license_sub: LicenseSubscription,
        new_plan: SubscriptionPlan,
    ) -> None:
        """
        Updates a License subscription to a new plan.

        This changes the plan for the license. New teachers added after this
        will receive allocations from the new plan.

        Existing teachers keep their current allocation in the billing cycle.
        Allocations will be updated on the next renewal.

        Args:
            license_sub: License to update
            new_plan: New plan (must be LICENSE category)

        Raises:
            ValueError: If new_plan is not LICENSE category
        """
        LicenseSubscriptionService.validate_license_plan(new_plan)

        old_plan = license_sub.plan

        # Update the license's plan
        license_sub.plan = new_plan
        license_sub.save(update_fields=["plan", "updated_at"])

        # Update monthly_allocation for all active teachers under this license
        # This ensures that at the next renewal they receive the correct amount
        active_allocations = license_sub.allocations.filter(
            is_active=True, is_admin_allocation=False
        )

        updated_count = 0
        for allocation in active_allocations:
            allocation.monthly_allocation = new_plan.monthly_credits
            allocation.save(update_fields=["monthly_allocation", "updated_at"])
            updated_count += 1

            # Add a ledger entry to audit the change
            CreditLedger.record(
                user=allocation.user,
                bucket=None,  # Not lonked to a specific bucket, just Metadata
                ledger_type=CreditLedgerType.PLAN_CHANGE,
                amount=0,
                reference=f"Plan changed from {old_plan.name} to {new_plan.name} -",
                metadata={
                    "license_subscription_id": str(license_sub.id),
                    "old_monthly_allocation": old_plan.monthly_credits,
                    "new_monthly_allocation": new_plan.monthly_credits,
                },
            )

        # `updated_count` comes from the loop above rather than
        # active_allocations.count(), which would re-run the query. The
        # placeholder for it was also missing, so this call passed four
        # arguments to a three-placeholder format string: logging raised
        # internally and DISCARDED the record, meaning a licence plan
        # change left no audit line at all.
        logger.info(
            "Updated license %s plan from %s to %s for %d teacher(s). "
            "Existing teachers keep current allocation until next renewal.",
            license_sub.id,
            old_plan.name,
            new_plan.name,
            updated_count,
        )

        sync_teachers_under_license_to_mailerlite(license_sub)

    @staticmethod
    @license_stripe_mutation.with_stripe_budget
    def cancel_license_subscription(
        license_sub: LicenseSubscription,
        performed_by: Optional[CustomUser] = None,
        notes: Optional[str] = None,
    ) -> LicenseSubscription:
        """
        Cancels a License subscription so it won't renew.

        The two billing methods deliberately behave differently, mirroring
        how every other mutation in this file forks on billing_method:

        STRIPE — sets cancel_at_period_end=True on the live Stripe
        subscription and clears auto_renew locally, but leaves
        is_active=True. Teachers keep access for the remainder of the
        period they already paid for; the license is actually deactivated
        later by the real customer.subscription.deleted webhook (or the
        nightly process_license_renewals sweep as a fallback), exactly
        like an individual subscription's cancel flow
        (StripeSubscriptionService, billing/views.py "cancel" action).

        OFFLINE — deactivates immediately (is_active=False). There is no
        Stripe billing cycle to let run its course, and unlike STRIPE
        licenses, an OFFLINE license past its billing_cycle_end is never
        touched by any automated sweep (process_license_renewals
        explicitly excludes billing_method=OFFLINE) -- so nothing else
        will ever turn it off. This matches convert_license_to_offline's
        existing precedent: OFFLINE-track mutations in this codebase are
        immediate and superadmin-orchestrated, not deferred to a natural
        Stripe boundary.

        Raises ValueError if the license is already inactive or already
        scheduled to cancel (auto_renew=False) -- idempotency guard,
        matching change_license_plan/update_seats's "no-op" rejections
        elsewhere in this file.

        H-28: the Stripe call runs in NO transaction (see
        billing/license_stripe_mutation.py). The change is recorded as an
        intent first, so a failure at any point leaves a record; if the
        local write then fails, cancel_at_period_end is put back — no money
        has moved, so undoing it is safe.
        """

        def validate(licence):
            if not licence.is_active:
                raise BillingRequestError("License is already inactive.")
            if not licence.auto_renew:
                raise BillingRequestError("License is already scheduled to cancel.")

        def record_cancellation(licence, log_suffix):
            LicenseBillingRecord.objects.create(
                license_subscription=licence,
                record_type=LicenseBillingRecordType.CANCELLED,
                notes=notes,
                performed_by=performed_by,
            )
            logger.info(
                "Cancelled license subscription %s for school %s "
                "(billing_method=%s). %s",
                licence.id,
                licence.school.name,
                licence.billing_method,
                log_suffix,
            )

        # Phase A — or the whole operation, where Stripe is not involved.
        try:
            with transaction.atomic(durable=True):
                licence = LicenseSubscription.objects.select_for_update().get(
                    pk=license_sub.pk
                )
                validate(licence)

                if licence.billing_method != LicenseBillingMethod.STRIPE:
                    licence.is_active = False
                    licence.auto_renew = False
                    licence.save(
                        update_fields=["is_active", "auto_renew", "updated_at"]
                    )
                    sync_teachers_under_license_to_mailerlite(licence)
                    _close_credit_requests(licence)
                    record_cancellation(
                        licence, "Teachers lose access immediately (OFFLINE billing)."
                    )
                    return licence

                if not licence.stripe_subscription_id:
                    logger.warning(
                        "License %s is STRIPE-billed but has no "
                        "stripe_subscription_id; cancelling locally only.",
                        licence.id,
                    )
                    licence.auto_renew = False
                    licence.save(update_fields=["auto_renew", "updated_at"])
                    record_cancellation(
                        licence, "Teachers keep access until billing_cycle_end."
                    )
                    return licence

                intent = license_stripe_mutation.record_intent(
                    licence,
                    LicenseStripeMutationOperation.CANCEL,
                    {"auto_renew": [True, False]},
                    performed_by,
                )
        except IntegrityError as exc:
            if license_stripe_mutation.is_guard_violation(exc):
                raise license_stripe_mutation.busy_error() from exc
            raise

        sub_id = intent.stripe_subscription_id

        # Phases B and C.
        try:
            license_stripe_mutation.apply_at_stripe(
                intent,
                call=lambda **key: license_stripe_mutation.LicenceStripe.modify_subscription(
                    sub_id, cancel_at_period_end=True, **key
                ),
                reached=lambda: bool(
                    license_stripe_mutation.LicenceStripe.retrieve_subscription(
                        sub_id
                    ).get("cancel_at_period_end")
                ),
            )
        except stripe.error.StripeError as exc:
            license_stripe_mutation.log_provider_error(intent, exc)
            raise BillingRequestError(
                "Failed to schedule Stripe cancellation."
                + license_stripe_mutation.TRY_AGAIN
            ) from exc

        # Phase D.
        def revalidate(licence):
            if (
                not licence.is_active
                or not licence.auto_renew
                or licence.billing_method != LicenseBillingMethod.STRIPE
                or licence.stripe_subscription_id != sub_id
            ):
                raise license_stripe_mutation.LicenceMovedOn(
                    f"licence {licence.id} changed while Stripe was being updated"
                )

        def write(licence):
            licence.auto_renew = False
            licence.save(update_fields=["auto_renew", "updated_at"])
            record_cancellation(
                licence, "Teachers keep access until billing_cycle_end."
            )

        return license_stripe_mutation.finalise(
            intent,
            revalidate=revalidate,
            write=write,
            # No money moves when a cancellation is scheduled, so undoing it
            # is safe (DESIGN_PROPOSAL.md §9d).
            compensate=lambda **key: license_stripe_mutation.LicenceStripe.modify_subscription(
                sub_id, cancel_at_period_end=False, **key
            ),
        )

    @staticmethod
    def get_teacher_allocation_info(teacher: CustomUser) -> Optional[dict]:
        """
        Gets allocation information if teacher is under a License.

        Returns:
            dict with keys:
                - license_id (UUID)
                - school_name (str)
                - plan_name (str)
                - monthly_allocation (int, raw)
                - current_balance (int, raw)
                - admin_email (str)
                - billing_cycle_end (datetime)
            or None if teacher is not under a license
        """
        allocation = (
            teacher.school_credit_allocations.filter(
                is_active=True,
                license_subscription__is_active=True,
            )
            .select_related(
                "license_subscription__school",
                "license_subscription__plan",
                "license_subscription__admin_user",
                "user__credit_wallet",
            )
            .first()
        )

        if not allocation:
            return None

        license_sub = allocation.license_subscription
        wallet = teacher.credit_wallet

        return {
            "license_id": str(license_sub.id),
            "school_name": license_sub.school.name,
            "plan_name": license_sub.plan.display_name or license_sub.plan.name,
            "monthly_allocation": allocation.monthly_allocation,
            "monthly_allocation_display": allocation.display_monthly_allocation,
            "current_balance": wallet.total_remaining_credits(),
            "current_balance_display": wallet.display_balance,
            "admin_email": license_sub.admin_user.email,
            "admin_name": license_sub.admin_user.get_full_name(),
            "billing_cycle_end": license_sub.billing_cycle_end,
            "is_auto_renew": license_sub.auto_renew,
        }

    @staticmethod
    @license_stripe_mutation.with_stripe_budget
    def change_license_plan(
        license_sub: LicenseSubscription,
        new_plan: SubscriptionPlan,
        custom_price_cents: Optional[int] = None,
        remove_custom_price: bool = False,
        performed_by: Optional[CustomUser] = None,
    ) -> LicenseSubscription:
        """
        Move a licence to another plan and/or custom monthly price.

        H-28: for a STRIPE-billed licence the price change runs in NO
        transaction (see billing/license_stripe_mutation.py), recorded as an
        intent first. The old price is read before anything is written: the
        licence row used to be updated first, so the Stripe step compared
        the new price with itself and never ran (F0). An upgrade whose
        payment is not collected is undone at Stripe (F1-F3). If the local
        write then fails, a downgrade (no money moved) is undone at Stripe;
        a PAID upgrade is escalated to a human instead of being refunded.
        """

        def write_plan(licence, old_plan, old_custom_price_cents, prices):
            old_effective_price, new_effective_price, new_custom_price_cents = prices
            licence.plan = new_plan
            licence.custom_price_cents = new_custom_price_cents
            licence.save(update_fields=["plan", "custom_price_cents", "updated_at"])

            active_allocations = licence.allocations.filter(
                is_active=True, is_admin_allocation=False
            )
            for allocation in active_allocations:
                allocation.monthly_allocation = new_plan.monthly_credits
                allocation.save(update_fields=["monthly_allocation", "updated_at"])

                # Log plan change in ledger
                CreditLedger.record(
                    user=allocation.user,
                    bucket=None,
                    ledger_type=CreditLedgerType.PLAN_CHANGE,
                    amount=0,
                    reference=f"License plan changed from {old_plan.name} to {new_plan.name}",
                    metadata={
                        "license_subscription_id": str(licence.id),
                        "old_plan": old_plan.name,
                        "new_plan": new_plan.name,
                        "old_monthly_allocation": old_plan.monthly_credits,
                        "new_monthly_allocation": new_plan.monthly_credits,
                        "old_custom_price_cents": old_custom_price_cents,
                        "new_custom_price_cents": new_custom_price_cents,
                        "old_effective_price": int(old_effective_price),
                        "new_effective_price": int(new_effective_price),
                    },
                )

            logger.info(
                "License %s plan changed from %s to %s. Custom price: %s. Allocations updated: %d.",
                licence.id,
                old_plan.name,
                new_plan.name,
                new_custom_price_cents,
                active_allocations.count(),
            )

        def record_offline_change(licence, old_plan, new_custom_price_cents):
            billing_record = LicenseBillingRecord.objects.create(
                license_subscription=licence,
                record_type=LicenseBillingRecordType.PLAN_CHANGE_OFFLINE,
                amount_paid_cents=new_custom_price_cents,
                notes=(
                    f"Plan changed from {old_plan.name} to {new_plan.name} "
                    "(offline license — adjust the school's invoice accordingly)."
                ),
                performed_by=performed_by,
            )

            BillingTransactionService.record(
                source=BillingTransactionSource.LICENSE,
                transaction_type=BillingTransactionType.LICENSE_OFFLINE_PLAN_CHANGE,
                status=BillingTransactionStatus.MANUAL,
                billing_method=BillingTransactionMethod.OFFLINE,
                amount_cents=new_custom_price_cents or 0,
                license_subscription=licence,
                license_billing_record=billing_record,
                performed_by=performed_by,
                description=f"Offline plan change {old_plan.name} -> {new_plan.name}",
                occurred_at=timezone.now(),
            )

        # Phase A — or the whole operation, where Stripe is not involved.
        try:
            with transaction.atomic(durable=True):
                licence = LicenseSubscription.objects.select_for_update().get(
                    pk=license_sub.pk
                )
                old_plan = licence.plan
                old_custom_price_cents = licence.custom_price_cents
                prices = LicenseSubscriptionService._resolve_effective_price(
                    licence, new_plan, custom_price_cents, remove_custom_price
                )
                old_effective_price, new_effective_price, new_custom_price_cents = (
                    prices
                )
                if (
                    old_plan.id == new_plan.id
                    and old_effective_price == new_effective_price
                ):
                    raise BillingRequestError(
                        "License is already on this plan with the same price."
                    )

                is_stripe = licence.billing_method == LicenseBillingMethod.STRIPE
                if is_stripe and not licence.stripe_subscription_id:
                    raise ValueError(
                        "Stripe price change failed: "
                        "License has no Stripe subscription ID."
                    )
                if is_stripe and new_custom_price_cents is None:
                    if licence.contract_months == 1 and not new_plan.stripe_price_id:
                        raise ValueError(
                            f"Stripe price change failed: Plan {new_plan.name} "
                            "has no stripe_price_id and no custom price provided."
                        )

                # Nothing to change at Stripe: an OFFLINE licence, or the same
                # price on another plan.
                if not is_stripe or old_effective_price == new_effective_price:
                    write_plan(licence, old_plan, old_custom_price_cents, prices)
                    if not is_stripe:
                        record_offline_change(licence, old_plan, new_custom_price_cents)
                    else:
                        logger.info(
                            "License %s price unchanged (%d cents), skipping "
                            "Stripe update.",
                            licence.id,
                            old_effective_price,
                        )
                    stripe_intent = None
                else:
                    stripe_intent = license_stripe_mutation.record_intent(
                        licence,
                        LicenseStripeMutationOperation.CHANGE_PLAN,
                        {
                            "old_plan_id": str(old_plan.id),
                            "new_plan_id": str(new_plan.id),
                            "old_custom_price_cents": old_custom_price_cents,
                            "new_custom_price_cents": new_custom_price_cents,
                            "old_effective_price_cents": int(old_effective_price),
                            "new_effective_price_cents": int(new_effective_price),
                        },
                        performed_by,
                    )
        except IntegrityError as exc:
            if license_stripe_mutation.is_guard_violation(exc):
                raise license_stripe_mutation.busy_error() from exc
            raise

        if stripe_intent is None:
            sync_teachers_under_license_to_mailerlite(licence)
            return licence
        intent = stripe_intent
        sub_id = intent.stripe_subscription_id

        # Phases B and C.
        from .stripe_service import StripeSubscriptionMutationService

        try:
            paid_invoice, old_price_id, item_id = (
                StripeSubscriptionMutationService.apply_licence_price_at_stripe(
                    intent,
                    new_plan,
                    new_custom_price_cents,
                    licence.contract_months,
                    old_effective_price,
                    new_effective_price,
                )
            )
        except ValueError:
            # The inner messages are already the client's fixed text (H-60);
            # a "Stripe price change failed: " frame only doubled them (v2).
            raise

        # Phase D.
        def revalidate(current):
            if (
                current.plan_id != old_plan.id
                or current.custom_price_cents != old_custom_price_cents
                or current.billing_method != LicenseBillingMethod.STRIPE
                or current.stripe_subscription_id != sub_id
            ):
                raise license_stripe_mutation.LicenceMovedOn(
                    f"licence {current.id} changed while Stripe was being updated"
                )

        def write(current):
            write_plan(current, old_plan, old_custom_price_cents, prices)
            if paid_invoice is not None:
                BillingTransactionService.record(
                    source=BillingTransactionSource.LICENSE,
                    transaction_type=BillingTransactionType.LICENSE_PLAN_CHANGE_CHARGE,
                    status=BillingTransactionStatus.PAID,
                    billing_method=BillingTransactionMethod.STRIPE,
                    amount_cents=paid_invoice.get("amount_paid") or 0,
                    currency=paid_invoice.get("currency", "usd"),
                    license_subscription=current,
                    stripe_invoice_id=paid_invoice.get("id"),
                    stripe_subscription_id=sub_id,
                    receipt_url=paid_invoice.get("hosted_invoice_url"),
                    performed_by=performed_by,
                    description=f"License plan change to {new_plan.name}",
                )

        def compensate(**key):
            return license_stripe_mutation.LicenceStripe.modify_subscription(
                sub_id,
                items=[{"id": item_id, "price": old_price_id}],
                proration_behavior="none",
                **key,
            )

        updated = license_stripe_mutation.finalise(
            intent,
            revalidate=revalidate,
            write=write,
            # Undo at Stripe only where no money moved (DESIGN_PROPOSAL.md
            # §9d): a downgrade, or an upgrade that raised no invoice. A paid
            # upgrade escalates; a human rolls it forward.
            compensate=compensate if paid_invoice is None else None,
        )
        sync_teachers_under_license_to_mailerlite(updated)
        return updated

    @staticmethod
    @license_stripe_mutation.with_stripe_budget
    def update_seats(
        license_sub: LicenseSubscription,
        new_max_seats: int,
        performed_by: Optional[CustomUser] = None,
    ) -> LicenseSubscription:
        """
        Update the maximum number of seats for a license.
        Validates that new_max_seats >= current active teacher count.
        Updates Stripe subscription quantity with appropriate proration.

        H-28: the Stripe calls run in NO transaction (see
        billing/license_stripe_mutation.py). The change is recorded as an
        intent first. An increase is invoiced at once; if that invoice is
        not paid (declined, or 3D Secure) or the card is refused, the
        quantity is put back and the change's own invoice voided, so Stripe
        is left with nothing to collect (F4, F5). If the local write then
        fails, a decrease (no money moved) is undone at Stripe; a PAID
        increase is escalated to a human instead of being refunded.
        """
        if new_max_seats <= 0:
            raise BillingRequestError("max_seats must be a positive integer.")

        def validate(licence):
            active_teacher_count = licence.allocations.filter(
                is_active=True, is_admin_allocation=False
            ).count()
            if new_max_seats < active_teacher_count:
                raise BillingRequestError(
                    f"Cannot reduce max_seats to {new_max_seats} because there "
                    f"are {active_teacher_count} active teachers. "
                    "Remove some teachers first."
                )
            if new_max_seats == licence.max_seats:
                raise BillingRequestError("License already has this many seats.")

        def write_seats(licence, old_seats, proration_behavior):
            licence.max_seats = new_max_seats
            licence.save(update_fields=["max_seats", "updated_at"])

            if licence.billing_method == LicenseBillingMethod.OFFLINE:
                LicenseBillingRecord.objects.create(
                    license_subscription=licence,
                    record_type=LicenseBillingRecordType.SEATS_CHANGE_OFFLINE,
                    notes=(
                        f"Seats changed {old_seats} -> {new_max_seats} "
                        "(offline license — adjust invoicing accordingly)."
                    ),
                    performed_by=performed_by,
                )

            logger.info(
                "License %s seats updated: %d -> %d (proration: %s)",
                licence.id,
                old_seats,
                new_max_seats,
                proration_behavior,
            )

        # Phase A — or the whole operation, where Stripe is not involved.
        try:
            with transaction.atomic(durable=True):
                licence = LicenseSubscription.objects.select_for_update().get(
                    pk=license_sub.pk
                )
                validate(licence)
                old_seats = licence.max_seats
                is_increase = new_max_seats > old_seats
                proration_behavior = "always_invoice" if is_increase else "none"

                if not licence.stripe_subscription_id:
                    write_seats(licence, old_seats, proration_behavior)
                    return licence

                intent = license_stripe_mutation.record_intent(
                    licence,
                    LicenseStripeMutationOperation.UPDATE_SEATS,
                    {"old_max_seats": old_seats, "new_max_seats": new_max_seats},
                    performed_by,
                )
        except IntegrityError as exc:
            if license_stripe_mutation.is_guard_violation(exc):
                raise license_stripe_mutation.busy_error() from exc
            raise

        sub_id = intent.stripe_subscription_id

        # Phase B: what the change needs from Stripe, read before changing it.
        try:
            before = license_stripe_mutation.call_stripe(
                license_stripe_mutation.LicenceStripe.retrieve_subscription, sub_id
            )
        except stripe.error.StripeError as exc:
            license_stripe_mutation.abandon(
                intent, f"could not read the subscription: {stripe_error_label(exc)}"
            )
            license_stripe_mutation.log_provider_error(intent, exc)
            raise BillingRequestError(
                "Stripe error while updating seats." + license_stripe_mutation.TRY_AGAIN
            ) from exc
        items = before.get("items", {}).get("data", [])
        if not items:
            license_stripe_mutation.abandon(intent, "the subscription has no items")
            raise ValueError("Stripe subscription has no items.")
        item_id = items[0]["id"]
        invoice_before = license_stripe_mutation.stripe_id(before.get("latest_invoice"))

        def set_quantity(quantity, proration, **key):
            return license_stripe_mutation.LicenceStripe.modify_subscription(
                sub_id,
                items=[{"id": item_id, "quantity": quantity}],
                proration_behavior=proration,
                **key,
            )

        def quantity_reached():
            data = (
                license_stripe_mutation.LicenceStripe.retrieve_subscription(sub_id)
                .get("items", {})
                .get("data", [])
            )
            return bool(data) and data[0].get("quantity") == new_max_seats

        def revert(**key):
            return set_quantity(old_seats, "none", **key)

        def invoice_of_this_change():
            return license_stripe_mutation.new_invoice_since(sub_id, invoice_before)

        def payment_failed(why):
            if license_stripe_mutation.undo_unpaid_change(
                intent, revert, invoice_of_this_change, why
            ):
                # `why` (Stripe's text included) is on the intent; the
                # client gets fixed text (H-60).
                return BillingRequestError(
                    "Seat increase payment failed. Seats have not been increased."
                )
            return license_stripe_mutation.LicenceStripeChangeNotRecorded(
                "The seat increase could not be paid, and undoing it at our "
                "payment provider failed. It has been flagged for manual "
                "reconciliation.",
                intent=intent,
            )

        # Phases B and C.
        try:
            license_stripe_mutation.apply_at_stripe(
                intent,
                call=lambda **key: set_quantity(
                    new_max_seats, proration_behavior, **key
                ),
                reached=quantity_reached,
                payment_errors=(stripe.error.CardError,),
            )
        except stripe.error.CardError as exc:
            license_stripe_mutation.log_provider_error(intent, exc)
            raise payment_failed(f"card error: {stripe_error_label(exc)}") from exc
        except stripe.error.StripeError as exc:
            license_stripe_mutation.log_provider_error(intent, exc)
            raise BillingRequestError(
                "Stripe error while updating seats." + license_stripe_mutation.TRY_AGAIN
            ) from exc

        # An increase is invoiced at once: it stands only if that invoice
        # was paid.
        paid_invoice = None
        if is_increase:
            try:
                invoice_id = invoice_of_this_change()
                invoice = (
                    license_stripe_mutation.call_stripe(
                        license_stripe_mutation.LicenceStripe.retrieve_invoice,
                        invoice_id,
                    )
                    if invoice_id
                    else None
                )
            except stripe.error.StripeError as exc:
                # Applied at Stripe, and whether it was paid is unknown: money
                # may have moved, so nothing is undone automatically.
                license_stripe_mutation.escalate(
                    intent,
                    f"seat increase applied, but its invoice could not be read: {stripe_error_label(exc)}",
                )
                raise license_stripe_mutation.LicenceStripeChangeNotRecorded(
                    "The seat change was applied at our payment provider but "
                    "its payment could not be confirmed. It has been flagged "
                    "for manual reconciliation.",
                    intent=intent,
                ) from exc
            if invoice is not None and invoice.get("status") != "paid":
                raise payment_failed(f"invoice status: {invoice.get('status')}")
            paid_invoice = invoice

        # Phase D.
        def revalidate(licence):
            active_teacher_count = licence.allocations.filter(
                is_active=True, is_admin_allocation=False
            ).count()
            if (
                licence.max_seats != old_seats
                or licence.stripe_subscription_id != sub_id
                or new_max_seats < active_teacher_count
            ):
                raise license_stripe_mutation.LicenceMovedOn(
                    f"licence {licence.id} changed while Stripe was being updated"
                )

        def write(licence):
            write_seats(licence, old_seats, proration_behavior)
            if paid_invoice is not None:
                BillingTransactionService.record(
                    source=BillingTransactionSource.LICENSE,
                    transaction_type=BillingTransactionType.LICENSE_SEAT_CHANGE_CHARGE,
                    status=BillingTransactionStatus.PAID,
                    billing_method=BillingTransactionMethod.STRIPE,
                    amount_cents=paid_invoice.get("amount_paid") or 0,
                    currency=paid_invoice.get("currency", "usd"),
                    license_subscription=licence,
                    stripe_invoice_id=paid_invoice.get("id"),
                    stripe_subscription_id=sub_id,
                    receipt_url=paid_invoice.get("hosted_invoice_url"),
                    performed_by=performed_by,
                    description=f"Seats increased {old_seats} -> {new_max_seats}",
                )

        return license_stripe_mutation.finalise(
            intent,
            revalidate=revalidate,
            write=write,
            # Undo at Stripe only where no money moved (DESIGN_PROPOSAL.md
            # §9d): a decrease, or an increase that raised no invoice. A
            # paid increase escalates; a human rolls it forward.
            compensate=revert if paid_invoice is None else None,
        )

    @staticmethod
    def initiate_overage_purchase(
        license_sub: LicenseSubscription,
        requesting_user,
        total_blocks: int,
        allocations: dict,
        success_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
        payment_method: str = "stripe",
        credit_request_id=None,
    ) -> dict:
        """
        SINGLE entry point for purchasing/granting teacher overage blocks
        under a license, for BOTH actor types:

          - Super admin -> immediate, atomic OFFLINE grant. No Stripe
            charge. Returns {"action": "granted", ...}.
          - The license's own admin_user (school admin), payment_method=
            "stripe" (default) -> creates a Stripe Checkout Session and
            returns immediately with NOTHING granted yet. Returns
            {"action": "checkout", ...}. Credits are granted only once
            checkout.session.completed confirms payment (see
            StripeWebhookHandler._handle_license_overage_checkout_
            completed).
          - The license's own admin_user, payment_method="offline_request"
            -> records a LicenseOverageOfflineRequest for superadmin
            review (paying outside Stripe — bank transfer, invoice,
            cash). Returns {"action": "offline_request_pending", ...}.
            NOTHING is granted here either — see
            approve_overage_offline_request.

        This works identically regardless of license_sub.billing_method —
        an OFFLINE-billed license's school admin can still purchase
        overage via Stripe Checkout here (a customer is lazily
        created/reused via StripeCustomerService.get_or_create_license_
        customer if one doesn't already exist), exactly as for a
        STRIPE-billed license.

        Any caller who is neither of the two above is rejected — this is
        enforced here defensively even though the view's permission class
        (IsSchoolAdminOrSuperAdmin) should already have filtered them out;
        money-moving code must not rely on a single layer of defense.

        Concurrency: a short-lived per-license lock prevents two
        concurrent purchase requests for the same license from both
        passing validation against the same (about-to-become-stale) state.
        Held across the WHOLE call including any Stripe call, mirroring
        IndividualPlanChangeService.select_plan's lock pattern.

        Raises:
            ValueError: for any validation failure, business-rule
                rejection, or Stripe API error (wrapped with a clean
                message).
        """
        lock_key = f"billing:license_overage:{license_sub.id}"
        if not cache.add(
            lock_key,
            "1",
            timeout=LicenseSubscriptionService._OVERAGE_LOCK_TIMEOUT_SECONDS,
        ):
            raise BillingRequestError(
                "An overage purchase is already being processed for this "
                "license. Please wait a moment and try again."
            )

        try:
            # Fresh, UNLOCKED read — deliberately no select_for_update()
            # here. This method only branches and validates; the two
            # branches below take their own tightly-scoped locks
            # immediately before mutating anything, and neither branch
            # ever holds a DB lock across the network call to Stripe.
            license_sub = LicenseSubscription.objects.select_related("plan").get(
                pk=license_sub.pk
            )

            is_super = LicenseSubscriptionService._is_superadmin_actor(requesting_user)
            is_school_admin = LicenseSubscriptionService._is_license_school_admin_actor(
                license_sub, requesting_user
            )

            if not is_super and not is_school_admin:
                raise BillingRequestError(
                    "You are not authorized to purchase overage for this license."
                )

            LicenseSubscriptionService._validate_overage_purchase_request(
                license_sub, allocations, total_blocks
            )

            if is_super:
                return LicenseSubscriptionService._grant_overage_offline(
                    license_sub,
                    requesting_user,
                    total_blocks,
                    allocations,
                    credit_request_id=credit_request_id,
                )

            if payment_method == "offline_request":
                return LicenseSubscriptionService.request_overage_offline(
                    license_sub,
                    requesting_user,
                    total_blocks,
                    allocations,
                    credit_request_id=credit_request_id,
                )

            if not success_url or not cancel_url:
                raise BillingRequestError(
                    "success_url and cancel_url are required to start checkout."
                )

            return LicenseSubscriptionService._create_overage_checkout(
                license_sub,
                requesting_user,
                total_blocks,
                allocations,
                success_url,
                cancel_url,
                credit_request_id=credit_request_id,
            )
        finally:
            cache.delete(lock_key)

    @staticmethod
    def _grant_overage_blocks(
        block_size: int,
        blocks_by_teacher: dict,
        allocation_by_teacher: dict,
        ledger_type,
        reference_fn,
        metadata_fn,
    ) -> list:
        """
        Shared core of overage credit granting, used by
        _grant_overage_offline (superadmin comp-grant path), the Stripe
        checkout-completed webhook, and approve_overage_offline_request.

        Callers own locking and deciding WHICH allocations are grantable —
        this grants to exactly the allocations it's handed, nothing more:
          - `blocks_by_teacher`: {str(teacher_id): int blocks}, already
            filtered down to whoever should actually be granted.
          - `allocation_by_teacher`: {str(teacher_id): SchoolCreditAllocation},
            already select_for_update()'d by the caller.
          - `reference_fn`/`metadata_fn`: callables(teacher_id_str, blocks)
            -> str / dict, so each call site keeps its own distinct
            CreditLedger wording (Stripe metadata, superadmin-grant
            metadata, offline-approval metadata) without this helper
            knowing about any of those specifics.

        Overage blocks never expire (expires_at=None) — deliberately NOT
        tied to license_sub.billing_cycle_end. A purchased/granted block
        is a standing balance the school/teacher paid for (or was
        comp-granted); consumption order already guarantees it's drawn
        down last, after every free/rollover bucket, so tying it to the
        cycle it happened to be granted in would forfeit paid-for value
        the customer never got a chance to use.

        Must be called from within an existing @transaction.atomic block —
        does not open its own.

        Returns a list of {"teacher_id", "teacher_email", "blocks",
        "credits_granted"} dicts, one per allocation granted.
        """
        granted_details = []

        for teacher_id_str, blocks in blocks_by_teacher.items():
            allocation = allocation_by_teacher[teacher_id_str]
            teacher = allocation.user
            wallet, _ = CreditWallet.objects.get_or_create(user=teacher)
            raw_credits = blocks * block_size

            bucket = CreditBucket.objects.create(
                wallet=wallet,
                bucket_type=CreditBucketType.OVERAGE,
                total_credits=raw_credits,
                used_credits=0,
                expires_at=None,
            )

            CreditWallet.objects.filter(pk=wallet.pk).update(
                overage_blocks_used=F("overage_blocks_used") + blocks
            )

            CreditLedger.record(
                user=teacher,
                bucket=bucket,
                ledger_type=ledger_type,
                amount=raw_credits,
                reference=reference_fn(teacher_id_str, blocks),
                metadata=metadata_fn(teacher_id_str, blocks),
            )

            granted_details.append(
                {
                    "teacher_id": str(teacher.id),
                    "teacher_email": teacher.email,
                    "blocks": blocks,
                    "credits_granted": raw_credits,
                }
            )

        return granted_details

    @staticmethod
    @transaction.atomic
    def _grant_overage_offline(
        license_sub: LicenseSubscription,
        performed_by,
        total_blocks: int,
        allocations: dict,
        credit_request_id=None,
    ) -> dict:
        """
        Super-admin path: grants overage blocks to teachers immediately,
        with NO Stripe charge — an administrative grant on behalf of the
        school (comp, negotiated deal, invoiced outside Stripe, etc.).

        All-or-nothing: every listed teacher is re-validated under lock
        before ANY bucket is created. Unlike the checkout path (where
        money has already changed hands and partial fulfillment must be
        tolerated), there's no reason to ever half-apply an unpaid,
        purely-administrative grant — if any teacher is no longer valid,
        the whole request is rejected and the caller can retry with a
        corrected allocation.
        """
        license_sub = LicenseSubscription.objects.select_for_update().get(
            pk=license_sub.pk
        )
        plan = license_sub.plan

        teacher_ids = list(allocations.keys())
        locked_allocations = list(
            SchoolCreditAllocation.objects.select_for_update()
            .filter(
                LicenseSubscriptionService._overage_eligible_allocations_q(license_sub),
                license_subscription=license_sub,
                user_id__in=teacher_ids,
                is_active=True,
            )
            .select_related("user")
        )
        found_ids = {str(a.user_id) for a in locked_allocations}
        missing = {str(t) for t in teacher_ids} - found_ids
        if missing:
            raise BillingRequestError(
                f"Teachers not active under this license: {', '.join(sorted(missing))}"
            )

        alloc_by_teacher = {str(a.user_id): a for a in locked_allocations}

        billing_record = LicenseBillingRecord.objects.create(
            license_subscription=license_sub,
            record_type=LicenseBillingRecordType.MANUAL_OVERAGE_GRANT,
            amount_paid_cents=None,
            notes=(
                f"Superadmin overage grant — {total_blocks} block(s) across "
                f"{len(allocations)} teacher(s). No Stripe charge; bill the "
                f"school outside the platform if applicable."
            ),
            performed_by=performed_by,
        )

        granted_details = LicenseSubscriptionService._grant_overage_blocks(
            block_size=plan.overage_block_size,
            blocks_by_teacher=allocations,
            allocation_by_teacher=alloc_by_teacher,
            ledger_type=CreditLedgerType.GRANT,
            reference_fn=lambda teacher_id_str, blocks: (
                f"Superadmin overage grant ({blocks} block(s)) — "
                f"license {license_sub.id}"
            ),
            metadata_fn=lambda teacher_id_str, blocks: {
                "license_id": str(license_sub.id),
                "blocks": blocks,
                "granted_by": performed_by.email,
                "manual": True,
                "purchase_channel": "SUPERADMIN_OFFLINE",
            },
        )

        BillingTransactionService.record(
            source=BillingTransactionSource.LICENSE,
            transaction_type=BillingTransactionType.LICENSE_OFFLINE_MANUAL_OVERAGE_GRANT,
            status=BillingTransactionStatus.MANUAL,
            billing_method=BillingTransactionMethod.OFFLINE,
            amount_cents=0,
            license_subscription=license_sub,
            license_billing_record=billing_record,
            performed_by=performed_by,
            description=(
                f"Superadmin overage grant — "
                f"{total_blocks * plan.display_overage_block_size:,} AI credit(s) "
                f"across {len(allocations)} teacher(s)"
            ),
            occurred_at=timezone.now(),
        )

        # Epic B1c: a credit request answered by a super admin's grant.
        from . import credit_requests

        credit_requests.on_purchase_fulfilled(
            credit_request_id,
            granted_teacher_ids=[d["teacher_id"] for d in granted_details],
            granted_blocks={d["teacher_id"]: d["blocks"] for d in granted_details},
            actor=performed_by,
        )
        logger.info(
            "Superadmin %s granted %d overage block(s) across %d teacher(s) "
            "under license %s (offline, no Stripe charge).",
            performed_by.id,
            total_blocks,
            len(allocations),
            license_sub.id,
        )

        return {
            "action": "granted",
            "total_blocks": total_blocks,
            "allocations": granted_details,
        }

    @staticmethod
    def _create_overage_checkout(
        license_sub: LicenseSubscription,
        requesting_user,
        total_blocks: int,
        allocations: dict,
        success_url: str,
        cancel_url: str,
        credit_request_id=None,
    ) -> dict:
        """
        School-admin path: creates a Stripe Checkout Session (mode=
        "payment") for total_blocks worth of overage credit. NOTHING is
        granted here — fulfillment happens only in
        StripeWebhookHandler._handle_license_overage_checkout_completed.

        Uses Checkout's own hosted payment collection rather than
        confirming a PaymentIntent against a pre-saved default payment
        method — this means a card does NOT need to already be on file
        (via setup-payment-method) to purchase overage; Checkout collects
        it directly. Passing `customer=` still lets Stripe offer any
        already-saved payment methods for that customer, so returning
        admins aren't forced to re-enter a card every time.

        Deliberately does NOT hold any DB row lock while calling Stripe —
        the LicenseOveragePurchaseIntent row is a plain insert (nothing
        else can reference it until this method returns its id), and nothing
        else is mutated until the webhook fires.
        """

        from billing.stripe_service import StripeCustomerService

        plan = license_sub.plan
        amount_cents = total_blocks * plan.overage_block_price

        customer_id = StripeCustomerService.get_or_create_license_customer(
            license_sub, requesting_user
        )

        intent = LicenseOveragePurchaseIntent.objects.create(
            license_subscription=license_sub,
            initiated_by=requesting_user,
            total_blocks=total_blocks,
            allocations={str(k): int(v) for k, v in allocations.items()},
            block_size_snapshot=plan.overage_block_size,
            unit_price_cents_snapshot=plan.overage_block_price,
            amount_cents=amount_cents,
            status=LicenseOveragePurchaseStatus.PENDING,
            credit_request_id=credit_request_id,
        )
        metadata = {
            "flow": "license_overage_purchase_checkout",
            "license_id": str(license_sub.id),
            "intent_id": str(intent.id),
        }
        if credit_request_id:
            # Epic B1c (review r2 M-e): fulfilment finds the request even if
            # approve never linked it.
            metadata["credit_request_id"] = str(credit_request_id)
        try:
            session = stripe.checkout.Session.create(
                customer=customer_id,
                mode="payment",
                line_items=[
                    {
                        "price": plan.stripe_overage_price_id,
                        "quantity": total_blocks,
                    }
                ],
                success_url=success_url,
                cancel_url=cancel_url,
                metadata=metadata,
            )
        except stripe.error.StripeError as exc:
            # Nothing was charged. Mark the intent FAILED so it doesn't
            # linger as a phantom PENDING row.
            intent.status = LicenseOveragePurchaseStatus.FAILED
            intent.failure_reason = (
                f"Checkout session creation failed: {stripe_error_label(exc)}"
            )
            intent.save(update_fields=["status", "failure_reason", "updated_at"])
            # Owner 2026-11-26 (2A): the sentence the teacher overage
            # checkout shows; Stripe's error stays in failure_reason.
            from billing.stripe_service import CHECKOUT_FAILED_MESSAGE

            raise BillingRequestError(CHECKOUT_FAILED_MESSAGE) from exc

        # The intent_id is already embedded in the Stripe session's
        # metadata regardless of whether this second save succeeds — so
        # even if the process crashes right here, the webhook can still
        # find and fulfill this intent via metadata alone.
        intent.stripe_checkout_session_id = session.id
        # Epic B1c (review r2 TTL): the stale-APPROVED sweep's clock is the
        # session's own expiry, not an assumed 24 hours.
        expires_at = getattr(session, "expires_at", None)
        intent.session_expires_at = (
            datetime.fromtimestamp(int(expires_at), tz=dt_timezone.utc)
            if expires_at
            else None
        )
        intent.save(
            update_fields=[
                "stripe_checkout_session_id",
                "session_expires_at",
                "updated_at",
            ]
        )

        logger.info(
            "Created license overage checkout session %s for license %s "
            "(intent %s, %d block(s), %d cents), initiated by %s.",
            session.id,
            license_sub.id,
            intent.id,
            total_blocks,
            amount_cents,
            requesting_user.id,
        )

        return {
            "action": "checkout",
            "checkout_url": session.url,
            "checkout_session_id": session.id,
            "intent_id": str(intent.id),
            "total_blocks": total_blocks,
            "amount_cents": amount_cents,
        }

    # ------------------------------------------------------------------
    # Offline (off-app payment) overage requests
    # ------------------------------------------------------------------

    @staticmethod
    @transaction.atomic
    def request_overage_offline(
        license_sub: LicenseSubscription,
        requesting_user,
        total_blocks: int,
        allocations: dict,
        credit_request_id=None,
    ) -> dict:
        """
        School-admin path (payment_method="offline_request"): records a
        request to purchase overage blocks paid for OUTSIDE Stripe (bank
        transfer, invoice, cash, etc.). Nothing is granted here — a
        superadmin must review and call approve_overage_offline_request
        or reject_overage_offline_request before any credit moves.

        Called from within initiate_overage_purchase, under the SAME
        per-license cache lock already held there. This branch makes no
        network call, so holding that lock across it costs nothing extra
        and keeps the "prevent two concurrent purchase requests for the
        same license from racing" guarantee uniform across all three
        branches (immediate grant / Stripe checkout / offline request).
        """
        plan = license_sub.plan
        amount_cents_quoted = total_blocks * plan.overage_block_price

        request_obj = LicenseOverageOfflineRequest.objects.create(
            license_subscription=license_sub,
            requested_by=requesting_user,
            total_blocks=total_blocks,
            allocations={str(k): int(v) for k, v in allocations.items()},
            block_size_snapshot=plan.overage_block_size,
            unit_price_cents_snapshot=plan.overage_block_price,
            amount_cents_quoted=amount_cents_quoted,
            credit_request_id=credit_request_id,
        )

        logger.info(
            "License %s: %s requested %d offline overage block(s) across "
            "%d teacher(s) — request %s awaiting superadmin review.",
            license_sub.id,
            requesting_user.id,
            total_blocks,
            len(allocations),
            request_obj.id,
        )

        LicenseSubscriptionService._notify_super_admins_offline_overage_pending(
            request_obj
        )

        return {
            "action": "offline_request_pending",
            "request_id": str(request_obj.id),
            "total_blocks": total_blocks,
            "amount_cents": amount_cents_quoted,
        }

    @staticmethod
    @transaction.atomic
    def approve_overage_offline_request(
        request_obj: LicenseOverageOfflineRequest,
        performed_by,
        amount_confirmed_cents: int,
        payment_reference: Optional[str] = None,
        payment_method_label: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> LicenseOverageOfflineRequest:
        """
        Superadmin-only. Re-validates the license and every allocated
        teacher's active status UNDER LOCK at approval time — the request
        may have sat pending for days, during which the teacher roster or
        the license itself can have changed — and grants to whoever is
        still valid. Teachers no longer active are SKIPPED and recorded
        in skipped_allocations rather than blocking the whole approval
        (mirrors the Stripe webhook's partial-fulfillment behavior: the
        school has a real financial claim against this specific
        allocation, so an administrative reshuffle of one teacher
        shouldn't hold the rest hostage).
        """
        lock_key = f"billing:license_overage:{request_obj.license_subscription_id}"
        if not cache.add(
            lock_key,
            "1",
            timeout=LicenseSubscriptionService._OVERAGE_LOCK_TIMEOUT_SECONDS,
        ):
            raise BillingRequestError(
                "An overage purchase is already being processed for this "
                "license. Please wait a moment and try again."
            )

        try:
            request_obj = LicenseOverageOfflineRequest.objects.select_for_update().get(
                pk=request_obj.pk
            )
            if request_obj.status != LicenseOverageOfflineRequestStatus.PENDING:
                raise BillingRequestError("This request has already been reviewed.")

            license_sub = LicenseSubscription.objects.select_for_update().get(
                pk=request_obj.license_subscription_id
            )

            if not license_sub.is_active:
                request_obj.status = LicenseOverageOfflineRequestStatus.REJECTED
                request_obj.rejection_reason = (
                    "License is no longer active — cannot grant overage. "
                    "Reconcile any offline payment already received "
                    "outside the platform."
                )
                request_obj.reviewed_by = performed_by
                request_obj.reviewed_at = timezone.now()
                request_obj.save(
                    update_fields=[
                        "status",
                        "rejection_reason",
                        "reviewed_by",
                        "reviewed_at",
                        "updated_at",
                    ]
                )
                logger.error(
                    "Offline overage request %s auto-rejected on approval "
                    "attempt: license %s is no longer active.",
                    request_obj.id,
                    license_sub.id,
                )
                # Epic B1c: the license ended, so its credit request closes.
                from . import credit_requests

                credit_requests.on_purchase_fulfilled(
                    request_obj.credit_request_id,
                    granted_teacher_ids=[],
                    offline_request=request_obj,
                    actor=performed_by,
                    close_reason=credit_requests.LICENSE_ENDED,
                )
                LicenseSubscriptionService._notify_school_admin_offline_overage_rejected(
                    request_obj
                )
                return request_obj

            teacher_ids = list(request_obj.allocations.keys())
            active_allocations = {
                str(a.user_id): a
                for a in SchoolCreditAllocation.objects.select_for_update()
                .filter(
                    LicenseSubscriptionService._overage_eligible_allocations_q(
                        license_sub
                    ),
                    license_subscription=license_sub,
                    user_id__in=teacher_ids,
                    is_active=True,
                )
                .select_related("user")
            }

            skipped = []
            blocks_by_teacher = {}
            for teacher_id_str, blocks in request_obj.allocations.items():
                if teacher_id_str in active_allocations:
                    blocks_by_teacher[teacher_id_str] = blocks
                else:
                    skipped.append({"teacher_id": teacher_id_str, "blocks": blocks})

            fulfilled = LicenseSubscriptionService._grant_overage_blocks(
                block_size=request_obj.block_size_snapshot,
                blocks_by_teacher=blocks_by_teacher,
                allocation_by_teacher=active_allocations,
                ledger_type=CreditLedgerType.PURCHASE,
                reference_fn=lambda teacher_id_str, blocks: (
                    f"Offline overage request approved — "
                    f"{payment_method_label or 'off-app payment'}"
                ),
                metadata_fn=lambda teacher_id_str, blocks: {
                    "license_id": str(license_sub.id),
                    "request_id": str(request_obj.id),
                    "requested_by": (
                        request_obj.requested_by.email
                        if request_obj.requested_by
                        else None
                    ),
                    "approved_by": performed_by.email,
                    "blocks_purchased": blocks,
                    "payment_reference": payment_reference,
                    "payment_method_label": payment_method_label,
                },
            )

            if not fulfilled:
                logger.error(
                    "Offline overage request %s approved but EVERY "
                    "allocated teacher was no longer active — 0/%d "
                    "granted. Needs manual follow-up. License %s.",
                    request_obj.id,
                    len(request_obj.allocations),
                    license_sub.id,
                )
            elif skipped:
                logger.error(
                    "Offline overage request %s PARTIALLY fulfilled on "
                    "approval: %d/%d teachers granted, %d skipped (no "
                    "longer active). License %s.",
                    request_obj.id,
                    len(fulfilled),
                    len(request_obj.allocations),
                    len(skipped),
                    license_sub.id,
                )

            request_obj.status = LicenseOverageOfflineRequestStatus.APPROVED
            request_obj.amount_confirmed_cents = amount_confirmed_cents
            request_obj.payment_reference = payment_reference
            request_obj.payment_method_label = payment_method_label
            request_obj.fulfilled_allocations = fulfilled
            request_obj.skipped_allocations = skipped
            request_obj.reviewed_by = performed_by
            request_obj.reviewed_at = timezone.now()

            billing_record = LicenseBillingRecord.objects.create(
                license_subscription=license_sub,
                record_type=LicenseBillingRecordType.OFFLINE_OVERAGE_REQUEST_APPROVED,
                amount_paid_cents=amount_confirmed_cents,
                payment_reference=payment_reference,
                payment_method_label=payment_method_label,
                notes=notes,
                performed_by=performed_by,
            )
            request_obj.license_billing_record = billing_record
            # B1a 3b: with the switch on, the skipped share is recorded as
            # owed back, for the super admin to refund by hand.
            refund_due = departed_share_refund.enabled() and bool(skipped)
            if refund_due:
                LicenseBillingRecord.objects.create(
                    license_subscription=license_sub,
                    record_type=LicenseBillingRecordType.OFFLINE_OVERAGE_REFUND_DUE,
                    amount_paid_cents=None,
                    payment_reference=payment_reference,
                    payment_method_label=payment_method_label,
                    notes=departed_share_refund.text(
                        "offline_record_notes",
                        amount=departed_share_refund.format_amount(
                            LicenseSubscriptionService._offline_share_owed(
                                request_obj, skipped
                            )
                        ),
                    ),
                    performed_by=performed_by,
                )
            request_obj.save(
                update_fields=[
                    "status",
                    "amount_confirmed_cents",
                    "payment_reference",
                    "payment_method_label",
                    "fulfilled_allocations",
                    "skipped_allocations",
                    "reviewed_by",
                    "reviewed_at",
                    "license_billing_record",
                    "updated_at",
                ]
            )

            BillingTransactionService.record(
                source=BillingTransactionSource.LICENSE,
                transaction_type=BillingTransactionType.LICENSE_OFFLINE_OVERAGE_PURCHASE,
                status=BillingTransactionStatus.PAID,
                billing_method=BillingTransactionMethod.OFFLINE,
                amount_cents=amount_confirmed_cents,
                license_subscription=license_sub,
                license_billing_record=billing_record,
                performed_by=performed_by,
                description=(
                    f"Offline overage request approved — "
                    f"{request_obj.total_blocks * (request_obj.block_size_snapshot // CONVERSION_FACTOR):,} "
                    f"AI credit(s) across {len(request_obj.allocations)} teacher(s)"
                    + (
                        " "
                        + departed_share_refund.text(
                            "history_suffix_offline", n=len(skipped)
                        )
                        if refund_due
                        else (
                            f" ({len(skipped)} skipped, needs review)"
                            if skipped
                            else ""
                        )
                    )
                ),
                occurred_at=timezone.now(),
            )

            logger.info(
                "Offline overage request %s approved by %s: %d block(s) "
                "granted across %d/%d teacher(s) for license %s.",
                request_obj.id,
                performed_by.id,
                request_obj.total_blocks,
                len(fulfilled),
                len(request_obj.allocations),
                license_sub.id,
            )

            # Epic B1c: the credit request this answers, granted (or closed
            # if its teacher was skipped).
            from . import credit_requests

            credit_requests.on_purchase_fulfilled(
                request_obj.credit_request_id,
                granted_teacher_ids=[d["teacher_id"] for d in fulfilled],
                granted_blocks={d["teacher_id"]: d["blocks"] for d in fulfilled},
                offline_request=request_obj,
                actor=performed_by,
            )
            LicenseSubscriptionService._notify_school_admin_offline_overage_approved(
                request_obj
            )
            return request_obj
        finally:
            cache.delete(lock_key)

    @staticmethod
    @transaction.atomic
    def reject_overage_offline_request(
        request_obj: LicenseOverageOfflineRequest,
        performed_by,
        rejection_reason: str,
    ) -> LicenseOverageOfflineRequest:
        """
        Superadmin-only. No credits are touched and no billing record is
        created — nothing financial happened. The select_for_update() +
        status guard alone is enough to prevent a double-reject or a
        reject-after-approve race, since only approval ever grants.
        """
        request_obj = LicenseOverageOfflineRequest.objects.select_for_update().get(
            pk=request_obj.pk
        )
        if request_obj.status != LicenseOverageOfflineRequestStatus.PENDING:
            raise BillingRequestError("This request has already been reviewed.")

        request_obj.status = LicenseOverageOfflineRequestStatus.REJECTED
        request_obj.rejection_reason = rejection_reason
        request_obj.reviewed_by = performed_by
        request_obj.reviewed_at = timezone.now()
        request_obj.save(
            update_fields=[
                "status",
                "rejection_reason",
                "reviewed_by",
                "reviewed_at",
                "updated_at",
            ]
        )

        logger.info(
            "Offline overage request %s rejected by %s: %s",
            request_obj.id,
            performed_by.id,
            rejection_reason,
        )
        # Epic B1c (review r2 M-d): its credit request waits again.
        from . import credit_requests

        credit_requests.on_offline_rejected(request_obj)

        LicenseSubscriptionService._notify_school_admin_offline_overage_rejected(
            request_obj
        )

        return request_obj

    @staticmethod
    def _notify_super_admins_offline_overage_pending(
        request_obj: LicenseOverageOfflineRequest,
    ) -> None:
        """
        Best-effort — must never raise out of request_overage_offline.
        Money-related, so this is NOT gated behind any per-user
        notification preference; fires to every active super admin.
        """
        license_sub = request_obj.license_subscription
        school = license_sub.school
        requested_by = request_obj.requested_by

        teacher_breakdown = (
            LicenseSubscriptionService._build_offline_overage_teacher_breakdown(
                request_obj
            )
        )

        context = {
            "school": school,
            "license_subscription": license_sub,
            "requested_by": requested_by,
            "total_blocks": request_obj.total_blocks,
            "amount_cents_quoted": request_obj.amount_cents_quoted,
            "amount_quoted_display": f"{request_obj.amount_cents_quoted / 100:.2f}",
            "teacher_breakdown": teacher_breakdown,
            "request_id": str(request_obj.id),
            "current_year": timezone.now().year,
            "support_email": settings.SUPPORT_EMAIL,
        }

        def _dispatch():
            recipients = list(
                CustomUser.objects.filter(
                    user_type=UserTypes.SUPER_ADMIN,
                    is_superuser=True,
                    is_active=True,
                    email__isnull=False,
                ).exclude(email="")
            )
            for admin in recipients:
                try:
                    html_message = render_to_string(
                        "email/license_overage_offline_request_pending.html",
                        context={**context, "admin": admin},
                    )
                    send_email_task.delay(
                        subject=f"New offline overage request pending — {school.name}",
                        message=(
                            f"{school.name} has requested {request_obj.total_blocks} "
                            "offline overage block(s). Review it in the admin dashboard."
                        ),
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[admin.email],
                        html_message=html_message,
                    )
                except Exception:
                    logger.exception(
                        "Failed to queue offline-overage-pending email to "
                        "super admin %s for request %s.",
                        admin.id,
                        request_obj.id,
                    )

        transaction.on_commit(_dispatch)

    @staticmethod
    def _offline_share_owed(request_obj, skipped) -> int:
        """The skipped teachers' share of an offline payment, never more
        than what was confirmed as paid."""
        share = departed_share_refund.share_cents(
            skipped, request_obj.unit_price_cents_snapshot
        )
        return min(share, int(request_obj.amount_confirmed_cents or 0))

    @staticmethod
    def _notify_school_admin_offline_overage_approved(
        request_obj: LicenseOverageOfflineRequest,
    ) -> None:
        """Best-effort — must never raise out of approve_overage_offline_request."""
        license_sub = request_obj.license_subscription
        school = license_sub.school
        requested_by = request_obj.requested_by

        context = {
            "school": school,
            "total_blocks": request_obj.total_blocks,
            "amount_confirmed_cents": request_obj.amount_confirmed_cents,
            "amount_confirmed_display": f"{request_obj.amount_confirmed_cents / 100:.2f}",
            "payment_reference": request_obj.payment_reference,
            "fulfilled_allocations": request_obj.fulfilled_allocations or [],
            "skipped_allocations": request_obj.skipped_allocations or [],
            "reviewed_by": request_obj.reviewed_by,
            "current_year": timezone.now().year,
            "support_email": settings.SUPPORT_EMAIL,
        }
        skipped = request_obj.skipped_allocations or []
        if departed_share_refund.enabled() and skipped:
            # B1a 3b: the not-credited sentence says the share is owed back.
            context["not_credited_text"] = departed_share_refund.text(
                "approval_email_not_credited",
                amount=departed_share_refund.format_amount(
                    LicenseSubscriptionService._offline_share_owed(request_obj, skipped)
                ),
            )
        recipient_email = requested_by.email if requested_by else None

        def _dispatch():
            if not recipient_email:
                return
            try:
                html_message = render_to_string(
                    "email/license_overage_offline_request_approved.html",
                    context=context,
                )
                send_email_task.delay(
                    subject=f"Your overage request has been approved — {school.name}",
                    message=(
                        f"Your offline overage request for {request_obj.total_blocks} "
                        "block(s) has been approved."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[recipient_email],
                    html_message=html_message,
                )
            except Exception:
                logger.exception(
                    "Failed to queue offline-overage-approved email to the "
                    "requester of request %s.",
                    request_obj.id,
                )

        transaction.on_commit(_dispatch)

    @staticmethod
    def _notify_school_admin_offline_overage_rejected(
        request_obj: LicenseOverageOfflineRequest,
    ) -> None:
        """Best-effort — must never raise out of the caller."""
        license_sub = request_obj.license_subscription
        school = license_sub.school
        requested_by = request_obj.requested_by

        context = {
            "school": school,
            "total_blocks": request_obj.total_blocks,
            "rejection_reason": request_obj.rejection_reason,
            "reviewed_by": request_obj.reviewed_by,
            "current_year": timezone.now().year,
            "support_email": settings.SUPPORT_EMAIL,
        }
        recipient_email = requested_by.email if requested_by else None

        def _dispatch():
            if not recipient_email:
                return
            try:
                html_message = render_to_string(
                    "email/license_overage_offline_request_rejected.html",
                    context=context,
                )
                send_email_task.delay(
                    subject=f"Your overage request was not approved — {school.name}",
                    message=(
                        f"Your offline overage request for {request_obj.total_blocks} "
                        f"block(s) was not approved: {request_obj.rejection_reason}"
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[recipient_email],
                    html_message=html_message,
                )
            except Exception:
                logger.exception(
                    "Failed to queue offline-overage-rejected email to the "
                    "requester of request %s.",
                    request_obj.id,
                )

        transaction.on_commit(_dispatch)

    @staticmethod
    def _build_offline_overage_teacher_breakdown(
        request_obj: LicenseOverageOfflineRequest,
    ) -> list:
        """
        Per-teacher breakdown for both the review-table serializer and
        the pending-request email — includes a LIVE is_currently_active
        flag (not cached) since the roster can drift while a request
        sits pending. Also includes `user_type` so a reviewer can tell a
        regular teacher allocation apart from the license admin's own
        analytics allocation (SCHOOL_ADMIN) when the admin has bought
        overage for themselves.
        """
        teacher_ids = list(request_obj.allocations.keys())
        allocations_by_teacher = {
            str(a.user_id): a
            for a in SchoolCreditAllocation.objects.filter(
                license_subscription_id=request_obj.license_subscription_id,
                user_id__in=teacher_ids,
            ).select_related("user")
        }

        breakdown = []
        for teacher_id_str, blocks in request_obj.allocations.items():
            allocation = allocations_by_teacher.get(teacher_id_str)
            is_currently_active = bool(allocation and allocation.is_active)
            teacher = allocation.user if allocation else None
            breakdown.append(
                {
                    "teacher_id": teacher_id_str,
                    "teacher_email": teacher.email if teacher else None,
                    "teacher_name": teacher.get_full_name() if teacher else None,
                    "user_type": teacher.user_type if teacher else None,
                    "blocks": blocks,
                    "credits": blocks * request_obj.block_size_snapshot,
                    "is_currently_active": is_currently_active,
                }
            )
        return breakdown

    @staticmethod
    def _report_owed_refreshes(license_sub, allocations, now) -> None:
        """H-81: before a renewal overwrites the allocations' due times, log
        (ERROR, ids only) each monthly refresh that came due in the ending
        cycle and was never made. Beat was down from the due time to the
        cycle's end, where the refresh task stops serving it. Detection
        only: nothing is granted here."""
        until = min(license_sub.billing_cycle_end, now)
        for allocation in allocations:
            due = allocation.next_credit_grant_at
            if due is None:
                continue
            stored = allocation.grant_anchor_at
            anchor = allocation_anchor(
                stored,
                max(allocation.created_at, license_sub.billing_cycle_start),
                due,
            )
            # H-98: only a due time on the STORED anchor's chain is trusted
            # inside the cycle's last week. `allocation_anchor` returns the
            # stored anchor only while the due time is near one of its
            # points; a fallback, or the due time itself, is not one.
            owed = grants_owed(
                anchor,
                due,
                until,
                on_stored_anchor=stored is not None and anchor == stored,
            )
            if owed:
                logger.error(
                    "License %s renewal: allocation %s (user %s) is owed %d "
                    "monthly refresh(es): due from %s, never made before the "
                    "cycle ended at %s.",
                    license_sub.id,
                    allocation.id,
                    allocation.user_id,
                    owed,
                    due,
                    license_sub.billing_cycle_end,
                )

    @staticmethod
    @transaction.atomic
    def _refresh_teacher_credits(allocation: SchoolCreditAllocation, now=None) -> None:
        """
        Refresh a teacher's monthly credits: expire current monthly bucket,
        apply rollover, and create a new monthly bucket.
        Called by the monthly refresh task, which passes its start time as
        `now` (billing/refresh_timing.py).
        """

        teacher = allocation.user
        wallet = teacher.credit_wallet
        license_sub = allocation.license_subscription
        now = now or timezone.now()

        # H-88: the next due time comes from the allocation's anchor and the
        # due time being served, not from `now`. `now + 1 month` clamped a
        # 31st to the 28th for good (13 refreshes in a 12-month contract)
        # and drifted by every late run. Capped at the contract's end: the
        # renewal owns that boundary.
        served_due = allocation.next_credit_grant_at or now
        anchor = allocation_anchor(
            allocation.grant_anchor_at,
            max(allocation.created_at, license_sub.billing_cycle_start),
            served_due,
        )
        period, next_refresh = next_monthly_grant(
            anchor, served_due, license_sub.billing_cycle_end
        )
        if served_due + timedelta(days=1) < now:
            # A missed run (an outage): the refresh is still owed and is
            # made now, one per run, until the chain is current again.
            logger.warning(
                "Monthly refresh for allocation %s (license %s) caught up: "
                "the refresh due at %s (period %d) is made late.",
                allocation.id,
                license_sub.id,
                served_due,
                period - 1,
            )
        # A caught-up bucket lives a month from now, not to a due time that
        # has already passed (it would be born expired).
        bucket_due = (
            next_refresh
            if next_refresh > now
            else min(now + relativedelta(months=1), license_sub.billing_cycle_end)
        )

        # Open a new monthly consumption window, at most once per month per
        # LICENSE. total_credits_consumed is measured against
        # max_seats * plan.monthly_credits — a MONTHLY budget — but used to
        # be reset only at contract renewal, i.e. once every
        # contract_months. On a 12-month contract that meant one month's
        # usage was charged against all twelve, so every teacher enrolled
        # from month 2 onward received a 0-credit first month.
        #
        # Expressed as a single conditional UPDATE rather than a read-modify-
        # write because this method runs once per TEACHER: the WHERE clause
        # makes the first teacher's refresh win and every subsequent one in
        # the same month a no-op, so consumption recorded between teachers
        # refreshed on different days is never discarded.
        LicenseSubscription.objects.filter(
            Q(pk=license_sub.pk),
            Q(consumption_window_start__isnull=True)
            # H-93: the window is the licence's, so it reopens on the
            # licence's own monthly points (its cycle start plus k months),
            # not on the window's age: teachers anchored on different days
            # then share 12 windows a year, and a clamped date (28 Feb,
            # 30 Apr) is a point like any other. The same tolerance as the
            # refresh's due check (1a's F1): a run a few seconds before a
            # point refreshes the teacher, so it must reopen the window too.
            | Q(
                consumption_window_start__lt=latest_monthly_point(
                    license_sub.billing_cycle_start, refresh_due_by(now)
                )
            ),
        ).update(
            total_credits_consumed=0,
            consumption_window_start=now,
            updated_at=now,
        )

        LicenseSubscriptionService._rollover_and_grant_monthly_bucket(
            teacher=teacher,
            wallet=wallet,
            plan=license_sub.plan,
            grant_amount=allocation.monthly_allocation,
            new_expiry=grace_expiry(bucket_due, license_sub.billing_cycle_end),
            now=now,
            reference=f"Monthly grant for license {license_sub.id}",
            metadata={
                "license_id": str(license_sub.id),
                "allocation_id": str(allocation.id),
                "refresh_month": now.strftime("%Y-%m"),
            },
        )
        # 3. Update allocation's next_credit_grant_at. A row older than the
        # anchor field keeps the anchor just resolved for it, so its chain
        # is counted from one fixed moment from here on.
        allocation.next_credit_grant_at = next_refresh
        allocation.grant_anchor_at = anchor
        allocation.save(
            update_fields=["next_credit_grant_at", "grant_anchor_at", "updated_at"]
        )

        logger.info(
            "Refreshed monthly credits for teacher %s under license %s. "
            "Amount: %d, next refresh: %s",
            teacher.id,
            license_sub.id,
            # Was missing: four placeholders, three arguments, so %d
            # received the datetime and logging swallowed the resulting
            # formatting error — making this line useless for verifying
            # refresh behaviour.
            allocation.monthly_allocation,
            next_refresh,
        )

    @staticmethod
    @transaction.atomic
    def process_offline_renewal(
        license_sub: LicenseSubscription,
        performed_by: CustomUser,
        new_billing_cycle_end,
        amount_paid_cents: Optional[int] = None,
        payment_reference: Optional[str] = None,
        payment_method_label: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> LicenseSubscription:
        """
        Superadmin-triggered renewal for an OFFLINE-billed license. No
        idempotency early-return by design — unlike process_license_renewal
        (which must not double-fire off a Stripe webhook + Celery race),
        this is a deliberate human action and the superadmin may legitimately
        renew early (school paid ahead) or "late" relative to the old cycle
        end (paperwork lag). The row lock below only protects against a
        genuine accidental double-click, not against intentional re-renewal.
        """

        if license_sub.billing_method != LicenseBillingMethod.OFFLINE:
            raise BillingRequestError(
                f"License {license_sub.id} is billed via {license_sub.billing_method}, "
                "not OFFLINE. Use the Stripe renewal path instead."
            )

        license_sub = LicenseSubscription.objects.select_for_update().get(
            pk=license_sub.pk
        )

        if not license_sub.is_active:
            raise BillingRequestError(
                "Cannot renew an inactive license. Reactivate it first."
            )

        now = timezone.now()
        if new_billing_cycle_end <= now:
            raise BillingRequestError("new_billing_cycle_end must be in the future.")

        previous_cycle_end = license_sub.billing_cycle_end

        active_allocations = list(
            license_sub.allocations.filter(is_active=True).select_related(
                "user__credit_wallet"
            )
        )
        LicenseSubscriptionService._report_owed_refreshes(
            license_sub, active_allocations, now
        )

        renewed_count = 0
        failed_teachers = []

        for allocation in active_allocations:
            # `try` OUTSIDE `atomic()` — see the identical loop in
            # process_license_renewal for why the inverted form silently
            # commits a failed teacher's partial credit writes.
            try:
                with transaction.atomic():
                    teacher = allocation.user
                    wallet = teacher.credit_wallet

                    LicenseSubscriptionService._rollover_and_grant_monthly_bucket(
                        teacher=teacher,
                        wallet=wallet,
                        plan=license_sub.plan,
                        grant_amount=allocation.monthly_allocation,
                        new_expiry=grace_expiry(
                            now + relativedelta(months=1), new_billing_cycle_end
                        ),
                        now=now,
                        reference=f"Offline renewal allocation for license {license_sub.id}",
                        metadata={
                            "license_subscription_id": str(license_sub.id),
                            "allocation_id": str(allocation.id),
                            "renewal_type": "OFFLINE",
                        },
                    )

                    # The renewal restarts the teacher's month (H-88).
                    allocation.next_credit_grant_at = now + relativedelta(months=1)
                    allocation.grant_anchor_at = now
                    allocation.save(
                        update_fields=[
                            "next_credit_grant_at",
                            "grant_anchor_at",
                            "updated_at",
                        ]
                    )

                    wallet.overage_blocks_used = 0
                    wallet.save(update_fields=["overage_blocks_used", "updated_at"])

                renewed_count += 1
            except Exception as e:
                logger.error(
                    "Offline renewal: failed to refresh credits for teacher %s "
                    "under license %s: %s",
                    allocation.user_id,
                    license_sub.id,
                    type(e).__name__,
                    exc_info=True,
                )
                failed_teachers.append(allocation.user_id)

        license_sub.billing_cycle_start = now
        license_sub.billing_cycle_end = new_billing_cycle_end
        license_sub.total_credits_consumed = 0
        license_sub.consumption_window_start = now
        license_sub.save(
            update_fields=[
                "billing_cycle_start",
                "billing_cycle_end",
                "total_credits_consumed",
                "consumption_window_start",
                "updated_at",
            ]
        )

        billing_record = LicenseBillingRecord.objects.create(
            license_subscription=license_sub,
            record_type=LicenseBillingRecordType.RENEWED_OFFLINE,
            amount_paid_cents=amount_paid_cents,
            payment_reference=payment_reference,
            payment_method_label=payment_method_label,
            notes=notes,
            previous_billing_cycle_end=previous_cycle_end,
            new_billing_cycle_end=new_billing_cycle_end,
            performed_by=performed_by,
        )

        BillingTransactionService.record(
            source=BillingTransactionSource.LICENSE,
            transaction_type=BillingTransactionType.LICENSE_OFFLINE_RENEWAL,
            status=BillingTransactionStatus.MANUAL,
            billing_method=BillingTransactionMethod.OFFLINE,
            amount_cents=amount_paid_cents or 0,
            license_subscription=license_sub,
            license_billing_record=billing_record,
            performed_by=performed_by,
            description=notes
            or f"Offline renewal — cycle extended to {new_billing_cycle_end.date().isoformat()}",
            occurred_at=timezone.now(),
        )

        logger.info(
            "Offline renewal for license %s by %s: %d teacher(s) refreshed, "
            "%d failed. Cycle: %s -> %s.",
            license_sub.id,
            performed_by.id if performed_by else "unknown",
            renewed_count,
            len(failed_teachers),
            previous_cycle_end,
            new_billing_cycle_end,
        )

        return license_sub

    @staticmethod
    @license_stripe_mutation.with_stripe_budget
    def convert_license_to_offline(
        license_sub: LicenseSubscription,
        performed_by: CustomUser,
        notes: Optional[str] = None,
    ) -> LicenseSubscription:
        """
        Stop billing a licence through Stripe: delete its Stripe subscription
        and bill it offline from now on.

        H-28 (P0): the delete cannot be undone, and used to run inside the
        transaction that then wrote OFFLINE, so a failure after it left the
        school's subscription gone while the application still billed it as
        STRIPE. Now the delete is recorded as an intent first and runs in NO
        transaction (see billing/license_stripe_mutation.py). A delete whose
        response is lost or refused is read back from Stripe before it is
        classified. If the local write then fails, nothing can put the
        subscription back, so the intent is ESCALATED and a human is told;
        code never re-creates a subscription (DESIGN_PROPOSAL.md §6.1).
        """

        def write_offline(licence):
            licence.billing_method = LicenseBillingMethod.OFFLINE
            licence.stripe_subscription_id = None
            licence.stripe_status = None
            licence.save(
                update_fields=[
                    "billing_method",
                    "stripe_subscription_id",
                    "stripe_status",
                    "updated_at",
                ]
            )

            LicenseBillingRecord.objects.create(
                license_subscription=licence,
                record_type=LicenseBillingRecordType.CONVERTED_TO_OFFLINE,
                notes=notes,
                performed_by=performed_by,
            )

            logger.info(
                "License %s converted from STRIPE to OFFLINE billing by %s.",
                licence.id,
                performed_by.id if performed_by else "unknown",
            )

        # Phase A — or the whole operation, where Stripe is not involved.
        try:
            with transaction.atomic(durable=True):
                licence = LicenseSubscription.objects.select_for_update().get(
                    pk=license_sub.pk
                )
                if licence.billing_method == LicenseBillingMethod.OFFLINE:
                    raise BillingRequestError("License is already billed offline.")

                if not licence.stripe_subscription_id:
                    write_offline(licence)
                    return licence

                intent = license_stripe_mutation.record_intent(
                    licence,
                    LicenseStripeMutationOperation.CONVERT_TO_OFFLINE,
                    {
                        "billing_method": [
                            LicenseBillingMethod.STRIPE,
                            LicenseBillingMethod.OFFLINE,
                        ],
                        "deleted_stripe_subscription_id": licence.stripe_subscription_id,
                    },
                    performed_by,
                )
        except IntegrityError as exc:
            if license_stripe_mutation.is_guard_violation(exc):
                raise license_stripe_mutation.busy_error() from exc
            raise

        sub_id = intent.stripe_subscription_id

        def deleted():
            return (
                license_stripe_mutation.LicenceStripe.retrieve_subscription(sub_id).get(
                    "status"
                )
                == "canceled"
            )

        # Phases B and C.
        try:
            license_stripe_mutation.apply_at_stripe(
                intent,
                call=lambda **key: license_stripe_mutation.LicenceStripe.delete_subscription(
                    sub_id, **key
                ),
                reached=deleted,
                read_back_on=(stripe.error.InvalidRequestError,),
            )
        except stripe.error.StripeError as exc:
            license_stripe_mutation.log_provider_error(intent, exc)
            raise BillingRequestError(
                "Failed to cancel Stripe subscription."
                + license_stripe_mutation.TRY_AGAIN
            ) from exc

        # Phase D. There is no compensation: a deleted subscription cannot be
        # restored, only re-created, which would move money.
        def revalidate(current):
            if (
                current.billing_method != LicenseBillingMethod.STRIPE
                or current.stripe_subscription_id != sub_id
            ):
                raise license_stripe_mutation.LicenceMovedOn(
                    f"licence {current.id} changed while Stripe was being updated"
                )

        return license_stripe_mutation.finalise(
            intent, revalidate=revalidate, write=write_offline, compensate=None
        )

    @staticmethod
    @transaction.atomic
    def grant_manual_teacher_overage(
        license_sub: LicenseSubscription,
        teacher: CustomUser,
        blocks: int,
        performed_by: CustomUser,
        amount_paid_cents: Optional[int] = None,
        payment_reference: Optional[str] = None,
        payment_method_label: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> CreditBucket:
        if blocks <= 0:
            raise BillingRequestError("blocks must be a positive integer.")

        allocation = (
            SchoolCreditAllocation.objects.select_for_update()
            .filter(license_subscription=license_sub, user=teacher, is_active=True)
            .first()
        )
        if not allocation:
            raise BillingRequestError(
                f"{teacher.email} is not actively enrolled under this license."
            )

        plan = license_sub.plan
        wallet, _ = CreditWallet.objects.get_or_create(user=teacher)
        raw_credits = blocks * plan.overage_block_size

        # Overage never expires (expires_at=None) — the same invariant as
        # every other overage grant path (_grant_overage_blocks,
        # SubscriptionService.grant_overage_bucket, and the
        # test_overage_never_expires suite). This path used to set
        # expires_at=license_sub.billing_cycle_end, silently expiring
        # paid-for blocks at cycle end.
        bucket = CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.OVERAGE,
            total_credits=raw_credits,
            used_credits=0,
            expires_at=None,
        )

        CreditWallet.objects.filter(pk=wallet.pk).update(
            overage_blocks_used=F("overage_blocks_used") + blocks
        )

        CreditLedger.record(
            user=teacher,
            bucket=bucket,
            ledger_type=CreditLedgerType.GRANT,
            amount=raw_credits,
            reference=f"Manual overage grant ({blocks} block(s)) — license {license_sub.id}",
            metadata={
                "license_id": str(license_sub.id),
                "blocks": blocks,
                "granted_by": performed_by.email if performed_by else None,
                "manual": True,
            },
        )

        billing_record = LicenseBillingRecord.objects.create(
            license_subscription=license_sub,
            record_type=LicenseBillingRecordType.MANUAL_OVERAGE_GRANT,
            amount_paid_cents=amount_paid_cents,
            payment_reference=payment_reference,
            payment_method_label=payment_method_label,
            notes=notes
            or f"{blocks} overage block(s) manually granted to {teacher.email}.",
            performed_by=performed_by,
        )

        BillingTransactionService.record(
            source=BillingTransactionSource.LICENSE,
            transaction_type=BillingTransactionType.LICENSE_OFFLINE_MANUAL_OVERAGE_GRANT,
            status=(
                BillingTransactionStatus.PAID
                if amount_paid_cents
                else BillingTransactionStatus.MANUAL
            ),
            billing_method=license_sub.billing_method,
            amount_cents=amount_paid_cents or 0,
            license_subscription=license_sub,
            license_billing_record=billing_record,
            performed_by=performed_by,
            description=notes
            or (
                f"Manual overage grant — {raw_credits // CONVERSION_FACTOR:,} "
                f"AI credit(s) to {teacher.email}"
            ),
            occurred_at=timezone.now(),
        )

        logger.info(
            "Manually granted %d overage block(s) (%d raw credits) to %s under "
            "license %s by %s.",
            blocks,
            raw_credits,
            teacher.id,
            license_sub.id,
            performed_by.id if performed_by else "unknown",
        )

        return bucket

    @staticmethod
    def select_plan(
        license_sub,
        new_plan,
        custom_price_cents=None,
        remove_custom_price=False,
        performed_by=None,
    ):
        license_sub = LicenseSubscription.objects.select_related("plan").get(
            pk=license_sub.pk
        )

        if not license_sub.is_active:
            raise BillingRequestError(
                "Cannot change the plan of an inactive license. Reactivate it first"
            )

        if new_plan.category != PlanCategory.LICENSE:
            raise BillingRequestError(
                f"License subscriptions require a LICENSE plan, not "
                f"{new_plan.category}."
            )

        if not new_plan.is_active:
            raise BillingRequestError("This plan is no longer available for selection.")

        if (
            license_sub.billing_method == LicenseBillingMethod.STRIPE
            and license_sub.stripe_status == StripeSubscriptionStatus.PAST_DUE
        ):
            raise BillingRequestError(
                "This license has a payment issue. Please resolve it (or "
                "convert it to offline billing) before changing plans."
            )

        old_price, new_price, _ = LicenseSubscriptionService._resolve_effective_price(
            license_sub, new_plan, custom_price_cents, remove_custom_price
        )

        updated_license = LicenseSubscriptionService.change_license_plan(
            license_sub,
            new_plan,
            custom_price_cents=custom_price_cents,
            remove_custom_price=remove_custom_price,
            performed_by=performed_by,
        )

        display_name = new_plan.display_name or new_plan.name

        if license_sub.billing_method == LicenseBillingMethod.OFFLINE:
            action = "recorded_offline"
            message = (
                f"License moved to {display_name}. This license is billed "
                f"offline, so no Stripe charge was made. A billing record "
                f"was logged — remember to adjust the school's invoice or "
                f"contract to match the new price separately."
            )

        elif new_price > old_price:
            action = "charged"
            message = (
                f"License upgraded to {display_name}. The school was "
                f"charged the prorated difference immediately."
            )
        elif new_price < old_price:
            action = "changed_deferred_billing"
            message = (
                f"License moved to {display_name}. Teacher allocations were "
                f"updated immediately, but the lower price won't be "
                f"reflected on Stripe's bill until the next invoice — no "
                f"refund is issued for the current cycle."
            )
        else:
            action = "changed_no_billing_impact"
            message = (
                f"License moved to {display_name}. The price is unchanged, "
                f"so no Stripe charge or billing adjustment was needed — "
                f"only the plan and teacher allocations were updated."
            )

        logger.info(
            "License %s plan change resolved to action=%s (%s -> %s, "
            "billing_method=%s, old_price=%s, new_price=%s).",
            license_sub.id,
            action,
            license_sub.plan.name,
            new_plan.name,
            license_sub.billing_method,
            old_price,
            new_price,
        )

        return {"action": action, "message": message, "license": updated_license}
