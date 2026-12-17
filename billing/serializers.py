"The love of God"

import uuid
from typing import Dict, Optional

from django.db import models
from django.db.models import F, Q, Sum
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from AutoGrader.error_messages import describe_user_error
from users.models import CustomUser, UserTypes

from . import acquisition_growth, cancel_charge, feature_adoption, task_timing
from .credit_units import display_credits
from .license_service import LicenseRequestError, LicenseSubscriptionService
from .models import (
    CONVERSION_FACTOR,
    BetaProfile,
    BillingInterval,
    BillingTransaction,
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditUsageLog,
    CreditWallet,
    LicenseBillingMethod,
    LicenseBillingRecord,
    LicenseOverageOfflineRequest,
    LicenseSubscription,
    PendingChangeType,
    PlanCategory,
    SchoolCreditAllocation,
    StripeSubscriptionStatus,
    SubscriptionPlan,
    UserSubscription,
)
from .services import SubscriptionService
from .subscription_resolver import (
    SOURCE_INDIVIDUAL,
    SOURCE_LICENSE_ADMIN,
    SOURCE_LICENSE_TEACHER,
    get_monthly_credit_ceiling_for_user,
    resolve_user_billing_context,
)


class PlanFeatureSerializer(serializers.Serializer):
    """
    Serializes a PlanFeatureInclusion into the shape the frontend expects:
    { key, label, included }
    """

    key = serializers.CharField(source="feature.key")
    label = serializers.CharField(source="feature.label")
    included = serializers.BooleanField()


class SubscriptionPlanSerializer(serializers.ModelSerializer):
    """
    Serializer for the SubscriptionPlan model.
    Includes all fields to provide a comprehensive view of the plan details.
    """

    display_monthly_credits = serializers.ReadOnlyField()
    display_max_bank = serializers.ReadOnlyField()
    display_overage_block_size = serializers.ReadOnlyField()

    price_id = serializers.CharField(source="stripe_price_id", read_only=True)

    class Meta:
        model = SubscriptionPlan
        fields = [
            "id",
            "name",
            "display_name",
            "tagline",
            "category",
            "tier",
            "interval",
            "product_id",
            "price_id",
            "stripe_price_id",
            "stripe_overage_price_id",
            "price_cents",
            "monthly_credits",
            "carry_over_percent",
            "max_bank",
            "carry_over_expiry_months",
            "overage_block_size",
            "overage_block_price",
            "max_overage_blocks",
            "is_active",
            "display_monthly_credits",
            "display_max_bank",
            "display_overage_block_size",
            "features",
        ]

        extra_kwargs = {
            "monthly_credits": {"write_only": True},
            "max_bank": {"write_only": True},
            "overage_block_size": {"write_only": True},
            "stripe_price_id": {"write_only": True},
            "product_id": {"write_only": True},
            "stripe_overage_price_id": {"write_only": True},
            "features": {"read_only": True},
        }

    def get_features(self, obj) -> list:
        # Relies on prefetch_related("feature_inclusions__feature")
        inclusions = obj.feature_inclusions.all()
        return PlanFeatureSerializer(inclusions, many=True).data

    @extend_schema_field(int)
    def get_display_monthly_credits(self, obj) -> int:
        return obj.display_monthly_credits

    def get_display_overage_block_size(
        self, obj
    ) -> int:  # Adjust to str if it's formatted as string
        return obj.display_overage_block_size


class CancellationInfoSerializer(serializers.Serializer):
    """
    Schema-only shape for UserSubscriptionSerializer.get_cancellation()'s
    return value — never instantiated to serialize real data (that dict is
    built by hand in get_cancellation so the three fields can share one
    `_has_pending_cancellation` check). This class exists purely so
    drf-spectacular renders a real nested object in the OpenAPI schema
    instead of a generic, undocumented JSON blob.
    """

    cancelled_at = serializers.DateTimeField(allow_null=True)
    has_pending_cancellation = serializers.BooleanField()
    cancellation_effective_date = serializers.DateTimeField(allow_null=True)
    cancellation_message = serializers.CharField(allow_null=True)


class UserSubscriptionSerializer(serializers.ModelSerializer):
    """
    Serializer for the UserSubscription model.
    """

    plan = SubscriptionPlanSerializer(read_only=True)

    category = serializers.CharField(source="plan.category", read_only=True)
    tier = serializers.CharField(source="plan.tier", read_only=True)
    interval = serializers.CharField(source="plan.interval", read_only=True)
    subscription_type = serializers.SerializerMethodField(read_only=True)
    is_under_license = serializers.SerializerMethodField(read_only=True)

    trial_days_remaining = serializers.SerializerMethodField(read_only=True)
    trial_credits_remaining = serializers.SerializerMethodField(read_only=True)

    pending_plan = SubscriptionPlanSerializer(read_only=True, allow_null=True)
    pending_plan_effective_date = serializers.SerializerMethodField(read_only=True)
    pending_change_type = serializers.ChoiceField(
        choices=PendingChangeType.choices, read_only=True, allow_null=True
    )
    pending_change_message = serializers.CharField(
        source="pending_change_note", read_only=True, allow_null=True
    )
    has_pending_change = serializers.SerializerMethodField(read_only=True)
    recommended_plan = serializers.SerializerMethodField(read_only=True)

    cancellation = serializers.SerializerMethodField(read_only=True)

    def to_internal_value(self, data):
        """
        `plan` is declared read_only above so GET responses can nest the
        full SubscriptionPlanSerializer representation — but that also
        makes DRF drop an incoming "plan" id from validated_data on
        write, which validate() below (and create()) both still expect
        to receive as a resolved SubscriptionPlan instance. Resolve it
        here so both keep working without changing the request payload
        shape (still just {"plan": "<uuid>"}, not "plan_id").
        """
        from .plan_policy import admin_assignable_lookup

        ret = super().to_internal_value(data)
        plan_id = data.get("plan")
        if plan_id is not None:
            try:
                # Never an unfiltered lookup: internal, license and other
                # non-assignable plans must not be resolvable by id.
                ret["plan"] = admin_assignable_lookup().get(pk=plan_id)
            except (SubscriptionPlan.DoesNotExist, ValueError, TypeError) as exc:
                raise serializers.ValidationError({"plan": "Invalid plan id."}) from exc
        return ret

    def validate(self, attrs):
        # create() activates a plan AND grants its full monthly credit
        # bucket with no payment step, so this is an administrative
        # assignment tool only. Ordinary users subscribe through
        # POST /subscription/select-plan (Stripe Checkout); BETA and the
        # TRIAL are granted automatically at signup (users/signals.py).
        # The views restrict create to superadmins too; this check keeps
        # the serializer safe if it is ever wired to another view.
        request = self.context.get("request")
        requester = getattr(request, "user", None)
        is_superadmin = bool(
            requester
            and requester.is_authenticated
            and requester.is_superuser
            and requester.user_type == UserTypes.SUPER_ADMIN
        )
        if not is_superadmin:
            raise serializers.ValidationError(
                "Only a superadmin can activate a subscription directly. "
                "Use the plan selection flow to subscribe."
            )

        plan = attrs.get("plan")
        if plan is None:
            raise serializers.ValidationError({"plan": "This field is required."})

        from .plan_policy import admin_assignment_error

        plan_error = admin_assignment_error(plan)
        if plan_error:
            raise serializers.ValidationError({"plan": plan_error})

        return attrs

    class Meta:
        model = UserSubscription
        fields = [
            "id",
            "user",
            "plan",
            "category",
            "tier",
            "interval",
            "subscription_type",
            "is_under_license",
            "is_active",
            "is_trial",
            "trial_end",
            "trial_days_remaining",
            "trial_credits_remaining",
            "billing_cycle_start",
            "billing_cycle_end",
            "auto_renew",
            "cancellation",
            "pending_plan",
            "pending_plan_effective_date",
            "pending_change_type",
            "pending_change_message",
            "recommended_plan",
            "has_pending_change",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "created_at",
            "updated_at",
            "is_active",
            "is_trial",
            "trial_end",
            "trial_days_remaining",
            "trial_credits_remaining",
            "billing_cycle_start",
            "billing_cycle_end",
            "subscription_type",
            "is_under_license",
            "pending_plan",
            "pending_change_type",
        ]

        extra_kwargs = {
            "is_active": {"required": False},
        }
        # DRF 3.18+ auto-generates validators for UniqueConstraint; the
        # conditional one_active_subscription_per_user is enforced by the
        # view (which deactivates the old row before creating the new one),
        # not the serializer.
        validators = []

    def get_subscription_type(self, obj):
        """Returns 'INDIVIDUAL' for UserSubscription (as opposed to 'LICENSE')."""
        return "INDIVIDUAL"

    def get_is_under_license(self, obj):
        """Returns False for UserSubscription (these are individual subscriptions)."""
        return False

    def get_trial_days_remaining(self, obj) -> int | None:
        """
        How many whole days remain in the trial.
        Returns None for non-trial subscriptions
        REturns 0 if trial has technically ended (shold not occur for active subs,
        but defensive against race conditions).
        """

        if not obj.is_trial or not obj.trial_end:
            return None

        delta = obj.trial_end - timezone.now()

        return max(0, delta.days)

    def get_trial_credits_remaining(self, obj) -> int | None:
        """
        Remaining display credits in the TRIAL bucket.
        Returns None for non-trial subscriptions.
        Queries the wallet — uses select_related on wallet if available.
        """
        if not obj.is_trial:
            return None
        try:
            wallet = obj.user.credit_wallet
        except Exception:
            return 0
        trial_bucket = wallet.buckets.filter(
            bucket_type=CreditBucketType.TRIAL,
        ).first()
        if not trial_bucket:
            return 0
        from .models import CONVERSION_FACTOR

        return trial_bucket.remaining_credits // CONVERSION_FACTOR

    def create(self, validated_data):
        # Delegate all business logic to the Service Layer. The stateful
        # rules (one-time entitlements, live Stripe subscriptions, license
        # track) are enforced there, under a per-user lock.
        from .plan_policy import PlanAssignmentRefused

        try:
            return SubscriptionService.activate_plan_without_payment(
                user=validated_data["user"], plan=validated_data["plan"]
            )
        except PlanAssignmentRefused as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_pending_plan_effective_date(self, obj):
        if not obj.pending_plan_id:
            return None
        return obj.billing_cycle_end

    def _has_pending_cancellation(self, obj) -> bool:
        """
        True when this subscription is scheduled to stop renewing and
        the resume flow would actually succeed right now — i.e. the one
        boolean the frontend needs to decide whether to show a "Resume"
        button.

        Deliberately NOT the same as `not auto_renew`, which the
        frontend must never use for this:

          - Every TRIAL has auto_renew=False from birth (a trial never
            converts to paid without an explicit action). Keying off the
            raw flag would show "your subscription is cancelled" to
            every trial user.
          - Once billing_cycle_end has passed there is nothing left to
            resume; the resume endpoint rejects it and directs the user
            to select-plan instead.

        The conditions below are exactly the ones
        SubscriptionManagementViewSet.resume enforces, so this flag can
        be read as "Resume will work", not merely "renewal is off".
        A scheduled plan change does NOT set this — a downgrade still
        renews, just onto a different plan; use has_pending_change for
        that.

        Not a SerializerMethodField itself (no get_ prefix) — it is only
        ever read through get_cancellation() below, which nests it
        alongside the rest of the cancellation-related fields instead of
        exposing it at the top level.
        """
        return bool(
            obj.is_active
            and not obj.is_trial
            and not obj.auto_renew
            and obj.billing_cycle_end
            and obj.billing_cycle_end > timezone.now()
        )

    def _cancellation_effective_date(self, obj):
        """
        When access actually ends — the end of the period already paid
        for. None unless a cancellation is pending.
        """
        if not self._has_pending_cancellation(obj):
            return None
        return obj.billing_cycle_end

    def _cancellation_message(self, obj):
        """
        Ready-to-display explanation, mirroring `pending_change_message`
        so the frontend renders both banners the same way. None unless a
        cancellation is pending.

        Composed here rather than persisted (which is what the plan-change
        note does) because there is only one kind of cancellation and no
        wording that varies by case — so there is nothing to capture at
        cancel time that could later go stale.

        `cancelled_at` is included when known, but is genuinely optional:
        rows cancelled before that field existed, and any row whose
        auto_renew was set outside the cancel flow, legitimately have
        none. The message degrades to the dateless form rather than
        rendering "You cancelled on None".
        """
        if not self._has_pending_cancellation(obj):
            return None

        ends_on = obj.billing_cycle_end.date().isoformat()

        if obj.cancelled_at:
            return (
                f"You cancelled this subscription on "
                f"{obj.cancelled_at.date().isoformat()}. You keep your "
                f"current plan and credits until {ends_on}, and it won't "
                f"renew after that."
            )
        return (
            f"This subscription is scheduled to end on {ends_on} and "
            f"won't renew. You keep your current plan and credits until "
            f"then."
        )

    @extend_schema_field(CancellationInfoSerializer)
    def get_cancellation(self, obj) -> dict:
        """
        Everything the frontend needs to render cancellation state, in
        one place instead of four top-level fields — `cancelled_at`
        (when the cancel action was taken, if known),
        `has_pending_cancellation` (the one boolean gate for showing a
        "Resume" button — see _has_pending_cancellation's docstring for
        why this is not just `not auto_renew`), `cancellation_effective_
        date` and `cancellation_message` (both null unless a
        cancellation is actually pending).
        """
        return {
            "cancelled_at": obj.cancelled_at,
            "has_pending_cancellation": self._has_pending_cancellation(obj),
            "cancellation_effective_date": self._cancellation_effective_date(obj),
            "cancellation_message": self._cancellation_message(obj),
        }

    def get_has_pending_change(self, obj) -> bool:
        """
        Plain boolean convenience flag — True if ANY plan change is
        currently scheduled (downgrade, deferred upgrade, or lateral
        interval switch), not only a downgrade. Exists so the frontend can
        gate a warning/confirmation dialog with a single boolean check
        instead of null-checking pending_plan first.
        """
        return bool(obj.pending_plan_id)

    @extend_schema_field(SubscriptionPlanSerializer(allow_null=True))
    def get_recommended_plan(self, obj):
        """
        Only populated when a deferred upgrade is pending
        (pending_change_type == UPGRADE_DEFERRED) — the equivalent ANNUAL
        plan at the pending plan's tier, i.e. the alternative that would
        apply immediately instead of waiting for the current annual term
        to end. Re-derived live from the current catalog on every read
        (not persisted as its own field) so it stays accurate even if
        plan availability changes after the change was originally
        scheduled — see file 19's patch notes for why this is safe and
        deliberate rather than an oversight.

        Returns None for every other pending_change_type (a plain
        downgrade or a lateral interval switch has no "annual
        alternative" to recommend — see file 19's reasoning) and when
        nothing is pending at all.
        """
        if obj.pending_change_type != PendingChangeType.UPGRADE_DEFERRED:
            return None
        if not obj.pending_plan_id:
            return None

        recommended = (
            SubscriptionPlan.objects.filter(
                category=PlanCategory.INDIVIDUAL,
                tier=obj.pending_plan.tier,
                interval=BillingInterval.ANNUAL,
                is_active=True,
            )
            .exclude(id=obj.pending_plan_id)
            .first()
        )
        if not recommended:
            return None
        return SubscriptionPlanSerializer(recommended).data


class MySubscriptionSerializer(UserSubscriptionSerializer):
    """
    Extended serializer for the /subscription/me endpoint.
    Adds renewal info, plan display details, and credit wallet summary.
    """

    # /subscription/me's discriminator across all three response shapes.
    # ACTIVE by default; the view passes context={"status": "EXPIRED"} for
    # the caller's most recent lapsed individual subscription.
    status = serializers.SerializerMethodField()

    # Renewal fields (some already in base, we override to ensure they appear)
    next_renewal_date = serializers.SerializerMethodField()
    days_until_renewal = serializers.SerializerMethodField()
    stripe_status = serializers.CharField(read_only=True)  # added from model

    # Plan display details (not in base)
    plan_display_name = serializers.CharField(
        source="plan.display_name", read_only=True
    )
    monthly_credits_display = serializers.SerializerMethodField()

    # Credit wallet summary
    current_balance_display = serializers.SerializerMethodField()
    credit_percentage_remaining = serializers.SerializerMethodField()
    monthly_credit_remaining_display = serializers.SerializerMethodField()

    class Meta(UserSubscriptionSerializer.Meta):
        fields = UserSubscriptionSerializer.Meta.fields + [
            "status",
            "next_renewal_date",
            "days_until_renewal",
            "stripe_status",
            "plan_display_name",
            "monthly_credits_display",
            "current_balance_display",
            "credit_percentage_remaining",
            # "monthly_credit_total_display",
            "monthly_credit_remaining_display",
        ]
        read_only_fields = UserSubscriptionSerializer.Meta.read_only_fields + [
            "status",
            "next_renewal_date",
            "days_until_renewal",
            "stripe_status",
            "plan_display_name",
            "monthly_credits_display",
            "current_balance_display",
            "credit_percentage_remaining",
            # "monthly_credit_total_display",
            "monthly_credit_remaining_display",
        ]

    def get_status(self, obj):
        return self.context.get("status", "ACTIVE")

    def get_next_renewal_date(self, obj):
        # EXPIRED: this cycle already ended and nothing is renewing it —
        # a renewal date would be misleading, not just stale.
        if self.context.get("status") == "EXPIRED":
            return None
        return obj.billing_cycle_end

    def get_days_until_renewal(self, obj):
        # Same guard as get_next_renewal_date: for an EXPIRED sub,
        # billing_cycle_end - now is already negative and "days until
        # renewal" has no meaning, so return None instead of clamping.
        if self.context.get("status") == "EXPIRED":
            return None
        now = timezone.now()
        delta = obj.billing_cycle_end - now
        return max(0, delta.days)

    def get_monthly_credits_display(self, obj):
        return obj.plan.display_monthly_credits

    def get_current_balance_display(self, obj):
        try:
            wallet = obj.user.credit_wallet
            return wallet.display_balance
        except CreditWallet.DoesNotExist:
            return 0

    def get_credit_percentage_remaining(self, obj):
        """
        Percentage of the current month's credit budget remaining.
        (Reuses the logic from CreditWalletSummarySerializer)
        """
        try:
            wallet = obj.user.credit_wallet
            now = timezone.now()
            monthly_bucket = wallet.buckets.filter(
                bucket_type=CreditBucketType.MONTHLY,
                expires_at__gt=now,
            ).first()
            if not monthly_bucket:
                return 0.0
            total = obj.plan.monthly_credits or 1
            remaining = monthly_bucket.remaining_credits
            percentage = (remaining / total) * 100
            return round(min(percentage, 100.0), 2)
        except (CreditWallet.DoesNotExist, AttributeError):
            return 0.0

    def get_monthly_credit_remaining_display(self, obj):
        try:
            wallet = obj.user.credit_wallet
            now = timezone.now()
            monthly_bucket = wallet.buckets.filter(
                bucket_type=CreditBucketType.MONTHLY,
                expires_at__gt=now,
            ).first()
            if not monthly_bucket:
                return 0
            return monthly_bucket.remaining_credits // CONVERSION_FACTOR
        except CreditWallet.DoesNotExist:
            return 0


class MyLicenseTeacherSubscriptionSerializer(serializers.Serializer):
    """
    Response shape for /subscription/me when the caller is a teacher
    actively enrolled under a school LICENSE. Distinct from
    MySubscriptionSerializer because a license teacher's entitlement is
    split across two rows — SchoolCreditAllocation (their own grant/
    refresh cycle) and the shared LicenseSubscription (plan/contract/
    billing, which they don't manage) — rather than one UserSubscription
    row. Instantiate with a SchoolCreditAllocation instance.
    """

    subscription_source = serializers.CharField(default="LICENSE_TEACHER")
    # ACTIVE by default; the view passes context={"status": "EXPIRED"}
    # when instantiated with the teacher's most recent allocation that
    # is no longer truly active (either the allocation itself was
    # deactivated, or it's still flagged active but its parent license
    # lapsed — see is_license_active below, which reports the real
    # state either way) — same pattern as MySubscriptionSerializer.status.
    status = serializers.SerializerMethodField()

    # License-level (shared, read-only — the teacher does not manage this)
    license_id = serializers.UUIDField(source="license_subscription.id")
    school_name = serializers.CharField(source="license_subscription.school.name")
    plan = SubscriptionPlanSerializer(source="license_subscription.plan")
    plan_display_name = serializers.SerializerMethodField()
    is_license_active = serializers.BooleanField(
        source="license_subscription.is_active"
    )
    license_billing_cycle_start = serializers.DateTimeField(
        source="license_subscription.billing_cycle_start"
    )
    license_billing_cycle_end = serializers.DateTimeField(
        source="license_subscription.billing_cycle_end"
    )
    license_auto_renew = serializers.BooleanField(
        source="license_subscription.auto_renew"
    )
    license_stripe_status = serializers.CharField(
        source="license_subscription.stripe_status", allow_null=True
    )
    admin_email = serializers.EmailField(source="license_subscription.admin_user.email")
    admin_name = serializers.SerializerMethodField()

    # Allocation-level — the teacher's OWN grant/refresh cycle
    monthly_allocation = serializers.IntegerField()
    display_monthly_allocation = serializers.IntegerField()
    next_credit_grant_at = serializers.DateTimeField(allow_null=True)
    days_until_next_credit_grant = serializers.SerializerMethodField()

    # Wallet — fully personal, never shared with other teachers
    wallet_summary = serializers.SerializerMethodField()

    def get_status(self, obj) -> str:
        return self.context.get("status", "ACTIVE")

    def get_plan_display_name(self, obj) -> str:
        plan = obj.license_subscription.plan
        return plan.display_name or plan.name

    def get_admin_name(self, obj) -> str:
        return obj.license_subscription.admin_user.get_full_name()

    def get_days_until_next_credit_grant(self, obj) -> int | None:
        # EXPIRED: a stale next_credit_grant_at is no longer coming —
        # same "don't clamp a negative delta to a misleading 0" guard
        # as the other renewal-derived fields.
        if not obj.next_credit_grant_at or self.context.get("status") == "EXPIRED":
            return None
        delta = obj.next_credit_grant_at - timezone.now()
        return max(0, delta.days)

    def get_wallet_summary(self, obj) -> dict | None:
        try:
            wallet = obj.user.credit_wallet
        except CreditWallet.DoesNotExist:
            return None
        return CreditWalletSummarySerializer(wallet).data


class MyLicenseAdminSubscriptionSerializer(serializers.Serializer):
    """
    Response shape for /subscription/me when the caller is the admin_user
    of an active LICENSE subscription. Instantiate with the
    LicenseSubscription instance; pass context={"admin_user": user,
    "managed_license_count": N}.
    """

    subscription_source = serializers.CharField(default="LICENSE_ADMIN")
    # ACTIVE by default; the view passes context={"status": "EXPIRED"}
    # when instantiated with the admin's most recent INACTIVE
    # LicenseSubscription instead — same pattern as
    # MySubscriptionSerializer.status.
    status = serializers.SerializerMethodField()

    license_id = serializers.UUIDField(source="id")
    school_name = serializers.CharField(source="school.name")
    plan = SubscriptionPlanSerializer()
    plan_display_name = serializers.SerializerMethodField()
    is_active = serializers.BooleanField()
    billing_method = serializers.CharField()
    billing_cycle_start = serializers.DateTimeField()
    billing_cycle_end = serializers.DateTimeField()
    days_until_renewal = serializers.SerializerMethodField()
    auto_renew = serializers.BooleanField()
    stripe_status = serializers.CharField(allow_null=True)
    has_pending_billing_issue = serializers.SerializerMethodField()

    teacher_count = serializers.IntegerField()
    max_seats = serializers.IntegerField()
    seats_remaining = serializers.SerializerMethodField()

    managed_license_count = serializers.SerializerMethodField()
    has_other_managed_licenses = serializers.SerializerMethodField()

    wallet_summary = serializers.SerializerMethodField()

    def get_status(self, obj) -> str:
        return self.context.get("status", "ACTIVE")

    def get_plan_display_name(self, obj) -> str:
        return obj.plan.display_name or obj.plan.name

    def get_days_until_renewal(self, obj) -> int | None:
        # EXPIRED: same guard as MySubscriptionSerializer — a lapsed
        # license's billing_cycle_end - now is negative, and clamping to
        # 0 would misleadingly read as "renews today".
        if self.context.get("status") == "EXPIRED":
            return None
        delta = obj.billing_cycle_end - timezone.now()
        return max(0, delta.days)

    def get_has_pending_billing_issue(self, obj) -> bool:
        return obj.stripe_status == StripeSubscriptionStatus.PAST_DUE

    def get_seats_remaining(self, obj) -> int | None:
        return obj.seats_remaining

    def get_managed_license_count(self, obj) -> int:
        return self.context.get("managed_license_count", 1)

    def get_has_other_managed_licenses(self, obj) -> bool:
        return self.context.get("managed_license_count", 1) > 1

    def get_wallet_summary(self, obj) -> dict | None:
        admin_user = self.context.get("admin_user")
        if not admin_user:
            return None
        has_admin_allocation = SchoolCreditAllocation.objects.filter(
            license_subscription=obj,
            user=admin_user,
            is_admin_allocation=True,
        ).exists()
        if not has_admin_allocation:
            # Pre-existing license created before the admin-analytics-
            # allocation feature shipped, never backfilled. Degrade
            # gracefully rather than erroring.
            return None
        try:
            wallet = admin_user.credit_wallet
        except CreditWallet.DoesNotExist:
            return None
        return CreditWalletSummarySerializer(wallet).data


class FreeTrialStatusSerializer(serializers.Serializer):
    """
    Read-only serializer returned by the start_trial and convert_trial endpoints.

    Gives the frontend everything it needs to render:
    - The Trial countdown widget
    - The Credit progress bar
    - The "Upgrade now" CTA with correct plan context
    """

    subscription_id = serializers.UUIDField(source="id")
    plan_id = serializers.UUIDField(source="plan.id")
    plan_name = serializers.CharField(source="plan.display_name")
    plan_tier = serializers.CharField(source="plan.tier")

    is_trial = serializers.BooleanField()
    trial_end = serializers.DateTimeField()
    trial_days_remaining = serializers.SerializerMethodField()

    # Credit state
    trial_credits_total = serializers.SerializerMethodField()
    trial_credits_used = serializers.SerializerMethodField()
    trial_credits_remaining = serializers.SerializerMethodField()

    # Subscription billing markers (trial's billing_cycle mirrors trial window)
    billing_cycle_start = serializers.DateTimeField()
    billing_cycle_end = serializers.DateTimeField()

    is_active = serializers.BooleanField()

    def get_trial_days_remaining(self, obj) -> int:
        if not obj.trial_end:
            return 0
        delta = obj.trial_end - timezone.now()
        return max(0, delta.days)

    def _get_trial_bucket(self, obj):
        """Helper: fetch the TRIAL bucket for this subscription (cached on obj)."""
        if not hasattr(obj, "_trial_bucket_cache"):
            try:
                wallet = obj.user.credit_wallet
                obj._trial_bucket_cache = wallet.buckets.filter(
                    bucket_type=CreditBucketType.TRIAL,
                ).first()
            except Exception:
                obj._trial_bucket_cache = None
        return obj._trial_bucket_cache

    def get_trial_credits_total(self, obj) -> int:
        from .models import CONVERSION_FACTOR

        bucket = self._get_trial_bucket(obj)
        if not bucket:
            return 0
        return bucket.total_credits // CONVERSION_FACTOR

    def get_trial_credits_used(self, obj) -> int:
        from .models import CONVERSION_FACTOR

        bucket = self._get_trial_bucket(obj)
        if not bucket:
            return 0
        return bucket.used_credits // CONVERSION_FACTOR

    def get_trial_credits_remaining(self, obj) -> int:
        from .models import CONVERSION_FACTOR

        bucket = self._get_trial_bucket(obj)
        if not bucket:
            return 0
        return bucket.remaining_credits // CONVERSION_FACTOR


# D1 label (owner 2026-11-30, option A): a removed teacher's overage held for
# the school is "held", not "expired". It comes back when they rejoin.
BUCKET_STATUSES = ("active", "exhausted", "expired", "held")
_BUCKET_STATUS_FIELD = serializers.ChoiceField(choices=BUCKET_STATUSES)


def bucket_is_held(bucket) -> bool:
    return bucket.held_for_school_id is not None


def bucket_is_expired(bucket) -> bool:
    """Expired, but never a held bucket (its expires_at = now only keeps it
    unspendable while held)."""
    return not bucket_is_held(bucket) and bucket.is_expired()


def bucket_status(bucket) -> str:
    if bucket_is_held(bucket):
        return "held"
    if bucket.is_expired():
        return "expired"
    if bucket.remaining_credits == 0:
        return "exhausted"
    return "active"


class CreditBucketSerializer(serializers.ModelSerializer):
    """
    Serializer for the CreditBucket model.
    """

    remaining_credits = serializers.IntegerField(read_only=True)
    is_expired = serializers.SerializerMethodField()
    is_held = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()

    class Meta:
        model = CreditBucket
        fields = [
            "id",
            "wallet",
            "bucket_type",
            "total_credits",
            "used_credits",
            "remaining_credits",
            "expires_at",
            "is_expired",
            "is_held",
            "status",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def get_is_expired(self, obj) -> bool:
        return bucket_is_expired(obj)

    def get_is_held(self, obj) -> bool:
        return bucket_is_held(obj)

    @extend_schema_field(_BUCKET_STATUS_FIELD)
    def get_status(self, obj) -> str:
        return bucket_status(obj)


class CreditWalletSerializer(serializers.ModelSerializer):
    """
    Serializer for the CreditWallet model.
    """

    total_remaining_credits = serializers.SerializerMethodField(read_only=True)

    active_buckets_count = serializers.SerializerMethodField(read_only=True)
    display_total_remaining_credits = serializers.IntegerField(source="display_balance")

    # --- Progress Bar Fields ---
    # The plan's monthly allocation — the "100%" baseline for the progress bar
    monthly_credit_total = serializers.SerializerMethodField(read_only=True)
    # Only the current MONTHLY bucket remaining — excludes carry-over to keep math clean
    monthly_credit_remaining = serializers.SerializerMethodField(read_only=True)
    # Pre-calculated percentage (0–100) so the frontend doesn't need to do math
    credit_percentage_remaining = serializers.SerializerMethodField(read_only=True)
    bucket_breakdown = serializers.SerializerMethodField(read_only=True)
    feature_usage_breakdown = serializers.SerializerMethodField(read_only=True)
    # B1b-7 (contract §7.10): codes and numbers only; the app shows the texts.
    balance_status = serializers.SerializerMethodField(read_only=True)
    reserved_credits = serializers.IntegerField(read_only=True)
    spendable = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CreditWallet
        fields = [
            "id",
            "user",
            "overage_blocks_used",
            "total_remaining_credits",
            "display_total_remaining_credits",
            "active_buckets_count",
            "monthly_credit_total",
            "monthly_credit_remaining",
            "credit_percentage_remaining",
            "bucket_breakdown",
            "feature_usage_breakdown",
            "balance_status",
            "reserved_credits",
            "spendable",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def get_balance_status(self, obj) -> str | None:
        from .low_balance import balance_status

        return balance_status(obj)

    def get_spendable(self, obj) -> int:
        from .holds import spendable_credits

        return spendable_credits(obj)

    def get_total_remaining_credits(self, obj) -> int:
        return obj.total_remaining_credits()

    def get_active_buckets_count(self, obj) -> int:
        return obj.buckets.filter(expires_at__gt=timezone.now()).count()

    def get_monthly_credit_total(self, obj) -> int:
        """
        Returns the teacher's plan monthly credit allowance as a display value.
        This is the '100%' ceiling for the progress bar.
        """
        return get_monthly_credit_ceiling_for_user(obj.user) // CONVERSION_FACTOR

    def get_monthly_credit_remaining(self, obj) -> int:
        """
        Returns only the remaining credits in the active MONTHLY bucket as a display value.
        Intentionally excludes CARRY_OVER so the bar always reflects the current month's budget.
        A value above 100% is impossible — carry-over is shown separately.
        """
        now = timezone.now()
        monthly_bucket = obj.buckets.filter(
            bucket_type=CreditBucketType.MONTHLY,
            expires_at__gt=now,
        ).first()
        if not monthly_bucket:
            return 0
        from .models import CONVERSION_FACTOR

        return monthly_bucket.remaining_credits // CONVERSION_FACTOR

    def get_credit_percentage_remaining(self, obj) -> float:
        """
        Returns the percentage of the monthly credit budget that remains (0.0 – 100.0).
        Color thresholds for the frontend progress bar:
          - >= 50%  → Green  (healthy)
          - >= 20%  → Amber  (warning)
          -  < 20%  → Red    (critical)
        """
        now = timezone.now()

        active_buckets_query = obj.buckets.filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now)
        )

        aggregate_result = active_buckets_query.aggregate(
            total_initial=models.Sum("total_credits")
        )
        total_allocated = aggregate_result["total_initial"] or 0

        # 2. Prevent Division by Zero (if they have absolutely no active buckets)
        if not total_allocated:
            return 0.0

        # 3. Calculate Global Percentage using the raw remaining value
        # (It's mathematically safer to stick to raw DB units here rather than display units)
        remaining = obj.total_remaining_credits()
        percentage = (remaining / total_allocated) * 100

        return round(percentage, 2)

    def get_bucket_breakdown(self, obj):
        """
        Returns a breakdown of remaining credits per bucket type (display units).
        Only active, non-expired buckets are considered. MANUAL_GRANT has no
        key of its own — its remaining credits are folded into OVERAGE, since
        from the user's perspective a manual top-up reads the same as bonus
        overage capacity.
        The sum of all values equals the raw total (display_total_remaining_credits)
        but may differ by a few units due to individual flooring per type.
        """

        now = timezone.now()

        # Keys present in the output dict
        included_types = [
            CreditBucketType.MONTHLY,
            CreditBucketType.CARRY_OVER,
            CreditBucketType.OVERAGE,
            CreditBucketType.TRIAL,
        ]

        # Bucket types queried — MANUAL_GRANT is included here but merged into
        # OVERAGE below rather than appearing as its own key.
        queried_types = included_types + [CreditBucketType.MANUAL_GRANT]

        # Filter active buckets (no expiry or expiry in the future) and queried types
        active_buckets = obj.buckets.filter(
            (Q(expires_at__isnull=True) | Q(expires_at__gt=now)),
            bucket_type__in=queried_types,
        )

        # Aggregate remaining credits per bucket_type
        breakdown_raw = active_buckets.values("bucket_type").annotate(
            total_remaining=Sum(F("total_credits") - F("used_credits"))
        )

        # Initialise all included types with 0 (display units)
        breakdown = {bt: 0 for bt in included_types}

        # Fill in the values, converting raw to display units (floor division).
        # MANUAL_GRANT is folded into OVERAGE instead of getting its own key.
        for item in breakdown_raw:
            bucket_type = item["bucket_type"]
            raw_remaining = item["total_remaining"] or 0
            display_remaining = raw_remaining // CONVERSION_FACTOR

            target_key = (
                CreditBucketType.OVERAGE
                if bucket_type == CreditBucketType.MANUAL_GRANT
                else bucket_type
            )
            breakdown[target_key] += display_remaining

        return breakdown

    def get_feature_usage_breakdown(self, obj) -> Optional[Dict[str, int]]:
        subscription = obj.active_subscription

        if not subscription:
            return None

        core_features = {
            "Assignment Extraction": 0,
            "Answer Extraction": 0,
            "Grading Assignment": 0,
            "Assignment Generation": 0,
            "Lesson Generation": 0,
        }

        start = subscription.billing_cycle_start
        end = subscription.billing_cycle_end

        # Refunded charges are credits given back, not used (owner 2026-12-02).
        logs = CreditUsageLog.objects.filter(
            wallet=obj,
            created_at__range=[start, end],
            feature__in=core_features.keys(),
            is_refunded=False,
        )

        by_feature = logs.values("feature").annotate(total=Sum("amount"))

        for item in by_feature:
            core_features[item["feature"]] = item["total"]

        return core_features

    def create(self, validated_data):
        request = self.context.get("request")

        if request and request.user:
            validated_data["user"] = request.user

        validated_data["overage_blocks_used"] = 0

        return super().create(validated_data)


class CreditLedgerSerializer(serializers.ModelSerializer):
    """
    Serializer for the CreditLedger model.
    """

    class Meta:
        model = CreditLedger
        fields = [
            "id",
            "user_id",
            "user_email",
            "bucket",
            "ledger_type",
            "amount",
            "reference",
            "metadata",
            "created_at",
        ]
        read_only_fields = ["created_at"]


class CreditUsageLogSerializer(serializers.ModelSerializer):
    """
    Serializer for the CreditUsageLog model.
    """

    bucket_type = serializers.CharField(source="bucket.bucket_type", read_only=True)
    note = serializers.SerializerMethodField(
        help_text="Why a cancelled task was charged; null for any other charge."
    )

    class Meta:
        model = CreditUsageLog
        fields = [
            "id",
            "wallet",
            "bucket_type",
            "amount",
            "feature",
            "task_type",
            "task_id",
            "note",
            "created_at",
        ]
        read_only_fields = ["created_at"]

    def get_note(self, obj) -> str | None:
        # Read with the row (cancel_charge.with_usage_note): no query here.
        cancelled = getattr(obj, "for_cancelled_task", False)
        return cancel_charge.USAGE_NOTE if cancelled else None


class CreditWalletSummarySerializer(serializers.ModelSerializer):
    """
    Serializer for the CreditWallet model.
    """

    active_buckets_count = serializers.SerializerMethodField(read_only=True)
    display_total_remaining_credits = serializers.IntegerField(source="display_balance")
    total_remaining_credits = serializers.SerializerMethodField(read_only=True)

    # --- Progress Bar Fields ---
    # The plan's monthly allocation — the "100%" baseline for the progress bar
    monthly_credit_total = serializers.SerializerMethodField(read_only=True)
    # Only the current MONTHLY bucket remaining — excludes carry-over to keep math clean
    monthly_credit_remaining = serializers.SerializerMethodField(read_only=True)
    # Pre-calculated percentage (0–100) so the frontend doesn't need to do math
    credit_percentage_remaining = serializers.SerializerMethodField(read_only=True)
    bucket_breakdown = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CreditWallet
        fields = [
            "id",
            "user",
            "overage_blocks_used",
            "active_buckets_count",
            "total_remaining_credits",
            "display_total_remaining_credits",
            "monthly_credit_total",
            "monthly_credit_remaining",
            "credit_percentage_remaining",
            "bucket_breakdown",
        ]
        read_only_fields = [
            "id",
            "user",
            "overage_blocks_used",
            "active_buckets_count",
            "total_credits",
        ]

    def get_total_remaining_credits(self, obj) -> int:
        return obj.total_remaining_credits()

    def get_active_buckets_count(self, obj) -> int:
        return obj.buckets.filter(expires_at__gt=timezone.now()).count()

    def get_monthly_credit_total(self, obj) -> int:
        """
        Returns the teacher's plan monthly credit allowance as a display value.
        This is the '100%' ceiling for the progress bar.
        """
        return get_monthly_credit_ceiling_for_user(obj.user) // CONVERSION_FACTOR

    def get_monthly_credit_remaining(self, obj) -> int:
        """
        Returns only the remaining credits in the active MONTHLY bucket as a display value.
        Intentionally excludes CARRY_OVER so the bar always reflects the current month's budget.
        A value above 100% is impossible — carry-over is shown separately.
        """
        now = timezone.now()
        monthly_bucket = obj.buckets.filter(
            bucket_type=CreditBucketType.MONTHLY,
            expires_at__gt=now,
        ).first()
        if not monthly_bucket:
            return 0
        from .models import CONVERSION_FACTOR

        return monthly_bucket.remaining_credits // CONVERSION_FACTOR

    def get_credit_percentage_remaining(self, obj) -> float:
        """
        Returns the percentage of the monthly credit budget that remains (0.0 – 100.0).
        Color thresholds for the frontend progress bar:
          - >= 50%  → Green  (healthy)
          - >= 20%  → Amber  (warning)
          -  < 20%  → Red    (critical)
        """
        now = timezone.now()

        active_buckets_query = obj.buckets.filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now)
        )

        aggregate_result = active_buckets_query.aggregate(
            total_initial=models.Sum("total_credits")
        )
        total_allocated = aggregate_result["total_initial"] or 0

        # 2. Prevent Division by Zero (if they have absolutely no active buckets)
        if not total_allocated:
            return 0.0

        # 3. Calculate Global Percentage using the raw remaining value
        # (It's mathematically safer to stick to raw DB units here rather than display units)
        remaining = obj.total_remaining_credits()
        percentage = (remaining / total_allocated) * 100

        return round(percentage, 2)

    def get_bucket_breakdown(self, obj):
        """
        Returns a breakdown of remaining credits per bucket type (display units).
        Only active, non-expired buckets are considered. MANUAL_GRANT has no
        key of its own — its remaining credits are folded into OVERAGE, since
        from the user's perspective a manual top-up reads the same as bonus
        overage capacity.
        The sum of all values equals the raw total (display_total_remaining_credits)
        but may differ by a few units due to individual flooring per type.
        """

        now = timezone.now()

        # Keys present in the output dict
        included_types = [
            CreditBucketType.MONTHLY,
            CreditBucketType.CARRY_OVER,
            CreditBucketType.OVERAGE,
            CreditBucketType.TRIAL,
        ]

        # Bucket types queried — MANUAL_GRANT is included here but merged into
        # OVERAGE below rather than appearing as its own key.
        queried_types = included_types + [CreditBucketType.MANUAL_GRANT]

        # Filter active buckets (no expiry or expiry in the future) and queried types
        active_buckets = obj.buckets.filter(
            (Q(expires_at__isnull=True) | Q(expires_at__gt=now)),
            bucket_type__in=queried_types,
        )

        # Aggregate remaining credits per bucket_type
        breakdown_raw = active_buckets.values("bucket_type").annotate(
            total_remaining=Sum(F("total_credits") - F("used_credits"))
        )

        # Initialise all included types with 0 (display units)
        breakdown = {bt: 0 for bt in included_types}

        # Fill in the values, converting raw to display units (floor division).
        # MANUAL_GRANT is folded into OVERAGE instead of getting its own key.
        for item in breakdown_raw:
            bucket_type = item["bucket_type"]
            raw_remaining = item["total_remaining"] or 0
            display_remaining = raw_remaining // CONVERSION_FACTOR

            target_key = (
                CreditBucketType.OVERAGE
                if bucket_type == CreditBucketType.MANUAL_GRANT
                else bucket_type
            )
            breakdown[target_key] += display_remaining

        return breakdown


class UsageSummarySerializer(serializers.Serializer):
    billing_cycle_start = serializers.DateTimeField()
    billing_cycle_end = serializers.DateTimeField()
    total_consumed = serializers.IntegerField()
    consumed_by_feature = serializers.DictField()
    consumed_by_bucket_type = serializers.DictField()


class OverageCheckoutSessionSerializer(serializers.Serializer):
    """
    Response shape for the overage-purchase endpoint, once it's switched
    over to StripeOverageService.create_overage_checkout_session (see file
    22's migration note — the actual view isn't in this codebase snapshot,
    so this defines the contract for whoever updates it).

    Mirrors the "checkout" action shape used elsewhere in this feature set
    (individual plan selection, upgrade checkout) for consistency: the
    frontend always redirects to checkout_url, and the credit block is
    granted only once payment is confirmed via webhook — never in the
    response to this call.
    """

    checkout_url = serializers.URLField(
        help_text="Redirect the browser here to complete the overage purchase."
    )
    checkout_session_id = serializers.CharField()
    message = serializers.CharField(
        default="Taking you to secure checkout to buy your extra credits."
    )


class OverageCheckoutRequestSerializer(serializers.Serializer):
    """
    Request payload for initiating an overage credit purchase.

    The frontend supplies the URLs Stripe should redirect the customer to
    after Checkout completes or is cancelled, along with the number of
    overage credit blocks to purchase. The authenticated user is inferred
    from the request.
    """

    success_url = serializers.URLField(
        help_text="Frontend URL Stripe redirects to after a successful payment."
    )

    cancel_url = serializers.URLField(
        help_text="Frontend URL Stripe redirects to if the customer cancels Checkout."
    )

    quantity = serializers.IntegerField(
        min_value=1,
        default=1,
        required=False,
        help_text="Number of overage credit blocks to purchase.",
    )


class OverageStatusSerializer(serializers.ModelSerializer):
    block_size = serializers.SerializerMethodField()
    block_remaining = serializers.SerializerMethodField()
    current_overage_balance = serializers.SerializerMethodField()

    class Meta:
        model = CreditWallet
        fields = [
            "overage_blocks_used",
            # "max_blocks",
            "block_size",
            "block_remaining",
            "current_overage_balance",
        ]

    def _get_active_plan(self, obj):
        """
        Resolves the SubscriptionPlan governing overage terms for this
        wallet's user, regardless of track:
          - INDIVIDUAL subscriber -> their UserSubscription.plan
          - LICENSE teacher       -> their license's LicenseSubscription.plan
          - LICENSE admin         -> their license's LicenseSubscription.plan
          - none of the above     -> None (matches prior "no plan" behavior)

        Cached on the instance per-request, same pattern as before, so
        repeated field access within one serialization doesn't re-run the
        resolver's queries.
        """
        if not hasattr(obj, "_active_plan_cache"):
            context = resolve_user_billing_context(obj.user)
            if context.source == SOURCE_INDIVIDUAL:
                if context.user_subscription is None:
                    raise ValueError(
                        "UserBillingContext with source=SOURCE_INDIVIDUAL "
                        "must have user_subscription set."
                    )
                obj._active_plan_cache = context.user_subscription.plan
            elif context.source in (SOURCE_LICENSE_TEACHER, SOURCE_LICENSE_ADMIN):
                if context.license_subscription is None:
                    raise ValueError(
                        "UserBillingContext with source=SOURCE_LICENSE_TEACHER/"
                        "SOURCE_LICENSE_ADMIN must have license_subscription set."
                    )
                obj._active_plan_cache = context.license_subscription.plan
            else:
                obj._active_plan_cache = None
        return obj._active_plan_cache

    def get_block_size(self, obj) -> int:
        plan = self._get_active_plan(obj)
        return plan.overage_block_size if plan else 0

    def get_block_remaining(self, obj) -> int:
        """
        NOTE: plan.max_overage_blocks vs. overage_blocks_used is the
        existing individual-subscription overage cap model. For LICENSE
        users this cap is presently unenforced at purchase time (see the
        earlier overage-implementation review — flagged as a known gap
        in purchase_teacher_overage/initiate_overage_purchase, not
        something introduced or fixed here). This field will therefore
        report a "remaining" figure for license users that isn't
        currently backed by an enforced ceiling — informational only
        until that enforcement gap is closed.
        """
        plan = self._get_active_plan(obj)
        if not plan:
            return 0
        return max(0, plan.max_overage_blocks - obj.overage_blocks_used)

    def get_current_overage_balance(self, obj) -> int:
        return (
            obj.buckets.filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
                bucket_type=CreditBucketType.OVERAGE,
            ).aggregate(total=Sum(F("total_credits") - F("used_credits")))["total"]
            or 0
        )


class CarryOverHistorySerializer(serializers.ModelSerializer):
    days_until_expiry = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()
    is_held = serializers.SerializerMethodField()
    remaining_credits = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CreditBucket
        fields = [
            "id",
            "total_credits",
            "used_credits",
            "remaining_credits",
            "created_at",
            "expires_at",
            "days_until_expiry",
            "is_expired",
            "is_held",
            "status",
        ]

    def get_remaining_credits(self, obj) -> int:
        return obj.remaining_credits

    def get_is_expired(self, obj) -> bool:
        return bucket_is_expired(obj)

    def get_is_held(self, obj) -> bool:
        return bucket_is_held(obj)

    def get_days_until_expiry(self, obj) -> int | None:
        if not obj.expires_at:
            return None
        delta = obj.expires_at - timezone.now()
        return max(0, delta.days)

    @extend_schema_field(_BUCKET_STATUS_FIELD)
    def get_status(self, obj) -> str:
        return bucket_status(obj)


class ManualCreditTopUpSerializer(serializers.Serializer):
    """
    Input serializer for a superadmin manual credit grant.

    `blocks` is priced using the target user's own resolved plan
    (plan.overage_block_size), the same block size used for paid overage
    purchases, so a block means the same thing here as everywhere else.
    """

    user_id = serializers.UUIDField(
        help_text="UUID of the user who will receive the credits."
    )
    blocks = serializers.IntegerField(
        min_value=1,
        max_value=1000,
        help_text=(
            "Number of credit blocks to grant. Raw credits = blocks × the "
            "target user's plan overage_block_size."
        ),
    )
    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Optional human-readable explanation for the grant. This is written "
            "verbatim into the immutable audit ledger."
        ),
    )
    expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Optional expiry datetime (ISO 8601). If omitted or null, "
            "the granted credits never expire."
        ),
    )

    def validate_user_id(self, value):
        try:
            user = CustomUser.objects.get(id=value)
        except CustomUser.DoesNotExist as e:
            raise serializers.ValidationError(
                f"No user found with id {value!r}."
            ) from e
        return user  # Return the resolved instance for convenience in the view

    def validate_expires_at(self, value):
        if value and value <= timezone.now():
            raise serializers.ValidationError("expires_at must be a future datetime.")
        return value

    def validate(self, data):
        # Replace user_id with the resolved user object (set by validate_user_id)
        # so the view can pass it directly to ManualCreditService.
        return data


class ManualGrantBucketSerializer(serializers.ModelSerializer):
    """
    Read serializer for a MANUAL_GRANT CreditBucket.
    Exposes display-unit amounts and a computed status for the frontend.
    """

    display_total = serializers.SerializerMethodField(
        help_text="Total AI credits granted"
    )
    display_remaining = serializers.SerializerMethodField(help_text="AI credits left")
    display_used = serializers.SerializerMethodField(help_text="AI credits used")
    status = serializers.SerializerMethodField()
    days_until_expiry = serializers.SerializerMethodField()
    granted_by_email = serializers.SerializerMethodField(
        help_text="Email of the admin who created this grant (from the ledger metadata)."
    )
    ledger_reason = serializers.SerializerMethodField(
        help_text="The reason string recorded in the audit ledger."
    )
    is_expired = serializers.SerializerMethodField()
    is_held = serializers.SerializerMethodField()
    blocks_granted = serializers.SerializerMethodField(
        help_text="Number of credit blocks granted (from the ledger metadata)."
    )
    block_size = serializers.SerializerMethodField(
        help_text="AI credits per block at the time of the grant (from the ledger metadata)."
    )
    recipient_name = serializers.SerializerMethodField(
        help_text="Full name of the user who received this grant."
    )
    recipient_email = serializers.SerializerMethodField(
        help_text="Email of the user who received this grant."
    )

    class Meta:
        model = CreditBucket
        fields = [
            "id",
            "wallet",
            "recipient_name",
            "recipient_email",
            "bucket_type",
            "display_total",
            "display_remaining",
            "display_used",
            "expires_at",
            "days_until_expiry",
            "is_expired",
            "is_held",
            "status",
            "granted_by_email",
            "ledger_reason",
            "blocks_granted",
            "block_size",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_display_total(self, obj) -> int:
        return obj.total_credits // CONVERSION_FACTOR

    def get_display_remaining(self, obj) -> int:
        return obj.remaining_credits // CONVERSION_FACTOR

    def get_display_used(self, obj) -> int:
        return obj.used_credits // CONVERSION_FACTOR

    def get_is_expired(self, obj) -> bool:
        return bucket_is_expired(obj)

    def get_is_held(self, obj) -> bool:
        return bucket_is_held(obj)

    @extend_schema_field(_BUCKET_STATUS_FIELD)
    def get_status(self, obj) -> str:
        return bucket_status(obj)

    def get_days_until_expiry(self, obj) -> int | None:
        if not obj.expires_at:
            return None
        delta = obj.expires_at - timezone.now()
        return max(0, delta.days)

    def _get_ledger_entry(self, obj):
        """Helper: fetch the GRANT ledger entry for this bucket (cached on instance)."""
        if not hasattr(obj, "_grant_ledger"):
            obj._grant_ledger = obj.credit_ledgers.filter(ledger_type="GRANT").first()
        return obj._grant_ledger

    def get_granted_by_email(self, obj) -> str | None:
        ledger = self._get_ledger_entry(obj)
        if ledger and ledger.metadata:
            return ledger.metadata.get("granted_by_email")
        return None

    def get_ledger_reason(self, obj) -> str | None:
        ledger = self._get_ledger_entry(obj)
        return ledger.reference if ledger else None

    def get_blocks_granted(self, obj) -> int | None:
        ledger = self._get_ledger_entry(obj)
        if ledger and ledger.metadata:
            return ledger.metadata.get("blocks")
        return None

    def get_block_size(self, obj) -> int | None:
        # The ledger keeps raw units; the reply sends AI credits (owner,
        # 2026-11-27, Grant Credits Step 6).
        ledger = self._get_ledger_entry(obj)
        if ledger and ledger.metadata and ledger.metadata.get("block_size") is not None:
            return display_credits(ledger.metadata["block_size"])
        return None

    def get_recipient_name(self, obj) -> str | None:
        user = obj.wallet.user
        return user.get_full_name() or None

    def get_recipient_email(self, obj) -> str | None:
        return obj.wallet.user.email


class AdminGrantByAdminSerializer(serializers.Serializer):
    """Per-admin breakdown row for AdminGrantSummarySerializer.grants_by_admin."""

    granted_by_email = serializers.CharField(
        allow_null=True, help_text="Email of the granting admin, or null if unrecorded."
    )
    grants_count = serializers.IntegerField()
    total_blocks = serializers.IntegerField()
    total_credits_display = serializers.IntegerField()


class AdminGrantSummarySerializer(serializers.Serializer):
    """
    Aggregate summary of all manual grants — used on the superadmin dashboard.
    """

    total_grants = serializers.IntegerField()
    total_blocks_granted = serializers.IntegerField(
        help_text="Sum of blocks across all grants."
    )
    total_credits_granted_display = serializers.IntegerField(
        help_text="Sum of all granted credits in display units."
    )
    total_credits_used_display = serializers.IntegerField(
        help_text="Sum of credits actually consumed from MANUAL_GRANT buckets, in display units."
    )
    total_credits_remaining_display = serializers.IntegerField(
        help_text="Sum of all remaining credits across active MANUAL_GRANT buckets."
    )
    unique_recipients = serializers.IntegerField(
        help_text="Number of distinct users who have received at least one manual grant."
    )
    active_grants = serializers.IntegerField(
        help_text="Number of grants that are not expired and not exhausted."
    )
    expired_grants = serializers.IntegerField()
    exhausted_grants = serializers.IntegerField()
    expiring_soon_grants = serializers.IntegerField(
        help_text="Active grants with an expires_at within the next 30 days."
    )
    grants_by_admin = AdminGrantByAdminSerializer(
        many=True,
        help_text="Per-admin breakdown of grants issued, for accountability across superadmins.",
    )


class BetaSummarySerializer(serializers.Serializer):
    total_beta_users = serializers.IntegerField()
    active_last_7_days_percent = serializers.FloatField()
    avg_credits_used = serializers.FloatField()
    percent_users_at_cap = serializers.FloatField()
    avg_days_to_first_action = serializers.FloatField()
    credit_used_greater_than_60_percent = serializers.FloatField(
        help_text="Percent of beta users who have used at least 60% of their credits."
    )
    percent_unused_credits = serializers.FloatField()

    # Absolute counts
    credit_used_greater_than_60_count = serializers.IntegerField(
        help_text="Beta users who have used at least 60% of their credits."
    )
    active_last_7_days_count = serializers.IntegerField()

    # Step 4 (owner, 2026-11-25): conversion page numbers. These cover ALL
    # individual teachers, not only the beta cohort above.
    paying_users_count = serializers.IntegerField(
        help_text=(
            "All individual teachers (not only the beta cohort) with an active, "
            "Stripe-billed individual plan (Standard, Pro, Power or Custom; not "
            "a trial, Beta, a school license or a plan given without payment)."
        )
    )
    conversion_start_date = serializers.DateField(
        help_text=(
            "Trials started on or after this date (00:00 UTC) are the ones "
            "counted in new_trial_signups_count and the trial conversion rate."
        )
    )
    new_trial_signups_count = serializers.IntegerField(
        help_text=(
            "Individual teachers whose free trial started in the last 30 days "
            "and on or after conversion_start_date."
        )
    )
    trial_conversion_trials_count = serializers.IntegerField(
        help_text=(
            "Conversion rate denominator: individual teachers whose free trial "
            "started on or after conversion_start_date."
        )
    )
    trial_conversion_converted_count = serializers.IntegerField(
        help_text=(
            "Conversion rate numerator: of those teachers, the ones with an "
            "active, Stripe-billed individual plan now."
        )
    )
    trial_conversion_percent = serializers.FloatField(
        help_text=(
            "trial_conversion_converted_count / trial_conversion_trials_count "
            "x 100, rounded to 2 places; 0 when there are no trials."
        )
    )
    churn_30d_base_count = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "All individual teachers paying (active, Stripe-billed individual "
            "plan) 30 days ago. Null when subscription history does not reach "
            "back that far."
        ),
    )
    churn_30d_lost_count = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Of those, the teachers not paying now: their paid subscription "
            "ended in the last 30 days (a switch to another paid plan is not "
            "lost). Null as above."
        ),
    )
    churn_30d_percent = serializers.FloatField(
        allow_null=True,
        help_text=(
            "churn_30d_lost_count / churn_30d_base_count x 100, rounded to 2 "
            "places; 0 when nobody was paying; null as above."
        ),
    )


class DailyTimeSeriesSerializer(serializers.Serializer):
    date = serializers.DateField()
    credits = serializers.IntegerField()


class BetaCohortStatsSerializer(serializers.Serializer):
    standard_allocation = serializers.IntegerField()
    total_users_analyzed = serializers.IntegerField()
    average_credit_used = serializers.FloatField()
    median_credit_used = serializers.FloatField()
    p90_credit_used = serializers.FloatField()
    average_days_to_reach_cap = serializers.IntegerField()
    percent_unused_credits = serializers.FloatField()


class FeatureConsumptionTimeSeriesSerializer(serializers.Serializer):
    date = serializers.DateField()
    avg_tokens_grading = serializers.FloatField()
    avg_tokens_feedback = serializers.FloatField()
    avg_tokens_creation = serializers.FloatField()


class BetaFeatureMixSerializer(serializers.Serializer):
    grading_percent = serializers.FloatField()
    creation_percent = serializers.FloatField()
    feedback_percent = serializers.FloatField()
    other_percent = serializers.FloatField()
    avg_tokens_grading = serializers.FloatField()
    avg_tokens_creation = serializers.FloatField()
    avg_tokens_feedback = serializers.FloatField()
    avg_tokens_other = serializers.FloatField()
    total_analytics_views = serializers.IntegerField()
    views_per_user = serializers.FloatField()
    primary_driver = serializers.CharField()


# --- Feature adoption (owner GO 2026-12-16; billing/feature_adoption.py) ---


class FeatureAdoptionQuerySerializer(serializers.Serializer):
    """The query of GET beta-chart/feature-adoption/. All optional."""

    start_date = serializers.DateField(
        required=False,
        help_text="First UTC day of the window (YYYY-MM-DD). Default: 59 days "
        "before end_date.",
    )
    end_date = serializers.DateField(
        required=False,
        help_text="Last UTC day of the window (YYYY-MM-DD), not after today. "
        "Default: today, or 59 days after start_date if only that is given "
        "(not past today).",
    )
    plan = serializers.ChoiceField(
        choices=feature_adoption.PLAN_VALUES,
        required=False,
        help_text="Only teachers whose CURRENT plan is this: trial, standard, "
        "pro, power, custom or license.",
    )

    def validate(self, attrs):
        now_day = feature_adoption.today()
        end = attrs.get("end_date")
        if end is not None and end > now_day:
            raise serializers.ValidationError(
                {"end_date": "end_date can't be after today (UTC)."}
            )
        window = feature_adoption.window_for(attrs.get("start_date"), end, now_day)
        if window.start > window.end:
            raise serializers.ValidationError(
                {"start_date": "start_date must be on or before end_date."}
            )
        attrs["window"] = window
        return attrs


class AdoptionWindowSerializer(serializers.Serializer):
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    days = serializers.IntegerField()


class AdoptionFiltersSerializer(serializers.Serializer):
    plan = serializers.CharField(allow_null=True)


class AdoptionBasisSerializer(serializers.Serializer):
    active = serializers.ChoiceField(
        choices=[feature_adoption.ACTIVE_EXACT, feature_adoption.ACTIVE_ACCESS_ONLY],
        help_text="How 'active' was measured: sign_in_or_activity (a sign-in "
        "or any use of the app in the window), or access_only (the window "
        "starts before the first activity record; every teacher with access "
        "counts).",
    )
    plan = serializers.ChoiceField(
        choices=[
            feature_adoption.PLAN_CURRENT,
            feature_adoption.PLAN_REBUILT,
            feature_adoption.PLAN_BEFORE_HISTORY,
        ],
        help_text="How the plan at the end of the window was found: current "
        "(the window ends today), rebuilt (individual plans and trials from "
        "their history, school licenses from the current allocation) or "
        "rebuilt_before_history (as rebuilt, from before subscription history "
        "was exact).",
    )
    activity_from = serializers.DateField(allow_null=True)
    sign_in_days_from = serializers.DateField(allow_null=True)


class AdoptionRateSerializer(serializers.Serializer):
    percent = serializers.FloatField(allow_null=True)
    teachers_using_ai = serializers.IntegerField()
    active_teachers = serializers.IntegerField()


class AdoptionActionsSerializer(serializers.Serializer):
    total = serializers.IntegerField()


class AdoptionFeatureNameSerializer(serializers.Serializer):
    feature = serializers.CharField()
    label = serializers.CharField()


class AdoptionTopFeatureSerializer(serializers.Serializer):
    feature = serializers.CharField(allow_null=True)
    label = serializers.CharField(allow_null=True)
    teachers = serializers.IntegerField()
    tied_with = AdoptionFeatureNameSerializer(many=True)


class AdoptionAverageSerializer(serializers.Serializer):
    average = serializers.FloatField(allow_null=True)
    teachers_using_ai = serializers.IntegerField()


class AdoptionCardsSerializer(serializers.Serializer):
    ai_usage_rate = AdoptionRateSerializer()
    ai_actions = AdoptionActionsSerializer()
    top_feature = AdoptionTopFeatureSerializer()
    avg_features_per_teacher = AdoptionAverageSerializer()


class AdoptionFeatureMixSerializer(serializers.Serializer):
    grading_percent = serializers.FloatField()
    creation_percent = serializers.FloatField()
    feedback_percent = serializers.FloatField()
    other_percent = serializers.FloatField()
    avg_credits_grading = serializers.FloatField()
    avg_credits_creation = serializers.FloatField()
    avg_credits_feedback = serializers.FloatField()
    avg_credits_other = serializers.FloatField()
    primary_driver = serializers.CharField()


class AdoptionBarSerializer(serializers.Serializer):
    feature = serializers.CharField()
    label = serializers.CharField()
    plan_gated = serializers.BooleanField()
    teachers_used = serializers.IntegerField()
    eligible_teachers = serializers.IntegerField()
    percent = serializers.FloatField(allow_null=True)
    actions = serializers.IntegerField()


class FeatureAdoptionResponseSerializer(serializers.Serializer):
    window = AdoptionWindowSerializer()
    filters = AdoptionFiltersSerializer()
    basis = AdoptionBasisSerializer()
    active_teachers = serializers.IntegerField()
    cards = AdoptionCardsSerializer()
    feature_mix = AdoptionFeatureMixSerializer()
    feature_adoption = AdoptionBarSerializer(many=True)


# --- User Acquisition & Paid Growth (owner GO 2026-12-16;
# billing/acquisition_growth.py) ---

RANGE_CHOICES_TEXT = "must be one of 7d, 30d, 60d, 90d, 6m, 12m."
#: What the renderer shows as `message` (it puts the field label first).
RANGE_MESSAGE = f"Range: {RANGE_CHOICES_TEXT}"


class AcquisitionGrowthQuerySerializer(serializers.Serializer):
    """The query of GET beta-chart/acquisition-growth/."""

    range = serializers.ChoiceField(
        choices=list(acquisition_growth.RANGES),
        required=False,
        default=acquisition_growth.DEFAULT_RANGE,
        # Blank allowed here only so that "range=" reaches validate_range
        # and is refused like any other value, not read as the default.
        allow_blank=True,
        error_messages={"invalid_choice": RANGE_CHOICES_TEXT},
        help_text="7d, 30d, 60d (default) or 90d: that many UTC days ending "
        "today. 6m or 12m: from the day after the same date 6 or 12 calendar "
        "months ago, through today (6m on 16 Dec: 17 Jun to 16 Dec).",
    )

    def validate_range(self, value):
        if value not in acquisition_growth.RANGES:
            raise serializers.ValidationError(RANGE_CHOICES_TEXT)
        return value


class AcquisitionGrowthDaySerializer(serializers.Serializer):
    date = serializers.DateField(help_text="A UTC day.")
    new_registered_users = serializers.IntegerField(
        help_text="Self-signed teachers whose email was verified this day "
        "(a Google sign-up: when it activated)."
    )
    new_paying_users = serializers.IntegerField(
        allow_null=True,
        help_text="Users who paid for the first time this day (earliest "
        "paid_since of a Stripe-billed individual plan). Null: no data (the "
        "day begins before paying_history_from).",
    )


class AcquisitionGrowthTotalSerializer(serializers.Serializer):
    current = serializers.IntegerField(
        allow_null=True,
        help_text="Total over the period. Null when a day of it has no data.",
    )
    previous = serializers.IntegerField(
        allow_null=True,
        help_text="Total over the same-length period just before. Null when a "
        "day of it has no data.",
    )
    percent_change = serializers.FloatField(
        allow_null=True,
        help_text="(current - previous) / previous * 100, 2 decimals. Null when "
        "previous is 0 or null, or current is null.",
    )


class AcquisitionGrowthTotalsSerializer(serializers.Serializer):
    new_registered_users = AcquisitionGrowthTotalSerializer()
    new_paying_users = AcquisitionGrowthTotalSerializer()


class AcquisitionGrowthResponseSerializer(serializers.Serializer):
    range = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField(help_text="Today (UTC).")
    days = serializers.IntegerField()
    previous_start_date = serializers.DateField()
    previous_end_date = serializers.DateField()
    paying_history_from = serializers.DateTimeField(
        allow_null=True,
        help_text="From when first payments are exact. Days that begin "
        "before it have new_paying_users null. Null: exact for every day.",
    )
    series = AcquisitionGrowthDaySerializer(many=True)
    totals = AcquisitionGrowthTotalsSerializer()


# --- Daily AI credit usage chart (owner 2026-12-17; billing/credit_usage_chart.py) ---


class CreditUsageQuerySerializer(AcquisitionGrowthQuerySerializer):
    """The query of GET beta-chart/credit-usage/: the same range values,
    date rules and 400 text as acquisition-growth."""


class CreditUsageDaySerializer(serializers.Serializer):
    date = serializers.DateField(help_text="A UTC day.")
    credits = serializers.IntegerField(
        help_text="AI credits all teachers used this day (refunds left out), "
        "rounded half up. 0 when none."
    )


class CreditUsageTotalsSerializer(serializers.Serializer):
    current = serializers.IntegerField(help_text="AI credits over the period.")
    previous = serializers.IntegerField(
        help_text="AI credits over the same number of days just before."
    )
    percent_change = serializers.FloatField(
        allow_null=True,
        help_text="(current - previous) / previous * 100 on the unrounded "
        "amounts, 2 decimals. Null when previous is 0.",
    )


class CreditUsageResponseSerializer(serializers.Serializer):
    range = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField(help_text="Today (UTC).")
    days = serializers.IntegerField()
    previous_start_date = serializers.DateField()
    previous_end_date = serializers.DateField()
    series = CreditUsageDaySerializer(many=True)
    totals = CreditUsageTotalsSerializer()


# --- AI Processing Load & Queue Pressure and the Timing & Load cards (owner
# 2026-12-17; billing/queue_pressure.py, billing/timing_cards.py, their shared
# rules billing/task_timing.py) ---

WINDOW_CHOICES_TEXT = f"must be one of {', '.join(task_timing.WINDOWS)}."
FEATURE_CHOICES_TEXT = f"must be one of {', '.join(task_timing.FEATURES)}."
#: What the renderer shows as `message` (it puts the field label first).
WINDOW_MESSAGE = f"Window: {WINDOW_CHOICES_TEXT}"
FEATURE_MESSAGE = f"Feature: {FEATURE_CHOICES_TEXT}"


class QueuePressureQuerySerializer(serializers.Serializer):
    """The query of GET beta-chart/queue-pressure/."""

    window = serializers.ChoiceField(
        choices=list(task_timing.WINDOWS),
        required=False,
        default=task_timing.DEFAULT_WINDOW,
        # Blank allowed only so that "window=" reaches validate_window and is
        # refused like any other value, not read as the default.
        allow_blank=True,
        error_messages={"invalid_choice": WINDOW_CHOICES_TEXT},
        help_text="24h (default): the 24 UTC hours ending with this one. 7d: "
        "the 168 UTC hours ending with this one. 30d and 60d: the 30 or 60 "
        "UTC days ending today.",
    )
    feature = serializers.ChoiceField(
        choices=list(task_timing.FEATURES),
        required=False,
        allow_blank=True,
        error_messages={"invalid_choice": FEATURE_CHOICES_TEXT},
        help_text="Count only this feature's tasks (a key of `features`). "
        "Leave it out for every AI task.",
    )

    def validate_window(self, value):
        if value not in task_timing.WINDOWS:
            raise serializers.ValidationError(WINDOW_CHOICES_TEXT)
        return value

    def validate_feature(self, value):
        if value not in task_timing.FEATURES:
            raise serializers.ValidationError(FEATURE_CHOICES_TEXT)
        return value


class TimingCardsQuerySerializer(QueuePressureQuerySerializer):
    """The query of GET beta-chart/timing-cards/: the chart's window and
    feature values; its window defaults to 60d (owner 2026-12-17)."""

    window = serializers.ChoiceField(
        choices=list(task_timing.WINDOWS),
        required=False,
        default=task_timing.CARDS_DEFAULT_WINDOW,
        allow_blank=True,  # see QueuePressureQuerySerializer.window
        error_messages={"invalid_choice": WINDOW_CHOICES_TEXT},
        help_text="60d (default) or 30d: the 60 or 30 UTC days ending today. "
        "24h: the 24 UTC hours ending with this one. 7d: the 168 UTC hours "
        "ending with this one.",
    )

    feature = serializers.ChoiceField(
        choices=list(task_timing.FEATURES),
        required=False,
        allow_blank=True,
        error_messages={"invalid_choice": FEATURE_CHOICES_TEXT},
        help_text="Count only this feature's tasks in `queue_wait` and "
        "`success_rate` (a key of the chart's `features`). "
        "`grading_turnaround` is always grading.",
    )


class QueuePressurePointSerializer(serializers.Serializer):
    start = serializers.DateTimeField(help_text="The bucket's start (UTC).")
    peak_queued = serializers.IntegerField(
        help_text="The most tasks waiting at the same moment in this bucket."
    )
    peak_processing = serializers.IntegerField(
        help_text="The most tasks running at the same moment in this bucket."
    )


class QueuePressureFiltersSerializer(serializers.Serializer):
    feature = serializers.CharField(allow_null=True)


class QueuePressureFeatureSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="The value for `feature`.")
    label = serializers.CharField()


class QueuePressureResponseSerializer(serializers.Serializer):
    window = serializers.CharField()
    bucket = serializers.ChoiceField(choices=["hour", "day"])
    start = serializers.DateTimeField(help_text="The first bucket's start (UTC).")
    end = serializers.DateTimeField(
        help_text="The end of the last bucket, the current hour or day (UTC)."
    )
    as_of = serializers.DateTimeField(help_text="When the numbers were taken.")
    filters = QueuePressureFiltersSerializer()
    currently_processing = serializers.IntegerField(
        help_text="Tasks running now (stale ones left out)."
    )
    currently_queued = serializers.IntegerField(
        help_text="Tasks waiting now (stale ones left out)."
    )
    series = QueuePressurePointSerializer(many=True)
    features = QueuePressureFeatureSerializer(many=True)


class TimingCardTimesSerializer(serializers.Serializer):
    p50_seconds = serializers.FloatField(
        allow_null=True, help_text="The median job's time. Null when count is 0."
    )
    p95_seconds = serializers.FloatField(
        allow_null=True,
        help_text="95% of jobs took this long or less (a real job's time). "
        "Null when count is 0.",
    )
    count = serializers.IntegerField(help_text="The jobs measured.")


class TimingCardSuccessSerializer(serializers.Serializer):
    percent = serializers.FloatField(
        allow_null=True,
        help_text="success_count / (success_count + failure_count) * 100, 2 "
        "decimals. Null when both are 0.",
    )
    success_count = serializers.IntegerField()
    failure_count = serializers.IntegerField()


class TimingCardApiSerializer(serializers.Serializer):
    p50_ms = serializers.FloatField(
        allow_null=True, help_text="Median API response time, ms (1 decimal)."
    )
    p95_ms = serializers.FloatField(
        allow_null=True,
        help_text="95% of API requests were answered in this many ms or less. "
        "Estimated within its time bucket; 30 s or more shows 30000.",
    )
    count = serializers.IntegerField(
        allow_null=True, help_text="API requests timed in the window."
    )
    measured_since = serializers.DateTimeField(
        allow_null=True,
        help_text="When timing began (the first request timed). After the "
        "window's start: the numbers cover only part of the window.",
    )


class TimingCardsSerializer(serializers.Serializer):
    grading_turnaround = TimingCardTimesSerializer(
        help_text="Grading jobs that succeeded in the window: requested to "
        "result ready. Always grading, whatever the feature filter."
    )
    queue_wait = TimingCardTimesSerializer(
        help_text="AI jobs that started in the window: requested to started."
    )
    success_rate = TimingCardSuccessSerializer(
        help_text="AI jobs that ended in the window, succeeded or failed. "
        "Cancelled jobs and files refused for credits are left out."
    )
    api_response_time = TimingCardApiSerializer(
        help_text="API requests (under /api/) timed in the hours of the window, "
        "from Django receiving each to its response being ready. Not timed: "
        "health checks, the API docs, Stripe webhooks, CORS preflights, file "
        "and streaming downloads. Every field null when none was timed."
    )


class TimingCardsResponseSerializer(serializers.Serializer):
    window = serializers.CharField()
    start = serializers.DateTimeField(help_text="The window's start (UTC).")
    end = serializers.DateTimeField(
        help_text="The window's end, the end of the current hour or day (UTC)."
    )
    as_of = serializers.DateTimeField(help_text="When the numbers were taken.")
    filters = QueuePressureFiltersSerializer()
    cards = TimingCardsSerializer()


class PeakUsageHourSerializer(serializers.Serializer):
    hour_24h = serializers.IntegerField()
    total_credits = serializers.IntegerField()


class WeeklyGrowthSerializer(serializers.Serializer):
    week_start = serializers.DateField()
    total_credits = serializers.IntegerField()


class InfrastructureInsightSerializer(serializers.Serializer):
    peak_hour = serializers.IntegerField(allow_null=True)
    current_week_velocity = serializers.IntegerField()


class UsageQuintileBreakdownSerializer(serializers.Serializer):
    group_label = serializers.CharField()
    user_count = serializers.IntegerField()
    user_ids = serializers.ListField(child=serializers.UUIDField())
    grading_percent = serializers.FloatField()
    feedback_percent = serializers.FloatField()
    creation_percent = serializers.FloatField()
    other_percent = serializers.FloatField()


class UsageQuintileResponseSerializer(serializers.Serializer):
    quintiles = UsageQuintileBreakdownSerializer(many=True)


class IntentSignalDistributionSerializer(serializers.Serializer):
    signal_count = serializers.IntegerField()
    user_count = serializers.IntegerField()
    user_ids = serializers.ListField(child=serializers.UUIDField())


class ChurnMonthSerializer(serializers.Serializer):
    month = serializers.CharField(help_text="Calendar month, YYYY-MM (UTC).")
    base_count = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Individual teachers paying (active, Stripe-billed individual "
            "plan) at the start of the month. Null when no_data."
        ),
    )
    lost_count = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Of those, the teachers not paying at the end of the month (now, "
            "for the current month): their paid subscription ended in it. A "
            "switch to another paid plan is not lost. Null when no_data."
        ),
    )
    churn_percent = serializers.FloatField(
        allow_null=True,
        help_text=(
            "lost_count / base_count x 100, rounded to 2 places; 0 when nobody "
            "was paying. Null when no_data."
        ),
    )
    partial = serializers.BooleanField(
        help_text="True for the current month: its figures run to now."
    )
    no_data = serializers.BooleanField(
        help_text=(
            "True when the month begins before subscription start and end "
            "times were recorded exactly; its figures are null."
        )
    )


class ChurnMonthlyResponseSerializer(serializers.Serializer):
    months = ChurnMonthSerializer(
        many=True, help_text="The last 12 calendar months, oldest first."
    )


class IntentSignalResponseSerializer(serializers.Serializer):
    distribution = IntentSignalDistributionSerializer(many=True)


class CreditUsageBucketSerializer(serializers.Serializer):
    bucket = serializers.CharField()
    user_count = serializers.IntegerField()
    user_ids = serializers.ListField(child=serializers.UUIDField())


class CreditUsageDistributionResponseSerializer(serializers.Serializer):
    distribution = CreditUsageBucketSerializer(many=True)


class BetaUserFeatureMixSerializer(serializers.Serializer):
    grading_percent = serializers.FloatField()
    creation_percent = serializers.FloatField()
    feedback_percent = serializers.FloatField()
    other_percent = serializers.FloatField()


class ConversionLeadMetricsSerializer(serializers.Serializer):
    credit_usage = serializers.IntegerField()
    usage_percentage = serializers.FloatField()
    login_days = serializers.IntegerField()
    last_active = serializers.DateField(allow_null=True)
    primary_use_case = serializers.CharField()


class ConversionLeadFlagsSerializer(serializers.Serializer):
    """The two signals (Step 2, owner 2026-11-25; billing.intent_signals)."""

    at_60_percent = serializers.BooleanField(
        help_text="Used at least 60% of their credit allocation."
    )
    active_last_week = serializers.BooleanField(help_text="Active in the last 7 days.")


class BetaUserDetailResponseSerializer(serializers.Serializer):
    # Identity & Probability
    id = serializers.UUIDField()
    name = serializers.CharField()
    email = serializers.EmailField()
    score = serializers.FloatField()

    # Metrics & Flags (Lead Summary)
    metrics = ConversionLeadMetricsSerializer()
    flags = ConversionLeadFlagsSerializer()

    # The lead row's plan and usage fields (S11), in its order.
    plan_tier = serializers.CharField(read_only=True, allow_null=True)
    plan_category = serializers.CharField(read_only=True, allow_null=True)
    plan_interval = serializers.CharField(read_only=True, allow_null=True)
    credits_left = serializers.IntegerField(read_only=True, allow_null=True)
    papers_graded = serializers.IntegerField(read_only=True)
    assignments_created = serializers.IntegerField(read_only=True)
    activated_at = serializers.DateTimeField(read_only=True)

    # Behavioral Charts & Engagement
    daily_usage = DailyTimeSeriesSerializer(many=True)
    feature_mix = BetaUserFeatureMixSerializer()
    dashboard_view_count = serializers.IntegerField()


class ConversionLeadSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    email = serializers.EmailField()
    score = serializers.FloatField()
    metrics = ConversionLeadMetricsSerializer()
    flags = ConversionLeadFlagsSerializer()


class ConversionLeadListSerializer(ConversionLeadSerializer):
    """A row of the sales-leads list: the lead plus the teacher's plan and
    usage, with the names, types and nulls of the user list's row
    (users.list_serializers.UserListSerializer; none of those fields has
    help_text there). ConversionLeadSerializer itself stays as it was: the
    custom AI prompt's lead block uses it."""

    plan_tier = serializers.CharField(read_only=True, allow_null=True)
    plan_category = serializers.CharField(read_only=True, allow_null=True)
    plan_interval = serializers.CharField(read_only=True, allow_null=True)
    credits_left = serializers.IntegerField(read_only=True, allow_null=True)
    papers_graded = serializers.IntegerField(read_only=True)
    assignments_created = serializers.IntegerField(read_only=True)
    activated_at = serializers.DateTimeField(read_only=True)


class BetaProfileSerializer(serializers.ModelSerializer):
    """
    Serializer for the BetaProfile model providing deep insights
    into user behavior and credit consumption.
    """

    # Bring in user details for context without extra DB hits
    # (handled via select_related in ViewSet)
    user_email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.CharField(source="user.get_full_name", read_only=True)

    # Calculated Fields for the Dashboard
    credits_remaining = serializers.SerializerMethodField()
    utilization_percentage = serializers.SerializerMethodField()

    class Meta:
        model = BetaProfile
        fields = [
            "id",
            "user_email",
            "full_name",
            "joined_beta_at",
            "first_ai_action_at",
            "last_active_at",
            "last_login_date",
            "initial_beta_credits",
            "total_credits_used",
            "credits_remaining",
            "credits_used_grading",
            "credits_used_creation",
            "analytics_view_count",
            "distinct_login_days",
            "has_hit_80_percent",
            "has_hit_cap",
            "conversion_probability",
            "days_to_first_action",
            "usage_velocity",
            "utilization_percentage",
        ]
        read_only_fields = [
            "total_credits_used",
            "conversion_probability",
            "usage_velocity",
        ]

    @extend_schema_field(serializers.IntegerField())
    def get_credits_remaining(self, obj) -> int:
        """Calculates current credit balance."""
        return max(0, obj.initial_beta_credits - obj.total_credits_used)

    @extend_schema_field(serializers.FloatField())
    def get_utilization_percentage(self, obj) -> float:
        """Calculates how much of the initial grant has been consumed."""
        if obj.initial_beta_credits == 0:
            return 0.0
        percentage = (obj.total_credits_used / obj.initial_beta_credits) * 100
        return round(percentage, 2)


class SchoolCreditAllocationSerializer(serializers.ModelSerializer):
    """
    Serializer for the SchoolCreditAllocation model.

    Represents a teacher's individual credit allocation under a LicenseSubscription.
    Each teacher gets independent credit tracking and consumption.
    """

    user_email = serializers.CharField(source="user.email", read_only=True)
    user_full_name = serializers.CharField(source="user.get_full_name", read_only=True)
    display_monthly_allocation = serializers.IntegerField(read_only=True)
    license_school_name = serializers.CharField(
        source="license_subscription.school.name", read_only=True
    )
    license_plan_name = serializers.CharField(
        source="license_subscription.plan.display_name", read_only=True
    )

    class Meta:
        model = SchoolCreditAllocation
        fields = [
            "id",
            "license_subscription",
            "user",
            "user_email",
            "user_full_name",
            "monthly_allocation",
            "display_monthly_allocation",
            "license_school_name",
            "license_plan_name",
            "is_active",
            "is_admin_allocation",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "display_monthly_allocation",
            "user_email",
            "user_full_name",
            "license_school_name",
            "license_plan_name",
            "is_admin_allocation",
        ]

    def to_representation(self, instance):
        """Customize output representation."""
        ret = super().to_representation(instance)
        # Return the raw monthly_allocation in the response
        ret["monthly_allocation"] = instance.monthly_allocation
        return ret


#: Fields a PATCH to a licence would otherwise accept and silently drop:
#: update() applies only auto_renew and custom_price_cents. A CHANGED value is
#: refused, naming the route that does make the change (H-57). An unchanged
#: value, as a client echoing the whole object back sends, is accepted.
LICENCE_NOT_PATCHABLE = {
    "max_seats": "Seats can't be changed here. Use the update_seats action.",
    "plan": "The plan can't be changed here. Use the change_plan action.",
    "billing_method": (
        "The billing method can't be changed here. Use the convert-to-offline "
        "or convert-to-stripe action."
    ),
    "contract_months": "The contract length can't be changed after creation.",
    "school": "A license's school can't be changed after creation.",
    "admin_user": "The license admin can't be changed here.",
    "stripe_subscription_id": "The Stripe subscription can't be changed here.",
}


STRIPE_PRICE_NOT_PATCHABLE = (
    "The price of a Stripe-billed license can't be changed here. Use the "
    "change_plan action with custom_price_cents."
)


def _stored_differs(instance, field, value) -> bool:
    """True when a PATCH `value` for `field` is not what `instance` holds."""
    stored = getattr(instance, field)
    if hasattr(value, "pk") or hasattr(stored, "pk"):
        return getattr(value, "pk", value) != getattr(stored, "pk", stored)
    # A blank and a null Stripe id are the same "none".
    return (value or None) != (stored or None)


class LicenseSubscriptionSerializer(serializers.ModelSerializer):
    """
    Serializer for the LicenseSubscription model.

    Represents a school/institutional subscription for multiple teachers.
    Each teacher gets an independent credit allocation but cannot modify billing.
    """

    teacher_count = serializers.IntegerField(read_only=True)
    school_name = serializers.CharField(source="school.name", read_only=True)
    plan_name = serializers.CharField(source="plan.display_name", read_only=True)
    plan_category = serializers.CharField(source="plan.category", read_only=True)
    admin_email = serializers.CharField(source="admin_user.email", read_only=True)
    monthly_credits = serializers.IntegerField(
        source="plan.monthly_credits", read_only=True
    )
    display_monthly_credits = serializers.IntegerField(
        source="plan.display_monthly_credits", read_only=True
    )
    allocations = SchoolCreditAllocationSerializer(many=True, read_only=True)
    teacher_emails = serializers.ListField(
        child=serializers.EmailField(),
        write_only=True,
        required=False,
        help_text="List of teacher emails to enroll in the license.",
    )
    custom_price_cents = serializers.IntegerField(required=False, allow_null=True)
    carry_forward_teachers = serializers.BooleanField(
        required=False,
        default=True,
        help_text=(
            "When creating a replacement license for a school that already "
            "has an active one, re-enroll its currently-active teachers "
            "under the new license (no invitation email sent to them) "
            "instead of stranding them on the deactivated old license. "
            "Default True; pass False for an intentional clean-slate "
            "replacement."
        ),
    )

    billing_method = serializers.ChoiceField(
        choices=LicenseBillingMethod.choices,
        required=False,
        default=LicenseBillingMethod.STRIPE,
        help_text="STRIPE (default) or OFFLINE. Changed only via the dedicated "
        "convert-to-stripe / convert-to-offline actions after creation, never "
        "via a plain PATCH — see LicenseSubscriptionSerializer.update().",
    )
    is_active = serializers.BooleanField(
        read_only=True,
        help_text="Read-only. A plain PATCH used to be able to flip this "
        "directly, which for a STRIPE-billed license deactivated the local "
        "row without ever cancelling the real Stripe subscription -- the "
        "school kept being billed with no local record left to reconcile "
        "against. Use the dedicated cancel action instead, which forks on "
        "billing_method and (for STRIPE) tells Stripe to actually stop "
        "renewing before touching any local state.",
    )

    class Meta:
        model = LicenseSubscription
        fields = [
            # Identifiers
            "id",
            "school",
            "admin_user",
            "plan",
            # Read-only display
            "school_name",
            "admin_email",
            "plan_name",
            "plan_category",
            "monthly_credits",
            "display_monthly_credits",
            # Billing / Contract
            "contract_months",
            "max_seats",
            "billing_cycle_start",
            "billing_cycle_end",
            "is_active",
            "auto_renew",
            "stripe_subscription_id",
            "billing_method",
            "custom_price_cents",
            # Statistics
            "teacher_count",
            "allocations",
            # "active_teacher_count",
            # Write only
            "teacher_emails",
            "carry_forward_teachers",
            # Timestamps
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "teacher_count",
            "school_name",
            "plan_name",
            "plan_category",
            "admin_email",
            "monthly_credits",
            "display_monthly_credits",
            "allocations",
            "billing_cycle_start",
            "billing_cycle_end",
        ]

        extra_kwargs = {
            "school": {"write_only": True},
            # Optional: derived from the school when omitted. See validate().
            "admin_user": {"write_only": True, "required": False},
            "plan": {"write_only": True},
            "contract_months": {"write_only": True},
            "max_seats": {"write_only": True},
            "auto_renew": {"required": False},
        }

    def validate_plan(self, value):
        """
        Validate that the selected plan is a LICENSE category plan.
        """
        if value.category != PlanCategory.LICENSE:
            raise serializers.ValidationError(
                f"License subscriptions require a LICENSE plan, not {value.category}."
            )
        return value

    def to_representation(self, instance):
        """Customize output representation."""
        ret = super().to_representation(instance)
        # Include active allocations count
        ret["active_teacher_count"] = instance.allocations.filter(
            is_active=True, is_admin_allocation=False
        ).count()
        return ret

    def validate_contract_months(self, value):
        if value < 1:
            raise serializers.ValidationError("Contract months must be at least 1.")
        return value

    def validate_max_seats(self, value):
        if value <= 0:
            raise serializers.ValidationError("max_seats must be a positive integer.")
        return value

    def validate(self, attrs):
        """Fill in admin_user from the school, and vet it either way.

        admin_user is optional: a license belongs to a school, and the
        school already knows who its admin is, so omitting it is the normal
        path and the server derives it. Supplying one is still allowed (a
        school with several admins may designate which of them holds
        billing) and is validated against the school.

        The service layer enforces the same rules (and is the real guard -
        the Stripe webhook path never goes through this serializer).
        Repeating it here is so an API caller gets a 400 naming the
        offending field instead of the 500 an uncaught service-layer
        ValueError would produce.
        """
        attrs = super().validate(attrs)

        if self.instance is not None:
            refused = {
                field: message
                for field, message in LICENCE_NOT_PATCHABLE.items()
                if field in attrs
                and _stored_differs(self.instance, field, attrs[field])
            }
            # The price of a Stripe-billed license is Stripe's too: a local-only
            # change would diverge from what Stripe charges (v2's note 3, the
            # divergence H-28 removed from change_plan). Offline licences
            # keep a PATCHable price.
            if (
                "custom_price_cents" in attrs
                and self.instance.billing_method == LicenseBillingMethod.STRIPE
                and _stored_differs(
                    self.instance, "custom_price_cents", attrs["custom_price_cents"]
                )
            ):
                refused["custom_price_cents"] = STRIPE_PRICE_NOT_PATCHABLE
            # A non-empty list is a caller who believes teachers were added.
            # Empty or absent is ignored, as an echoed create form sends it.
            # carry_forward_teachers is ignored: it defaults to True and only
            # governs a replacement licence's creation.
            if attrs.get("teacher_emails"):
                refused["teacher_emails"] = (
                    "Teachers can't be added here. Use the add_teachers action."
                )
            if refused:
                # Nothing in the request is applied: the whole PATCH fails.
                raise serializers.ValidationError(refused)

        explicit_admin = attrs.get("admin_user")
        school = attrs.get("school") or getattr(self.instance, "school", None)

        if self.instance is None:
            # Create: always resolve, so a caller who names nobody still
            # ends up with the school's own admin on the license.
            needs_resolving = True
        else:
            # Update: only when the caller actually touches one side of the
            # pair. Re-validating an untouched stored admin_user on every
            # PATCH would make unrelated edits (auto_renew, max_seats) fail
            # on any legacy row that predates this guard - locking ops out
            # of exactly the rows they need to repair. Changing `school`
            # alone DOES re-check, since the stored admin belongs to the
            # old school and would otherwise silently cross tenants.
            needs_resolving = explicit_admin is not None or "school" in attrs

        if needs_resolving and school:
            candidate = explicit_admin or getattr(self.instance, "admin_user", None)
            try:
                attrs["admin_user"] = LicenseSubscriptionService.resolve_admin_user(
                    school, candidate
                )
            except ValueError as exc:
                raise serializers.ValidationError(
                    {
                        "admin_user": describe_user_error(
                            exc, fallback_message="This admin user can't be used."
                        )
                    }
                ) from exc

        return attrs

    def create(self, validated_data):
        """
        Create a new license subscription using the service layer.
        teacher_emails is extracted and passed to the service.
        """
        teacher_emails = validated_data.pop("teacher_emails", [])
        custom_price_cents = validated_data.pop("custom_price_cents", None)
        billing_method = validated_data.pop(
            "billing_method", LicenseBillingMethod.STRIPE
        )
        carry_forward_teachers = validated_data.pop("carry_forward_teachers", True)

        # The service expects these as arguments
        school = validated_data.pop("school")
        plan = validated_data.pop("plan")
        # Optional: validate() fills it in from the school, and the service
        # resolves it again if it's still None.
        admin_user = validated_data.pop("admin_user", None)
        contract_months = validated_data.pop("contract_months", 12)
        max_seats = validated_data.pop("max_seats", 0)

        # Any remaining validated_data should be passed (e.g., is_active, auto_renew)
        # but we can ignore them because the service sets defaults.
        # However, we support passing is_active/auto_renew if needed (though not typical).
        # We'll pass them as kwargs to the service if present.
        extra_kwargs = {
            k: v for k, v in validated_data.items() if k in ["is_active", "auto_renew"]
        }

        # Only the service's user-input refusals become a 400 (seat count,
        # plan, admin). A bare ValueError is a bug and stays a loud 500.
        try:
            license_sub = LicenseSubscriptionService.create_license_subscription(
                school=school,
                plan=plan,
                admin_user=admin_user,
                teacher_emails=teacher_emails,
                contract_months=contract_months,
                max_seats=max_seats,
                custom_price_cents=custom_price_cents,
                billing_method=billing_method,
                carry_forward_teachers=carry_forward_teachers,
                **extra_kwargs,
            )
        except LicenseRequestError as exc:
            raise serializers.ValidationError({"non_field_errors": [str(exc)]}) from exc

        return license_sub

    def update(self, instance, validated_data):
        """
        Partial update support for simple fields.
        We do not support changing the plan, school, or admin via this endpoint.
        Those operations are handled by dedicated actions.
        """
        # Allowed to update: auto_renew, custom_price_cents.
        # is_active is deliberately NOT settable here -- see its field
        # declaration above. Flipping it off must go through the cancel
        # action so a STRIPE license's real subscription is told to stop
        # renewing first; flipping it back on must go through a real
        # renewal/reactivation path, not a bare PATCH.
        instance.auto_renew = validated_data.get("auto_renew", instance.auto_renew)
        instance.custom_price_cents = validated_data.get(
            "custom_price_cents", instance.custom_price_cents
        )
        instance.save(
            update_fields=[
                "auto_renew",
                "custom_price_cents",
                "updated_at",
            ]
        )
        return instance


class LicensePlanChangeResultSerializer(serializers.Serializer):
    """
    Output contract for the license plan-change endpoint
    (POST /billing/license-subscriptions/{id}/change_plan/).

    Mirrors the discriminated-response pattern used for the individual
    plan-change endpoint (PlanChangeResultSerializer), adapted for the two
    billing methods a license can be on:

      action == "charged"
          STRIPE billing, price increased — the school was charged the
          prorated difference immediately.

      action == "changed_deferred_billing"
          STRIPE billing, price decreased — plan/allocations updated now,
          but the lower price only applies starting the next Stripe
          invoice (no refund for the current cycle).

      action == "changed_no_billing_impact"
          STRIPE billing, effective price unchanged — plan swapped locally,
          nothing to charge or defer on Stripe's side.

      action == "recorded_offline"
          OFFLINE billing, either direction — no Stripe call was made; a
          LicenseBillingRecord accounting note was logged and the school's
          actual invoice/contract needs manual adjustment.

    In every case, `license` reflects the already-applied result — unlike
    the individual endpoint's "downgrade_scheduled" action, there is no
    "nothing has happened yet, wait for a webhook" case here: license plan
    changes apply immediately regardless of which action fired.
    """

    action = serializers.ChoiceField(
        choices=[
            "charged",
            "changed_deferred_billing",
            "changed_no_billing_impact",
            "recorded_offline",
        ]
    )
    message = serializers.CharField(
        help_text="Human-readable summary of what happened, safe to show directly to the user."
    )
    license = LicenseSubscriptionSerializer(
        help_text="The license subscription, reflecting the already-applied plan change."
    )


class UpdateLicenseSeatsSerializer(serializers.Serializer):
    max_seats = serializers.IntegerField(
        min_value=1, help_text="The new maximum number of teacher seats"
    )


class ChangeLicensePlanSerializer(serializers.Serializer):
    plan = serializers.PrimaryKeyRelatedField(
        queryset=SubscriptionPlan.objects.filter(category=PlanCategory.LICENSE),
        required=True,
    )
    custom_price_cents = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text="Optional custom price in cents. Set to null to remove custom price.",
    )


class LicenseBillingRecordSerializer(serializers.ModelSerializer):
    performed_by_email = serializers.EmailField(
        source="performed_by.email", read_only=True, allow_null=True
    )

    class Meta:
        model = LicenseBillingRecord
        fields = [
            "id",
            "license_subscription",
            "record_type",
            "amount_paid_cents",
            "payment_reference",
            "payment_method_label",
            "notes",
            "previous_billing_cycle_end",
            "new_billing_cycle_end",
            "performed_by_email",
            "created_at",
        ]
        read_only_fields = fields


class OfflineLicenseRenewalSerializer(serializers.Serializer):
    new_billing_cycle_end = serializers.DateTimeField(
        help_text="Exact new billing_cycle_end for this license."
    )
    amount_paid_cents = serializers.IntegerField(
        required=False, allow_null=True, min_value=0
    )
    payment_reference = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=200
    )
    payment_method_label = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=100
    )
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class ManualTeacherOverageGrantSerializer(serializers.Serializer):
    teacher_id = serializers.UUIDField()
    blocks = serializers.IntegerField(min_value=1)
    amount_paid_cents = serializers.IntegerField(
        required=False, allow_null=True, min_value=0
    )
    payment_reference = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=200
    )
    payment_method_label = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=100
    )
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class PurchaseLicenseOverageSerializer(serializers.Serializer):
    total_blocks = serializers.IntegerField(min_value=1)
    allocations = serializers.DictField(
        child=serializers.IntegerField(min_value=1),
        help_text="Mapping of teacher UUID (string) to number of blocks to allocate.",
    )
    payment_method = serializers.ChoiceField(
        choices=["stripe", "offline_request"],
        default="stripe",
        required=False,
        help_text=(
            "'stripe' (default): school-admin callers route through Stripe "
            "Checkout, super-admin callers grant immediately. "
            "'offline_request': school-admin only — creates a request "
            "pending superadmin review; nothing is charged or granted "
            "until approved. Ignored for super-admin callers, who always "
            "get an immediate grant regardless of this value."
        ),
    )
    success_url = serializers.URLField(
        required=False,
        allow_null=True,
        help_text=(
            "Required if you are the school admin AND payment_method is "
            "'stripe' (routes through Stripe Checkout). Ignored for super "
            "admin grants and for payment_method='offline_request'."
        ),
    )
    cancel_url = serializers.URLField(required=False, allow_null=True)
    credit_request_id = serializers.UUIDField(
        required=False,
        help_text=(
            "Optional. A teacher's waiting credit request that this purchase "
            "answers. Give all the blocks to that teacher."
        ),
    )

    def validate_allocations(self, value):
        # Keys are normalized to the canonical lowercase-hyphenated UUID
        # string (str(uuid.UUID(...))) rather than kept as-submitted. Every
        # downstream consumer (license_service.py's active-teacher checks,
        # the offline-grant path, and the webhook fulfillment handler)
        # compares these keys against str(some_user.id), which is always
        # lowercase — an un-normalized uppercase/mixed-case UUID here would
        # cause a valid, active teacher to look "missing" (or, in the
        # webhook, be silently skipped after payment already succeeded).
        clean = {}
        for teacher_id, blocks in value.items():
            try:
                normalized_id = str(uuid.UUID(str(teacher_id)))
            except (ValueError, TypeError, AttributeError) as exc:
                raise serializers.ValidationError(
                    f"{teacher_id!r} is not a valid teacher UUID."
                ) from exc
            if normalized_id in clean:
                raise serializers.ValidationError(
                    f"Duplicate teacher {normalized_id!r} in allocations "
                    "(case-insensitive match) — each teacher may appear only once."
                )
            clean[normalized_id] = int(blocks)
        return clean

    def validate(self, attrs):
        allocations = attrs.get("allocations") or {}
        total_blocks = attrs.get("total_blocks")
        allocated_sum = sum(allocations.values())
        if allocated_sum != total_blocks:
            raise serializers.ValidationError(
                {
                    "allocations": (
                        f"Sum of allocated blocks ({allocated_sum}) must "
                        f"equal total_blocks ({total_blocks})."
                    )
                }
            )
        return attrs


class LicenseOveragePurchaseResultSerializer(serializers.Serializer):
    """
    Discriminated response — see `action`:
      "checkout" -> school admin path. Redirect to `checkout_url`; nothing
                    has been granted yet.
      "granted"  -> super admin path. `allocations` reflects what was
                    already credited, right now, with no Stripe charge.
      "offline_request_pending" -> school admin, payment_method=
                    "offline_request". Nothing granted yet; `request_id`
                    identifies the LicenseOverageOfflineRequest awaiting
                    superadmin review.
    """

    action = serializers.ChoiceField(
        choices=["checkout", "granted", "offline_request_pending"]
    )
    message = serializers.CharField()

    # Present when action is "checkout"
    checkout_url = serializers.URLField(required=False, allow_null=True)
    checkout_session_id = serializers.CharField(required=False, allow_null=True)
    intent_id = serializers.UUIDField(required=False, allow_null=True)
    amount_cents = serializers.IntegerField(required=False, allow_null=True)

    # Present when action is "offline_request_pending"
    request_id = serializers.UUIDField(required=False, allow_null=True)

    # both actions
    total_blocks = serializers.IntegerField(required=False)

    # Present when action is "granted"
    allocations = serializers.ListField(required=False)


class PaymentMethodSerializer(serializers.Serializer):
    """
    Not model-backed — every field here is read live from a Stripe
    PaymentMethod object, never persisted locally. Exists purely so
    drf_spectacular has a declared response shape, matching the
    convention every other endpoint in this codebase follows.
    """

    id = serializers.CharField()
    brand = serializers.CharField()
    last4 = serializers.CharField()
    exp_month = serializers.IntegerField()
    exp_year = serializers.IntegerField()
    is_default = serializers.BooleanField()


class LicenseOverageOfflineRequestListSerializer(serializers.ModelSerializer):
    """
    Superadmin review-queue row for a LicenseOverageOfflineRequest. Shows
    everything a reviewer needs to safely approve/reject: who requested
    it, the exact per-teacher breakdown (with a LIVE is_currently_active
    flag, since the roster can drift while a request sits pending), the
    quoted price vs. the plan's current price, and — once reviewed — the
    outcome.
    """

    school_name = serializers.CharField(
        source="license_subscription.school.name", read_only=True
    )
    license_id = serializers.UUIDField(source="license_subscription_id", read_only=True)
    license_is_active = serializers.BooleanField(
        source="license_subscription.is_active", read_only=True
    )
    requested_by_email = serializers.EmailField(
        source="requested_by.email", read_only=True
    )
    requested_by_name = serializers.CharField(
        source="requested_by.get_full_name", read_only=True
    )
    reviewed_by_email = serializers.EmailField(
        source="reviewed_by.email", read_only=True, allow_null=True
    )
    # The stored column, so no query per row (owner, 2026-12-02).
    credit_request_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="The teacher's credit request this offline request answers, or null.",
    )
    current_unit_price_cents = serializers.SerializerMethodField()
    age_seconds = serializers.SerializerMethodField()
    teacher_breakdown = serializers.SerializerMethodField()

    class Meta:
        model = LicenseOverageOfflineRequest
        fields = [
            "id",
            "school_name",
            "license_id",
            "license_is_active",
            "requested_by_email",
            "requested_by_name",
            "total_blocks",
            "amount_cents_quoted",
            "block_size_snapshot",
            "unit_price_cents_snapshot",
            "current_unit_price_cents",
            "teacher_breakdown",
            "status",
            "created_at",
            "age_seconds",
            "amount_confirmed_cents",
            "payment_reference",
            "payment_method_label",
            "fulfilled_allocations",
            "skipped_allocations",
            "rejection_reason",
            "reviewed_by_email",
            "reviewed_at",
            "credit_request_id",
        ]

    @extend_schema_field(serializers.IntegerField)
    def get_current_unit_price_cents(self, obj):
        return obj.license_subscription.plan.overage_block_price

    @extend_schema_field(serializers.FloatField)
    def get_age_seconds(self, obj):
        return (timezone.now() - obj.created_at).total_seconds()

    @extend_schema_field(serializers.ListField)
    def get_teacher_breakdown(self, obj):
        return LicenseSubscriptionService._build_offline_overage_teacher_breakdown(obj)


class ApproveOverageOfflineRequestSerializer(serializers.Serializer):
    amount_confirmed_cents = serializers.IntegerField(min_value=0)
    payment_reference = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=250
    )
    payment_method_label = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=100
    )
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class RejectOverageOfflineRequestSerializer(serializers.Serializer):
    rejection_reason = serializers.CharField(max_length=1000)


class ConvertToOfflineSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class CancelLicenseSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class SelectIndividualPlanSerializer(serializers.Serializer):

    plan_id = serializers.UUIDField(
        help_text="UUID of the SubscriptionPlan the user wants to move to."
    )
    success_url = serializers.URLField(
        help_text=(
            "Where Stripe Checkout should redirect on success. Only used if the "
            "backend determines a checkout redirect is needed (trial user, or no "
            "existing chargeable subscription); ignored for immediate "
            "upgrades and scheduled downgrades."
        )
    )
    cancel_url = serializers.URLField(
        help_text=(
            "Where Stripe Checkout should redirect if the user backs out. "
            "Same conditional-use note as success_url."
        )
    )

    def validate_plan_id(self, value):
        """
        Resolves and returns the SubscriptionPlan instance itself (not the raw
        UUID) so the view can use `serializer.validated_data["plan_id"]` directly
        — same convention already used by ManualCreditTopUpSerializer.validate_user_id
        elsewhere in this file.
        """
        try:
            plan = SubscriptionPlan.objects.get(id=value)
        except SubscriptionPlan.DoesNotExist as exc:
            raise serializers.ValidationError(
                "That plan no longer exists. Please choose another plan."
            ) from exc

        if plan.category != PlanCategory.INDIVIDUAL:
            raise serializers.ValidationError(
                "This endpoint only supports INDIVIDUAL plans. Institutional "
                "(school/license) billing is managed separately by school admins."
            )

        # An explicit allow-list, not a block-list: TRIAL is granted
        # automatically on registration, BETA / CUSTOM are assigned
        # out-of-band, and internal plans (e.g. the grading benchmark plan)
        # must never be reachable through self-serve plan selection. A
        # block-list silently admitted every new internal plan.
        from .plan_policy import SELF_SERVICE_PLAN_NAMES

        if plan.name not in SELF_SERVICE_PLAN_NAMES:
            raise serializers.ValidationError(
                f"The {plan.get_name_display()} plan cannot be selected directly."
            )

        if (plan.price_cents or 0) <= 0:
            # Extra refusal, not the eligibility rule: an allow-listed plan
            # saved without a price must not become a free self-serve plan.
            raise serializers.ValidationError(
                "This plan has no price configured and cannot be selected."
            )

        if not plan.is_active:
            raise serializers.ValidationError(
                "This plan is no longer available for new selections."
            )

        if not plan.stripe_price_id:
            raise serializers.ValidationError(
                "This plan isn't fully configured for billing yet. Please "
                "contact support."
            )

        return plan

    def validate(self, attrs):
        if attrs["success_url"] == attrs["cancel_url"]:
            # Not strictly harmful, but almost certainly a frontend mistake —
            # catch it early rather than silently sending the user to the same
            # page regardless of whether checkout succeeded or was cancelled.
            raise serializers.ValidationError(
                {"cancel_url": "success_url and cancel_url should not be identical."}
            )
        return attrs


class PlanChangeResultSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=[
            "checkout",
            "upgraded",
            "upgrade_checkout",
            "downgrade_scheduled",
            "upgrade_scheduled",
            "lateral_change_scheduled",
            "scheduled_change_scheduled",
            # "downgrade_cancelled"
        ]
    )
    message = serializers.CharField(
        help_text="Human-readable summary of what happened, safe to show directly to the user."
    )

    # Present when action is "checkout"
    checkout_url = serializers.URLField(required=False, allow_null=True)
    checkout_session_id = serializers.CharField(required=False, allow_null=True)

    # Present when action is "upgraded" or "downgrade_cancelled"
    subscription = UserSubscriptionSerializer(required=False, allow_null=True)

    # Present when action is "downgrade_scheduled"
    pending_plan = SubscriptionPlanSerializer(required=False, allow_null=True)
    effective_date = serializers.DateTimeField(required=False, allow_null=True)
    recommended_plan = SubscriptionPlanSerializer(required=False, allow_null=True)


class BillingTransactionSerializer(serializers.ModelSerializer):
    display_amount = serializers.SerializerMethodField()
    display_refunded_amount = serializers.SerializerMethodField()
    school_name = serializers.CharField(
        source="school.name", read_only=True, allow_null=True
    )
    performed_by_email = serializers.EmailField(
        source="performed_by.email", read_only=True, allow_null=True
    )

    class Meta:
        model = BillingTransaction
        fields = [
            "id",
            "source",
            "transaction_type",
            "status",
            "billing_method",
            "amount_cents",
            "display_amount",
            "refunded_amount_cents",
            "display_refunded_amount",
            "currency",
            "user",
            "user_subscription",
            "license_subscription",
            "school",
            "school_name",
            "stripe_invoice_id",
            "stripe_payment_intent_id",
            "stripe_checkout_session_id",
            "stripe_charge_id",
            "receipt_url",
            "description",
            "performed_by_email",
            "occurred_at",
            "created_at",
        ]
        read_only_fields = fields

    def get_display_amount(self, obj) -> float:
        return obj.display_amount

    def get_display_refunded_amount(self, obj) -> float:
        return obj.display_refunded_amount


# --- Peak usage v2 (owner 2026-12-17, rulings 1A and B; billing/peak_usage.py) ---


class PeakUsageQuerySerializer(AcquisitionGrowthQuerySerializer):
    """The query of GET beta-chart/peak-usage: the acquisition-growth
    ranges, with the same days and the same refusal."""


class PeakUsageHourRowSerializer(serializers.Serializer):
    hour_24h = serializers.IntegerField(help_text="UTC hour of the day, 0-23.")
    total_credits = serializers.IntegerField(
        help_text="AI credits used in this hour over the window (refunded "
        "usage left out), whole credits."
    )
    avg_credits_per_day = serializers.FloatField(
        help_text="Credits in this hour per day of the window (2 decimals)."
    )
    unique_active_users = serializers.IntegerField(
        help_text="Distinct teachers who used the app in this hour on any day "
        "of the window."
    )
    avg_active_users_per_day = serializers.FloatField(
        help_text="Each day's distinct teachers active in this hour, summed, "
        "divided by the days (2 decimals)."
    )
    ai_jobs = serializers.IntegerField(
        help_text="AI jobs started in this hour: non-refunded AI charges, one "
        "per charge (a charge over two credit buckets is one job)."
    )
    avg_ai_jobs_per_day = serializers.FloatField(
        help_text="AI jobs in this hour per day of the window (2 decimals)."
    )


class PeakUsageResponseSerializer(serializers.Serializer):
    range = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField(help_text="Today (UTC).")
    days = serializers.IntegerField(help_text="Days in the window, today included.")
    hours = PeakUsageHourRowSerializer(
        many=True, help_text="24 rows, hour 0 to 23, every hour present."
    )
