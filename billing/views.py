import logging
import time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Case, F, Q, Sum, Value, When
from django.db.models.aggregates import Avg, Count
from django.db.models.functions import ExtractHour, TruncDay, TruncWeek
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_filters.rest_framework import DjangoFilterBackend
from django_filters.utils import translate_validation
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    OpenApiTypes,
    extend_schema,
    extend_schema_view,
)
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ai_processor.models import AssistantType, ChatMessage, ChatSession, RoleType
from ai_processor.services import ai_processor
from AutoGrader.error_messages import describe_stripe_error, describe_user_error
from AutoGrader.reason_codes import CodedError, coded_response
from classrooms.permissions import IsNotStudent, IsSuperAdmin
from dashboard.serializers import (
    CustomAIPrompt,
    CustomAIReply,
    DashboardChatSessionSerializer,
)
from dashboard.throttling import CustomAIPromptThrottle
from users.models import UserTypes

from . import acquisition_growth as growth_numbers
from . import cancel_charge, conversion_numbers
from . import credit_usage_chart as usage_numbers
from . import feature_adoption as adoption_numbers
from . import intent_signals as signal_rules
from . import lead_filters
from . import peak_usage as peak_numbers
from . import queue_pressure as queue_numbers
from . import timing_cards as timing_numbers
from .credit_units import AVERAGE_PLACES, display_credits
from .imports import stripe
from .job_ref import ai_job_schema, with_ai_job_id
from .models import (
    BetaProfile,
    BillingInterval,
    CreditBucket,
    CreditBucketType,
    CreditLedger,
    CreditUsageLog,
    CreditWallet,
    LicenseSubscription,
    PlanCategory,
    PlanTier,
    SchoolCreditAllocation,
    SubscriptionPlan,
    UserSubscription,
)
from .plan_policy import self_service_plans
from .refusals import PERMANENT_AI_REFUSALS, log_refusal, refusal_response
from .serializers import (
    FEATURE_CHOICES_TEXT,
    FEATURE_MESSAGE,
    RANGE_CHOICES_TEXT,
    RANGE_MESSAGE,
    WINDOW_CHOICES_TEXT,
    WINDOW_MESSAGE,
    AcquisitionGrowthQuerySerializer,
    AcquisitionGrowthResponseSerializer,
    BetaCohortStatsSerializer,
    BetaFeatureMixSerializer,
    BetaProfileSerializer,
    BetaSummarySerializer,
    BetaUserDetailResponseSerializer,
    CarryOverHistorySerializer,
    ChurnMonthlyResponseSerializer,
    ConversionLeadListSerializer,
    ConversionLeadSerializer,
    CreditBucketSerializer,
    CreditLedgerSerializer,
    CreditUsageDistributionResponseSerializer,
    CreditUsageLogSerializer,
    CreditUsageQuerySerializer,
    CreditUsageResponseSerializer,
    CreditWalletSerializer,
    DailyTimeSeriesSerializer,
    FeatureAdoptionQuerySerializer,
    FeatureAdoptionResponseSerializer,
    FeatureConsumptionTimeSeriesSerializer,
    IntentSignalResponseSerializer,
    MyLicenseAdminSubscriptionSerializer,
    MyLicenseTeacherSubscriptionSerializer,
    MySubscriptionSerializer,
    OverageCheckoutRequestSerializer,
    OverageCheckoutSessionSerializer,
    OverageStatusSerializer,
    PeakUsageHourSerializer,
    PeakUsageQuerySerializer,
    PeakUsageResponseSerializer,
    PlanChangeResultSerializer,
    QueuePressureQuerySerializer,
    QueuePressureResponseSerializer,
    SelectIndividualPlanSerializer,
    SubscriptionPlanSerializer,
    TimingCardsQuerySerializer,
    TimingCardsResponseSerializer,
    UsageQuintileResponseSerializer,
    UsageSummarySerializer,
    UserSubscriptionSerializer,
    WeeklyGrowthSerializer,
)
from .services import AnalyticsService
from .stripe_service import (  # StripeSubscriptionMutationService,; StripeCheckoutService,
    IndividualPlanChangeService,
    StripeOverageService,
    StripeSubscriptionScheduleService,
    SubscriptionExpiredDuringRequest,
    SubscriptionReactivationService,
)
from .stripe_view_schemas import CANCEL_SCHEMA
from .subscription_resolver import (
    SOURCE_INDIVIDUAL,
    SOURCE_LICENSE_ADMIN,
    SOURCE_LICENSE_TEACHER,
    resolve_user_billing_context,
)

logger = logging.getLogger(__name__)


def get_or_create_dashboard_chat_session(user, assistant_type):
    session, _ = ChatSession.objects.get_or_create(
        user=user,
        assistant_type=assistant_type,
    )
    return session


def append_dashboard_chat_message(session, role, content):
    return ChatMessage.objects.create(
        session=session,
        role=role,
        content=content,
    )


def get_teacher_beta_profiles():
    return BetaProfile.objects.select_related("user").filter(
        user__user_type=UserTypes.TEACHER
    )


def top_leads(now, limit=None):
    """The sales-leads list's default rows (beta/intent-signals with no
    params): teacher profiles with their signals (billing.intent_signals),
    highest score first, then most credits used."""
    leads = signal_rules.annotate_signals(get_teacher_beta_profiles(), now).order_by(
        "-conversion_probability", "-total_credits_used"
    )
    return leads[:limit] if limit is not None else leads


def primary_use_case(profile):
    """ "Grading" when more credits went to grading than to creating
    assignments, else "Creation". A metric, not a signal (Step 2: it used
    to read the is_power_grader signal, which has the same rule)."""
    if profile.credits_used_grading > profile.credits_used_creation:
        return "Grading"
    return "Creation"


def lead_rows(leads, usage=None):
    """One sales-lead row per profile, as the leads list shows it. `leads`
    must carry the signal annotations (annotate_signals). The custom AI
    prompt's lead block uses the same rows (brief 5). The usage number is the
    wallet's, the user list's credits_used (S10); `usage` is
    lead_filters.row_values for these leads, fetched here when not given."""
    leads = list(leads)
    if usage is None:
        usage = lead_filters.row_values(p.user_id for p in leads)
    rows = []
    for p in leads:
        rows.append(
            {
                "id": str(p.user.id),
                "name": p.user.get_full_name(),
                "email": p.user.email,
                "score": round(p.conversion_probability, 1),
                "metrics": {
                    "credit_usage": usage[p.user_id]["credits_used"],
                    # `or 1` matches intent_signal_detail and beta_dashboard.
                    # This was the one site of the four that divided by the
                    # raw field: a BetaProfile seeded from a plan whose
                    # monthly_credits is still the 0 default made the whole
                    # sales-leads endpoint 500 — not just that row.
                    "usage_percentage": round(
                        (
                            usage[p.user_id]["credits_used_raw"]
                            / (p.initial_beta_credits or 1)
                        )
                        * 100,
                        1,
                    ),
                    "login_days": p.distinct_login_days,
                    "last_active": (
                        p.last_active_at.date() if p.last_active_at else None
                    ),
                    "primary_use_case": primary_use_case(p),
                },
                "flags": {name: getattr(p, name) for name in signal_rules.FLAGS},
            }
        )
    return rows


@extend_schema_view(
    list=extend_schema(
        tags=["Subscription Plans"],
        summary="List all subscription plans",
        description="Retrieve a list of all available subscription plans, "
        "including their credit allocations and pricing.",
    ),
    retrieve=extend_schema(
        tags=["Subscription Plans"],
        summary="Retrieve a subscription plan",
        description="Retrieve detailed information about a specific subscription plan by its ID.",
    ),
    create=extend_schema(
        tags=["Subscription Plans"],
        summary="Create a new subscription plan",
        description="Create a new subscription plan. This action is restricted to super administrators.",
    ),
    update=extend_schema(
        tags=["Subscription Plans"],
        summary="Update a subscription plan",
        description="Update an existing subscription plan. This action is restricted to super administrators.",
    ),
    partial_update=extend_schema(
        tags=["Subscription Plans"],
        summary="Partially update a subscription plan",
        description="Partially update an existing subscription plan. This action is "
        "restricted to super administrators.",
    ),
    destroy=extend_schema(
        tags=["Subscription Plans"],
        summary="Delete a subscription plan",
        description="Delete a subscription plan. This action is restricted to super administrators.",
    ),
)
class SubscriptionPlanViewSet(viewsets.ModelViewSet):
    """
    Viewset for viewing and managing subscription plans.
    - LIST / RETRIEVE: Accessible by any authenticated user.
    - CREATE / UPDATE / DELETE: Restricted to Super Admins.
    """

    queryset = SubscriptionPlan.objects.prefetch_related(
        "feature_inclusions__feature"
    ).filter(is_active=True)
    serializer_class = SubscriptionPlanSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "post", "patch", "delete", "options"]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]

    def get_permissions(self):
        """
        Instantiates and returns the list of permissions that this view requires.
        """
        if self.action in ["list", "retrieve"]:
            permission_classes = [IsAuthenticated]
        else:
            permission_classes = [IsAuthenticated, IsSuperAdmin]
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user

        # Super admins see all plans (for admin panel)
        if user.is_superuser and user.user_type == UserTypes.SUPER_ADMIN:
            return queryset

        # Everyone else sees only the self-service catalog: a plan is not
        # listable just because it is active and INDIVIDUAL (BETA, TRIAL
        # and internal plans are too). A retrieve may additionally read
        # the plan the caller is currently on or has pending, which is
        # already visible to them through /subscription/me.
        visible = Q(pk__in=self_service_plans().values("pk"))
        if self.action == "retrieve":
            own = UserSubscription.objects.filter(user=user, is_active=True)
            visible |= Q(pk__in=own.values("plan_id")) | Q(
                pk__in=own.exclude(pending_plan__isnull=True).values("pending_plan_id")
            )
        return queryset.filter(visible)

    @extend_schema(
        tags=["Subscription Plans"],
        summary="Create a custom license plan",
        description="Super admin only. Creates a new LICENSE plan with arbitrary credit/rollover/overage settings.",
        request=SubscriptionPlanSerializer,
        responses={201: SubscriptionPlanSerializer},
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="create-custom-license",
        permission_classes=[IsAuthenticated, IsSuperAdmin],
    )
    def create_custom_license(self, request):
        """
        Create a custom license plan (category=LICENSE, tier=CUSTOM)
        All fields are requkred except those with defaults
        """

        data = request.data.copy()

        # Force category and tier
        data["category"] = PlanCategory.LICENSE
        data["tier"] = PlanTier.CUSTOM

        # Ensure interval is MONTHLY (licenses are monthly)
        data["interval"] = BillingInterval.MONTHLY

        # Optionally generate a unique name if not provided
        if "name" not in data or not data["name"]:
            # Generate a name licke "CUSTOM_LICENSE_<timestamp>"
            data["name"] = f"CUSTOM_LICENSE_{int(time.time())}"

        serializer = SubscriptionPlanSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    list=extend_schema(
        tags=["User Subscriptions"],
        summary="List user subscriptions",
        description="Retrieve a list of user subscriptions. Regular users see only their own, "
        "while superadmins see all.",
    ),
    retrieve=extend_schema(
        tags=["User Subscriptions"],
        summary="Retrieve a user subscription",
        description="Retrieve detailed information about a specific user subscription by its ID.",
    ),
    create=extend_schema(
        tags=["User Subscriptions"],
        summary="Create a new user subscription",
        description="Create a new user subscription. This action is restricted to super administrators.",
    ),
    update=extend_schema(
        tags=["User Subscriptions"],
        summary="Update a user subscription",
        description="Update an existing user subscription. This action is restricted to super administrators.",
    ),
    partial_update=extend_schema(
        tags=["User Subscriptions"],
        summary="Partially update a user subscription",
        description="Partially update an existing user subscription. This action is restricted "
        "to super administrators.",
    ),
    destroy=extend_schema(
        tags=["User Subscriptions"],
        summary="Delete a user subscription",
        description="Delete a user subscription. This action is restricted to super administrators.",
    ),
)
class UserSubscriptionViewSet(viewsets.ModelViewSet):
    """
    Viewset for viewing and managing user subscriptions.
    - LIST / RETRIEVE: Users see their own; Super Admins see all.
    - CREATE / UPDATE / DELETE: Restricted to Super Admins.
    """

    queryset = UserSubscription.objects.all()
    serializer_class = UserSubscriptionSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "post", "patch", "delete", "options"]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["user", "plan", "is_active"]
    search_fields = ["user__email", "plan__name"]
    ordering_fields = ["created_at", "billing_cycle_end"]

    def get_queryset(self):
        """
        Filters the queryset based on the user's role.
        """
        queryset = super().get_queryset()
        if not (
            self.request.user.is_superuser
            and self.request.user.user_type == UserTypes.SUPER_ADMIN
        ):
            queryset = queryset.filter(user=self.request.user)
        return queryset

    def get_permissions(self):
        """
        Instantiates and returns the list of permissions that this view requires.
        """
        if self.action in ["list", "retrieve"]:
            permission_classes = [IsAuthenticated]
        else:
            # Includes create: it activates a plan and grants its credits
            # with no payment step, so it is an administrative tool.
            # Users subscribe through POST /subscription/select-plan.
            permission_classes = [IsAuthenticated, IsSuperAdmin]
        return [permission() for permission in permission_classes]


@extend_schema_view(
    list=extend_schema(
        tags=["Credit Wallets"],
        summary="List credit wallets",
        description="Retrieve a list of credit wallets. Regular users see only their own wallet.",
    ),
    retrieve=extend_schema(
        tags=["Credit Wallets"],
        summary="Retrieve a credit wallet",
        description="Retrieve detailed information about a specific credit wallet by its ID.",
    ),
    create=extend_schema(
        tags=["Credit Wallets"],
        summary="Create a new credit wallet",
        description="Create a new credit wallet. This action is restricted to super administrators.",
    ),
    update=extend_schema(
        tags=["Credit Wallets"],
        summary="Update a credit wallet",
        description="Update an existing credit wallet. This action is restricted to super administrators.",
    ),
    partial_update=extend_schema(
        tags=["Credit Wallets"],
        summary="Partially update a credit wallet",
        description="Partially update an existing credit wallet. This action is restricted to super administrators.",
    ),
    destroy=extend_schema(
        tags=["Credit Wallets"],
        summary="Delete a credit wallet",
        description="Delete a credit wallet. This action is restricted to super administrators.",
    ),
)
class CreditWalletViewSet(viewsets.ModelViewSet):
    """
    Viewset for viewing credit wallets.
    Write operations are not exposed via API as wallets are system-managed.
    """

    queryset = CreditWallet.objects.all()
    serializer_class = CreditWalletSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "post", "patch", "delete", "options"]

    filter_backends = [DjangoFilterBackend, OrderingFilter]
    ordering_fields = ["created_at", "updated_at"]

    def get_permissions(self):
        """
        Reads: any authenticated non-student (scoped to their own wallet by
        get_queryset). Writes: superadmin only - wallets are system-managed,
        and a writable wallet endpoint would let a user reset their own
        overage_blocks_used counter or delete billing state.
        """
        if self.action in ["list", "retrieve"]:
            permission_classes = [IsAuthenticated, IsNotStudent]
        else:
            permission_classes = [IsAuthenticated, IsSuperAdmin]
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        queryset = super().get_queryset()
        if not (
            self.request.user.is_superuser
            and self.request.user.user_type == UserTypes.SUPER_ADMIN
        ):
            queryset = queryset.filter(user=self.request.user)
        return queryset


@extend_schema_view(
    list=extend_schema(
        tags=["Credit Buckets"],
        summary="List credit buckets",
        description="Retrieve a list of credit buckets associated with the user's wallet.",
    ),
    retrieve=extend_schema(
        tags=["Credit Buckets"],
        summary="Retrieve a credit bucket",
        description="Retrieve detailed information about a specific credit bucket.",
    ),
    create=extend_schema(
        tags=["Credit Buckets"],
        summary="Create a new credit bucket",
        description="Create a new credit bucket. This action is restricted to super administrators.",
    ),
    update=extend_schema(
        tags=["Credit Buckets"],
        summary="Update a credit bucket",
        description="Update an existing credit bucket. This action is restricted to super administrators.",
    ),
    partial_update=extend_schema(
        tags=["Credit Buckets"],
        summary="Partially update a credit bucket",
        description="Partially update an existing credit bucket. This action is restricted to super administrators.",
    ),
    destroy=extend_schema(
        tags=["Credit Buckets"],
        summary="Delete a credit bucket",
        description="Delete a credit bucket. This action is restricted to super administrators.",
    ),
)
class CreditBucketViewSet(viewsets.ModelViewSet):
    """
    Viewset for viewing credit buckets.
    Buckets track specific pools of credits (Monthly, Carry Over, Overage).
    """

    queryset = CreditBucket.objects.all()
    serializer_class = CreditBucketSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "post", "patch", "delete", "options"]

    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ["bucket_type", "wallet"]
    ordering_fields = ["expires_at", "created_at"]

    def get_permissions(self):
        """
        Reads: any authenticated non-student (scoped to their own buckets by
        get_queryset). Writes: superadmin only - bucket rows ARE the credit
        balance, so a writable endpoint here is equivalent to letting any
        user mint unlimited credits into any wallet (the serializer's
        `wallet` field is a plain PK field, and create() is not scoped by
        get_queryset). The sanctioned grant path is ManualCreditService.
        """
        if self.action in ["list", "retrieve"]:
            permission_classes = [IsAuthenticated, IsNotStudent]
        else:
            permission_classes = [IsAuthenticated, IsSuperAdmin]
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        queryset = super().get_queryset()
        if not (
            self.request.user.is_superuser
            and self.request.user.user_type == UserTypes.SUPER_ADMIN
        ):
            queryset = queryset.filter(wallet__user=self.request.user)
        return queryset


@extend_schema_view(
    list=extend_schema(
        tags=["Credit Ledgers"],
        summary="List credit ledger entries",
        description="Retrieve the audit trail of all credit transactions for the user.",
    ),
    retrieve=extend_schema(
        tags=["Credit Ledgers"],
        summary="Retrieve a credit ledger entry",
        description="Retrieve a specific ledger entry by its ID.",
    ),
)
class CreditLedgerViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Viewset for viewing credit ledger entries.
    Provides an immutable audit trail of all grants, consumptions, and expirations.

    Read-only, and previously not: this was a ModelViewSet exposing POST,
    PATCH and DELETE to superadmins, two lines below a docstring calling
    the ledger immutable. That was a live HTTP path to forge or erase
    billing history. The ledger is written by the service layer only.
    """

    queryset = CreditLedger.objects.all()
    serializer_class = CreditLedgerSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "options"]

    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_fields = ["ledger_type", "bucket"]
    search_fields = ["reference"]
    ordering_fields = ["created_at"]

    def get_queryset(self):
        """
        Any authenticated non-student may read, scoped to their own
        entries; superadmins see everything. There is no write path: the
        ledger is the audit trail of every grant/consumption/refund, and
        letting anyone create or delete rows over HTTP makes billing
        history forgeable.
        """
        queryset = super().get_queryset()
        if not (
            self.request.user.is_superuser
            and self.request.user.user_type == UserTypes.SUPER_ADMIN
        ):
            queryset = queryset.filter(user_id=self.request.user.id)
        return queryset


@extend_schema_view(
    list=extend_schema(
        tags=["Credit Usage Logs"],
        summary="List credit usage logs",
        description="Retrieve detailed logs of how credits were consumed for specific tasks.",
    ),
    retrieve=extend_schema(
        tags=["Credit Usage Logs"],
        summary="Retrieve a credit usage log",
        description="Retrieve a specific usage log by its ID.",
    ),
)
class CreditUsageLogViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Viewset for viewing credit usage logs.
    Tracks feature-level consumption for precise usage analytics.
    """

    queryset = CreditUsageLog.objects.all()
    serializer_class = CreditUsageLogSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "options"]

    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_fields = ["wallet", "bucket", "feature", "task_type"]
    search_fields = ["task_id", "feature"]
    ordering_fields = ["created_at"]

    def get_queryset(self):
        # select_related("bucket") because CreditUsageLogSerializer exposes
        # `bucket_type` via source="bucket.bucket_type", so serializing a
        # page walked the relation once per row: a 20-row page measured 24
        # queries, and this is the endpoint that grows without bound as a
        # teacher consumes credits.
        queryset = cancel_charge.with_usage_note(
            super().get_queryset().select_related("bucket")
        )
        if not (
            self.request.user.is_superuser
            and self.request.user.user_type == UserTypes.SUPER_ADMIN
        ):
            queryset = queryset.filter(wallet__user=self.request.user)
        return queryset


def _none_subscription_response():
    """
    Payload for GET /subscription/me when the caller has no subscription of
    any kind, ever — no UserSubscription row (active OR expired) and no
    license context.
    """
    return {
        "status": "NONE",
        "message": "You don't have a subscription yet.",
    }


class SubscriptionManagementViewSet(viewsets.GenericViewSet):
    """
    Viewset for managing user subscriptions.
    """

    queryset = UserSubscription.objects.all()
    serializer_class = UserSubscriptionSerializer
    permission_classes = [IsAuthenticated, IsNotStudent]
    http_method_names = ["get", "head", "post", "patch", "delete", "options"]

    # Shared TTL with IndividualPlanChangeService._LOCK_TIMEOUT_SECONDS since
    # both lock the same key (billing:planchange:{user_id}).
    _BILLING_MUTATION_LOCK_TIMEOUT_SECONDS = 30

    def get_queryset(self):
        return UserSubscription.objects.filter(user=self.request.user, is_active=True)

    def get_permissions(self):
        # create activates a plan and grants its credits with no payment
        # step, so only a superadmin may call it. Every other action keeps
        # its class-level or @action-level permissions untouched.
        if self.action == "create":
            return [IsAuthenticated(), IsSuperAdmin()]
        return super().get_permissions()

    @extend_schema(
        tags=["Subscription"],
        summary="Get my subscription",
        description=(
            "Resolves the caller's current billing context regardless of "
            "track. Always returns 200; check `status` (ACTIVE / EXPIRED / "
            "NONE) and `subscription_source` to know what was resolved. "
            "ACTIVE: an INDIVIDUAL subscriber gets the existing "
            "UserSubscription-shaped payload, a teacher actively enrolled "
            "under a school LICENSE gets a LICENSE_TEACHER-shaped payload, "
            "a school admin managing an active LICENSE gets a "
            "LICENSE_ADMIN-shaped payload. EXPIRED: the caller has no "
            "active subscription/license context, but does have lapsed "
            "history on exactly one of the three tracks, checked in the "
            "same priority order as the ACTIVE case (individual, then "
            "license-admin, then license-teacher) — same per-track shape "
            "as ACTIVE, with renewal-countdown fields "
            "(next_renewal_date/days_until_renewal/"
            "days_until_next_credit_grant) null instead of a misleading "
            "clamped 0 (see `cancellation`/`stripe_status` or "
            "`is_license_active` for why it lapsed). A license teacher's "
            "`is_license_active` reflects the real parent-license state "
            "even when only the license itself lapsed and the teacher's "
            "own allocation row was never touched. NONE: no subscription "
            "or license history exists for this user on ANY track — a "
            "flat placeholder payload with the same field names as the "
            "INDIVIDUAL shape, everything null/false/0 except `status`."
        ),
        responses={
            200: OpenApiResponse(
                description=(
                    "One of MySubscriptionSerializer, "
                    "MyLicenseTeacherSubscriptionSerializer, or "
                    "MyLicenseAdminSubscriptionSerializer — discriminated "
                    "by `subscription_source`, with `status` ACTIVE, "
                    "EXPIRED, or NONE."
                ),
                examples=[
                    OpenApiExample(
                        name="Active individual subscription",
                        value={
                            "status": "ACTIVE",
                            "subscription_type": "INDIVIDUAL",
                            "is_active": True,
                            "plan": {"id": "3fd8...", "name": "PRO_MONTHLY"},
                            "billing_cycle_start": "2026-09-01T00:00:00Z",
                            "billing_cycle_end": "2026-10-01T00:00:00Z",
                            "next_renewal_date": "2026-10-01T00:00:00Z",
                            "days_until_renewal": 5,
                            "auto_renew": True,
                            "stripe_status": "active",
                            "cancellation": {
                                "cancelled_at": None,
                                "has_pending_cancellation": False,
                                "cancellation_effective_date": None,
                                "cancellation_message": None,
                            },
                        },
                    ),
                    OpenApiExample(
                        name="Expired individual subscription",
                        value={
                            "status": "EXPIRED",
                            "subscription_type": "INDIVIDUAL",
                            "is_active": False,
                            "plan": {"id": "3fd8...", "name": "PRO_MONTHLY"},
                            "billing_cycle_start": "2026-07-01T00:00:00Z",
                            "billing_cycle_end": "2026-08-01T00:00:00Z",
                            "next_renewal_date": None,
                            "days_until_renewal": None,
                            "auto_renew": False,
                            "stripe_status": "canceled",
                            "cancellation": {
                                "cancelled_at": "2026-07-15T00:00:00Z",
                                "has_pending_cancellation": False,
                                "cancellation_effective_date": None,
                                "cancellation_message": (
                                    "You cancelled this subscription on "
                                    "2026-07-15. You keep your current "
                                    "plan and credits until 2026-08-01, "
                                    "and it won't renew after that."
                                ),
                            },
                        },
                    ),
                    OpenApiExample(
                        name="Expired license (school admin)",
                        value={
                            "status": "EXPIRED",
                            "subscription_source": "LICENSE_ADMIN",
                            "is_active": False,
                            "plan": {"id": "9ac1...", "name": "SCHOOL_LICENSE"},
                            "billing_cycle_start": "2026-06-01T00:00:00Z",
                            "billing_cycle_end": "2026-09-01T00:00:00Z",
                            "days_until_renewal": None,
                            "auto_renew": False,
                            "stripe_status": "canceled",
                            "teacher_count": 12,
                            "max_seats": 20,
                            "managed_license_count": 0,
                            "has_other_managed_licenses": False,
                        },
                    ),
                    OpenApiExample(
                        name="Expired license (teacher)",
                        value={
                            "status": "EXPIRED",
                            "subscription_source": "LICENSE_TEACHER",
                            "school_name": "Lincoln High School",
                            "is_license_active": False,
                            "license_billing_cycle_start": "2026-06-01T00:00:00Z",
                            "license_billing_cycle_end": "2026-09-01T00:00:00Z",
                            "monthly_allocation": 1000000,
                            "display_monthly_allocation": 1000,
                            "next_credit_grant_at": None,
                            "days_until_next_credit_grant": None,
                        },
                    ),
                    OpenApiExample(
                        name="No subscription ever existed",
                        value={
                            "status": "NONE",
                            "message": "You don't have a subscription yet.",
                        },
                    ),
                ],
            ),
        },
    )
    @action(detail=False, methods=["get"], url_path="me")
    def get_my_subscription(self, request, *args, **kwargs):
        context = resolve_user_billing_context(request.user)

        if context.source == SOURCE_INDIVIDUAL:
            serializer = MySubscriptionSerializer(
                context.user_subscription,
                context={"request": request, "status": "ACTIVE"},
            )
            return Response(serializer.data)

        if context.source == SOURCE_LICENSE_TEACHER:
            serializer = MyLicenseTeacherSubscriptionSerializer(
                context.allocation, context={"status": "ACTIVE"}
            )
            return Response(serializer.data)

        if context.source == SOURCE_LICENSE_ADMIN:
            serializer = MyLicenseAdminSubscriptionSerializer(
                context.license_subscription,
                context={
                    "admin_user": request.user,
                    "managed_license_count": context.managed_license_count,
                    "status": "ACTIVE",
                },
            )
            return Response(serializer.data)

        # No active context on ANY track. Walk the exact same priority
        # order resolve_user_billing_context uses for the active case —
        # individual, then license-admin, then license-teacher — so a
        # user with lapsed history on more than one track (e.g. an old
        # individual subscriber who later became a license teacher whose
        # license also lapsed) gets whichever the active path would have
        # picked, not an arbitrary one. Only truly NONE if none of the
        # three has any history at all.
        last_sub = (
            UserSubscription.objects.filter(user=request.user, is_active=False)
            .select_related("plan", "pending_plan")
            .order_by("-billing_cycle_end")
            .first()
        )
        if last_sub:
            serializer = MySubscriptionSerializer(
                last_sub, context={"request": request, "status": "EXPIRED"}
            )
            return Response(serializer.data)

        last_managed_license = (
            LicenseSubscription.objects.filter(admin_user=request.user, is_active=False)
            .select_related("plan", "school")
            .order_by("-billing_cycle_end")
            .first()
        )
        if last_managed_license:
            serializer = MyLicenseAdminSubscriptionSerializer(
                last_managed_license,
                context={
                    "admin_user": request.user,
                    # By construction there is no ACTIVE license here,
                    # so 0 rather than the ACTIVE-path default of 1 —
                    # otherwise the frontend would be told this admin
                    # still manages one currently-live license.
                    "managed_license_count": 0,
                    "status": "EXPIRED",
                },
            )
            return Response(serializer.data)

        # Broadened past the SM's literal "is_active=False" spec on
        # purpose: an allocation can also stop being truly active
        # because its PARENT LICENSE lapsed while the allocation row
        # itself was never touched (is_active still True). This is the
        # exact complement of resolve_user_billing_context's ACTIVE
        # teacher condition (is_active=True AND
        # license_subscription__is_active=True) — catching only the
        # allocation-side flag would silently miss that second shape and
        # send that teacher to NONE despite having real history.
        # is_license_active on the serializer reports the real state
        # either way, off the allocation's actual (possibly-inactive)
        # parent license.
        last_allocation = (
            SchoolCreditAllocation.objects.filter(
                user=request.user, is_admin_allocation=False
            )
            .exclude(is_active=True, license_subscription__is_active=True)
            .select_related(
                "license_subscription",
                "license_subscription__plan",
                "license_subscription__school",
                "license_subscription__admin_user",
            )
            .order_by("-updated_at")
            .first()
        )
        if last_allocation:
            serializer = MyLicenseTeacherSubscriptionSerializer(
                last_allocation, context={"status": "EXPIRED"}
            )
            return Response(serializer.data)

        return Response(_none_subscription_response())

    @extend_schema(
        tags=["Subscription"],
        summary="Create a new subscription",
        description="Create a new subscription for the user.",
        request=UserSubscriptionSerializer,
        responses={
            201: OpenApiResponse(
                response=UserSubscriptionSerializer,
                description="Subscription created successfully",
            ),
            400: OpenApiResponse(
                description="Invalid input. Missing required fields or invalid data format"
            ),
        },
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        serializer.save()

        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        tags=["Subscription"],
        summary="Update a subscription",
        description="Update an existing subscription for the user.",
        responses={200: OpenApiResponse(response=SubscriptionPlanSerializer)},
    )
    @action(detail=False, methods=["get"], url_path="plan", url_name="plan")
    def plan(self, request, *args, **kwargs):
        user = request.user
        if user.is_superuser and user.user_type == UserTypes.SUPER_ADMIN:
            plans = SubscriptionPlan.objects.all()
        else:
            plans = self_service_plans()
        serializer = SubscriptionPlanSerializer(plans, many=True)
        return Response(serializer.data)

    @extend_schema(
        exclude=True,
        tags=["Subscription"],
        summary="Get subscription status",
        description="Get subscription status for the user.",
        responses={
            200: OpenApiResponse(response=UserSubscriptionSerializer),
            404: OpenApiResponse(
                description="You don't have an active subscription.",
                examples=[
                    OpenApiExample(
                        name="You don't have an active subscription.",
                        value={
                            "status": "inactive",
                            "message": "You don't have an active subscription.",
                        },
                    )
                ],
            ),
        },
    )
    @action(detail=False, methods=["get"], url_path="status", url_name="status")
    def status(self, request, *args, **kwargs):
        user_subscription = self.get_queryset().first()
        if not user_subscription:
            return Response(
                {
                    "status": "inactive",
                    "message": "You don't have an active subscription.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = self.get_serializer(user_subscription)
        return Response(serializer.data)

    @staticmethod
    def _billing_mutation_lock_key(user_id) -> str:
        """
        Shared with IndividualPlanChangeService.select_plan's lock key
        (billing:planchange:{user_id}) — deliberately the SAME key, not a
        separate one, so a plan change, a cancellation, and a resume can
        never run concurrently for the same user. All three are
        billing-mutating decisions about the same UserSubscription row.
        """
        return f"billing:planchange:{user_id}"

    @CANCEL_SCHEMA
    @action(detail=False, methods=["POST"])
    def cancel(self, request, *args, **kwargs):
        lock_key = self._billing_mutation_lock_key(request.user.id)
        if not cache.add(
            lock_key, "1", timeout=self._BILLING_MUTATION_LOCK_TIMEOUT_SECONDS
        ):
            return Response(
                {
                    "detail": "A billing change is already being processed for "
                    "your account. Please wait a moment and try again."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():

                user_subscription = (
                    UserSubscription.objects.select_for_update()
                    .filter(user=request.user, is_active=True)
                    .first()
                )
                if not user_subscription:
                    return Response(
                        {
                            "status": "inactive",
                            "message": "You don't have an active subscription to cancel.",
                        },
                        status=status.HTTP_404_NOT_FOUND,
                    )

                had_pending_change = bool(user_subscription.pending_plan_id)
                had_stripe_schedule = bool(user_subscription.stripe_schedule_id)
                # H-174: "already" needs a cancellation that was recorded
                # (or a trial, whose auto_renew is False by design). A paid
                # row with auto_renew False and NO date was never cancelled
                # through here: it is a trial converted before the
                # conversions set auto_renew, and Stripe was never told.
                # For it this request IS the cancellation, and says so.
                cancellation_never_recorded = (
                    not user_subscription.auto_renew
                    and not user_subscription.is_trial
                    and user_subscription.cancelled_at is None
                )
                was_already_not_renewing = (
                    not user_subscription.auto_renew
                    and not cancellation_never_recorded
                    and not had_pending_change
                    and not user_subscription.stripe_schedule_id
                )

                schedule_released = False

                if user_subscription.stripe_schedule_id:
                    try:
                        StripeSubscriptionScheduleService.release_schedule(
                            user_subscription
                        )
                        schedule_released = True
                    except ValueError as exc:
                        return Response(
                            {
                                "detail": describe_user_error(
                                    exc,
                                    fallback_message="We couldn't cancel the scheduled plan change. Please try again.",
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                if user_subscription.stripe_subscription_id:
                    try:
                        stripe.Subscription.modify(
                            user_subscription.stripe_subscription_id,
                            cancel_at_period_end=True,
                        )
                    except stripe.error.StripeError as exc:
                        if schedule_released:
                            user_subscription.pending_plan = None
                            user_subscription.pending_change_type = None
                            user_subscription.pending_change_note = None
                            user_subscription.stripe_schedule_id = None
                            user_subscription.save(
                                update_fields=[
                                    "pending_plan",
                                    "pending_change_type",
                                    "pending_change_note",
                                    "stripe_schedule_id",
                                    "updated_at",
                                ]
                            )
                        return Response(
                            {
                                "detail": (
                                    "Could not cancel your subscription with "
                                    "our payment provider: "
                                    + describe_stripe_error(
                                        exc,
                                        fallback_message="Please try again.",
                                    )
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                update_fields = []

                if user_subscription.auto_renew:
                    user_subscription.auto_renew = False
                    # Stamped ONLY on the True -> False transition, so a
                    # repeat cancel keeps the original date rather than
                    # sliding it forward, and a trial (whose auto_renew is
                    # False from birth without any cancellation having
                    # happened) never gets a fabricated one.
                    user_subscription.cancelled_at = timezone.now()
                    update_fields += ["auto_renew", "cancelled_at"]
                elif cancellation_never_recorded:
                    user_subscription.cancelled_at = timezone.now()
                    update_fields.append("cancelled_at")

                if had_pending_change:
                    user_subscription.pending_plan = None
                    user_subscription.pending_change_type = None
                    user_subscription.pending_change_note = None
                    user_subscription.stripe_schedule_id = None
                    update_fields += [
                        "pending_plan",
                        "pending_change_type",
                        "pending_change_note",
                        "stripe_schedule_id",
                    ]

                if had_stripe_schedule and schedule_released:
                    user_subscription.stripe_schedule_id = None
                    update_fields.append("stripe_schedule_id")

                if update_fields:
                    update_fields.append("updated_at")
                    user_subscription.save(update_fields=update_fields)

            if was_already_not_renewing:
                message = (
                    "Subscription is already set to not renew at the end of "
                    "the current billing cycle"
                )
            else:
                message = (
                    "Subscription will not renew at the end of the current "
                    "billing cycle"
                )
                if had_pending_change:
                    message += (
                        ". Your previously scheduled plan change has also "
                        "been cancelled"
                    )

            return Response(
                {"status": "cancelled", "message": message},
                status=status.HTTP_200_OK,
            )
        finally:
            cache.delete(lock_key)

    @extend_schema(
        tags=["Subscription"],
        summary="Resume a cancelled subscription",
        description=(
            "Reverses a previous cancel() call — as long as the current "
            "billing period has not yet ended (billing_cycle_end is still "
            "in the future)."
        ),
        responses={
            200: OpenApiResponse(
                description="Resumed, already active, or renewed during the request."
            ),
            400: OpenApiResponse(
                description="Nothing to resume, period already ended, or a Stripe error."
            ),
            404: OpenApiResponse(description="No active subscription found."),
        },
    )
    @action(detail=False, methods=["POST"])
    def resume(self, request, *args, **kwargs):
        lock_key = self._billing_mutation_lock_key(request.user.id)
        if not cache.add(
            lock_key, "1", timeout=self._BILLING_MUTATION_LOCK_TIMEOUT_SECONDS
        ):
            return Response(
                {
                    "detail": "A billing change is already being processed for "
                    "your account. Please wait a moment and try again."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            # --- Unlocked read: cheap validation before any Stripe call ---
            sub = (
                UserSubscription.objects.filter(user=request.user, is_active=True)
                .select_related("plan")
                .first()
            )
            if not sub:
                return Response(
                    {
                        "status": "inactive",
                        "message": "There's no subscription to resume.",
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            now = timezone.now()
            if now >= sub.billing_cycle_end:
                return Response(
                    {
                        "detail": (
                            "This subscription's current billing period has "
                            "already ended. Choose a plan to subscribe again."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # --- Reactivation core (Stripe reconciliation + locked local
            # write + compensating rollback) is shared with
            # IndividualPlanChangeService.select_plan's auto-resume path —
            # see SubscriptionReactivationService for the full behavior. ---
            try:
                result = SubscriptionReactivationService.reactivate_if_cancelling(
                    sub, now=now
                )
            except SubscriptionExpiredDuringRequest:
                # Superseded by a genuine renewal or expiry that completed
                # during the Stripe round trip above. Not an error — report
                # whatever the user's CURRENT state is.
                current_active = (
                    UserSubscription.objects.filter(user=request.user, is_active=True)
                    .select_related("plan")
                    .first()
                )
                if current_active:
                    return Response(
                        {
                            "status": "already_renewed",
                            "message": (
                                "Your subscription already renewed during "
                                "this request — no action was needed."
                            ),
                            "subscription": UserSubscriptionSerializer(
                                current_active
                            ).data,
                        },
                        status=status.HTTP_200_OK,
                    )
                return Response(
                    {
                        "detail": (
                            "Your subscription ended during this request. "
                            "Choose a plan to subscribe again."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except ValueError as exc:
                return Response(
                    {
                        "detail": describe_user_error(
                            exc,
                            fallback_message="We couldn't resume the subscription. Please try again.",
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            stripe_changed = result.stripe_changed
            local_changed = result.local_changed
            warnings = result.warnings

            logger.info(
                "Subscription %s resumed for user %s. stripe_changed=%s "
                "local_changed=%s is_trial=%s.",
                sub.id,
                request.user.id,
                stripe_changed,
                local_changed,
                sub.is_trial,
            )

            # --- Build response message ---
            sub.refresh_from_db()
            locked_sub = sub

            if sub.is_trial:
                if stripe_changed:
                    message = (
                        "Your trial will continue as normal and convert to "
                        "a paid subscription when it ends, unless you "
                        "cancel again before then."
                    )
                else:
                    message = (
                        "Free trials don't require resuming — yours will "
                        "simply run its course and end automatically at "
                        "its scheduled end date unless you subscribe to a "
                        "paid plan before then."
                    )
            elif result.scheduled_at_provider:
                # H-174: Stripe has a cancellation this request does not
                # undo. Saying "already active and set to renew" would be
                # false; so would "never scheduled to cancel".
                message = (
                    "A cancellation of this subscription is scheduled with "
                    "our payment provider and could not be undone here. "
                    "Nothing was changed. Please contact support if you "
                    "want to keep your subscription."
                )
            elif not stripe_changed and not local_changed:
                message = "Your subscription is already active and set to renew — nothing to resume."
            elif not stripe_changed:
                # H-174: nothing was scheduled to cancel at Stripe; only
                # our own record said so, and it has just been corrected.
                message = (
                    "Your subscription was never scheduled to cancel with "
                    "our payment provider. Our record showed otherwise and "
                    "has been corrected — it will renew normally."
                )
            else:
                message = "Your subscription has been resumed and will renew normally."

            return Response(
                {
                    "status": (
                        "resumed"
                        if (stripe_changed or local_changed)
                        else (
                            "cancellation_scheduled"
                            if result.scheduled_at_provider and not sub.is_trial
                            else "already_active"
                        )
                    ),
                    "message": message,
                    "warnings": warnings,
                    "subscription": UserSubscriptionSerializer(locked_sub).data,
                },
                status=status.HTTP_200_OK,
            )
        finally:
            cache.delete(lock_key)

    @extend_schema(
        tags=["Subscription — Stripe"],
        summary="Select an individual subscription plan",
        description=(
            "Single endpoint for moving from the free trial to a paid plan, "
            "or for upgrading/downgrading an existing paid plan."
        ),
        request=SelectIndividualPlanSerializer,
        responses={
            200: OpenApiResponse(
                response=PlanChangeResultSerializer,
                description="Plan change resolved — see `action` for which outcome occurred.",
            ),
            400: OpenApiResponse(
                description=(
                    "Invalid plan selection, or a business-rule rejection "
                    "(e.g. already on this plan, payment issue needs "
                    "resolving first, a plan change is already in progress)."
                )
            ),
        },
    )
    @action(detail=False, methods=["POST"], url_path="select-plan")
    def select_plan(self, request, *args, **kwargs):
        serializer = SelectIndividualPlanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        target_plan = serializer.validated_data["plan_id"]  # resolved instance
        success_url = serializer.validated_data["success_url"]
        cancel_url = serializer.validated_data["cancel_url"]

        try:
            result = IndividualPlanChangeService.select_plan(
                user=request.user,
                target_plan=target_plan,
                success_url=success_url,
                cancel_url=cancel_url,
            )
        except ValueError as exc:
            raise ValidationError(
                {
                    "detail": describe_user_error(
                        exc,
                        fallback_message="We couldn't change your plan. Please try again.",
                    )
                }
            ) from exc

        response_serializer = PlanChangeResultSerializer(result)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Subscription — Stripe"],
        operation_id="purchaseOverageCredits",
        summary="Purchase overage credit blocks",
        description=(
            "Creates a Stripe Checkout Session for purchasing one or more "
            "overage credit blocks. The authenticated user's active "
            "subscription determines the price per block and the maximum "
            "number of blocks that may be purchased during the current "
            "billing cycle.\n\n"
            "This endpoint **does not grant credits immediately**. Instead, "
            "it returns a Checkout URL that the frontend should redirect the "
            "customer to. Credits are granted only after Stripe confirms a "
            "successful payment via the `checkout.session.completed` webhook."
        ),
        request=OverageCheckoutRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=OverageCheckoutSessionSerializer,
                description=(
                    "Checkout Session created successfully. Redirect the user "
                    "to `checkout_url` to complete payment."
                ),
            ),
        },
    )
    @action(detail=False, methods=["POST"], url_path="credits/overage/purchase")
    def purchase_overage(self, request, *args, **kwargs):
        serializer = OverageCheckoutRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        success_url = serializer.validated_data["success_url"]
        cancel_url = serializer.validated_data["cancel_url"]
        quantity = serializer.validated_data["quantity"]

        try:

            result = StripeOverageService.create_overage_checkout_session(
                request.user, success_url, cancel_url, quantity
            )
        except CodedError as exc:
            return coded_response(exc)
        except ValueError as exc:
            return Response(
                {
                    "detail": describe_user_error(
                        exc,
                        fallback_message="We couldn't start the overage checkout. Please try again.",
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception:
            logger.exception(
                "Unexpected error during overage purchase for user %s",
                request.user.id,
            )
            return Response(
                {"detail": "An unexpected error occurred. Please try again later."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        response_data = {
            "checkout_url": result.url,
            "checkout_session_id": result.id,
            "message": "Taking you to secure checkout to buy your extra credits.",
        }
        return Response(
            OverageCheckoutSessionSerializer(response_data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        tags=["Subscription"],
        summary="Get subscription history",
        description="Get subscription history for the user.",
        responses={
            200: OpenApiResponse(response=UserSubscriptionSerializer),
            404: OpenApiResponse(
                description="No subscription history found",
                examples=[
                    OpenApiExample(
                        name="No subscription history found",
                        value={
                            "status": "inactive",
                            "message": "No subscription history found",
                        },
                    )
                ],
            ),
        },
    )
    @action(detail=False, methods=["GET"])
    def history(self, request, *args, **kwargs):
        """
        Query Params:
        - status: 'active' or 'inactive'
        - from_date: 'YYYY-MM-DD'
        - to_date: 'YYYY-MM-DD'
        """
        user = request.user
        queryset = UserSubscription.objects.filter(user=user).order_by("-created_at")

        status = request.query_params.get("status")
        from_date = request.query_params.get("from_date")
        to_date = request.query_params.get("to_date")

        if status:
            if status == "active":
                queryset = queryset.filter(is_active=True)
            elif status == "inactive":
                queryset = queryset.filter(is_active=False)

        if from_date:
            queryset = queryset.filter(created_at__gte=parse_datetime(from_date))

        if to_date:
            queryset = queryset.filter(created_at__lte=parse_datetime(to_date))

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Get credit wallet summary",
        description="Get credit wallet summary for the user.",
        responses={
            200: OpenApiResponse(response=CreditWalletSerializer),
            404: OpenApiResponse(
                description="No wallet found",
                examples=[
                    OpenApiExample(
                        name="No wallet found",
                        value={"status": "inactive", "message": "No wallet found"},
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-wallet",
        url_path="credits/wallet",
    )
    def wallet(self, request, *args, **kwargs):
        wallet = request.user.credit_wallet

        wallet.active_buckets_count = wallet.buckets.filter(
            expires_at__gt=timezone.now()
        ).count()

        serializer = CreditWalletSerializer(wallet)
        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Get subscription credit summary",
        description="Get subscription summary for the user.",
        responses={
            200: OpenApiResponse(response=UsageSummarySerializer),
            404: OpenApiResponse(
                description="You don't have a subscription yet. Choose a plan to get started.",
                examples=[
                    OpenApiExample(
                        name="You don't have a subscription yet. Choose a plan to get started.",
                        value={
                            "status": "inactive",
                            "message": "You don't have a subscription yet. Choose a plan to get started.",
                        },
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-summary",
        url_path="credits/summary",
    )
    def summary(self, request, *args, **kwargs):
        user = request.user
        try:
            wallet = user.credit_wallet
        except CreditWallet.DoesNotExist:
            return Response(
                {
                    "status": "inactive",
                    "message": "We couldn't find your credit balance. Contact support if this keeps happening.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        context = resolve_user_billing_context(user)

        if context.source == SOURCE_INDIVIDUAL:
            if context.user_subscription is None:
                raise ValueError(
                    "UserBillingContext with source=SOURCE_INDIVIDUAL must "
                    "have user_subscription set."
                )
            start = context.user_subscription.billing_cycle_start
            end = context.user_subscription.billing_cycle_end
        elif context.source == SOURCE_LICENSE_TEACHER:
            if context.allocation is None or context.license_subscription is None:
                raise ValueError(
                    "UserBillingContext with source=SOURCE_LICENSE_TEACHER "
                    "must have allocation and license_subscription set."
                )
            # A teacher's OWN credit-refresh cycle governs when THEIR
            # usage window resets — not the license's multi-month/year
            # contract window. Falls back to the license's billing_cycle_
            # end defensively if next_credit_grant_at is somehow unset.
            license_sub = context.license_subscription
            start = license_sub.billing_cycle_start
            end = (
                context.allocation.next_credit_grant_at or license_sub.billing_cycle_end
            )
        elif context.source == SOURCE_LICENSE_ADMIN:
            if context.license_subscription is None:
                raise ValueError(
                    "UserBillingContext with source=SOURCE_LICENSE_ADMIN "
                    "must have license_subscription set."
                )
            start = context.license_subscription.billing_cycle_start
            end = context.license_subscription.billing_cycle_end
        else:
            return Response(
                {
                    "status": "inactive",
                    "message": "You don't have a subscription yet. Choose a plan to get started.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Refunded charges are credits given back, not used (owner 2026-12-02).
        logs = CreditUsageLog.objects.filter(
            wallet=wallet, created_at__range=[start, end], is_refunded=False
        )
        total_consumed = logs.aggregate(total=Sum("amount"))["total"] or 0

        by_feature = logs.values("feature").annotate(total=Sum("amount"))
        feature_map = {item["feature"]: item["total"] for item in by_feature}

        by_bucket_type = logs.values("bucket__bucket_type").annotate(
            total=Sum("amount")
        )
        bucket_type_map = {
            item["bucket__bucket_type"]: item["total"] for item in by_bucket_type
        }

        data = {
            "billing_cycle_start": start,
            "billing_cycle_end": end,
            "total_consumed": total_consumed,
            "consumed_by_feature": feature_map,
            "consumed_by_bucket_type": bucket_type_map,
        }

        serializer = UsageSummarySerializer(data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Get credit ledger",
        description="Get credit ledger for the user.",
        responses={
            200: OpenApiResponse(response=CreditLedgerSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-ledger",
        url_path="credits/ledger",
    )
    def credit_ledger(self, request, *args, **kwargs):
        queryset = CreditLedger.objects.filter(user_id=request.user.id).order_by(
            "-created_at"
        )

        serializer = CreditLedgerSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Get credit usage logs",
        description="Get credit usage logs for the user.",
        responses={
            200: OpenApiResponse(response=CreditUsageLogSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-usage-logs",
        url_path="credits/usage-logs",
    )
    def credit_usage_logs(self, request, *args, **kwargs):
        user = request.user
        wallet = user.credit_wallet
        logs = wallet.credit_usage_logs.all()
        serializer = CreditUsageLogSerializer(logs, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Credit bucket usage",
        description="Get credit bucket usage for the user.",
        responses={
            200: OpenApiResponse(response=CreditBucketSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-buckets",
        url_path="credits/buckets",
    )
    def credit_bucket(self, request, *args, **kwargs):
        queryset = CreditBucket.objects.filter(wallet__user=request.user).order_by(
            "expires_at", "-created_at"
        )
        serializer = CreditBucketSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Get credit overage status",
        description="Get credit overage status for the user.",
        responses={
            200: OpenApiResponse(response=OverageStatusSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-overage-status",
        url_path="credits/overage",
    )
    def credit_overage_status(self, request, *args, **kwargs):
        wallet = request.user.credit_wallet
        serializer = OverageStatusSerializer(wallet)

        return Response(serializer.data)

    @extend_schema(
        tags=["Subscription"],
        summary="Get credit carry-over history",
        description="Get credit carry-over history for the user.",
        responses={
            200: OpenApiResponse(response=CarryOverHistorySerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_name="credit-carry-over-history",
        url_path="credits/carry-over",
    )
    def carry_over_history(self, request, *args, **kwargs):
        queryset = CreditBucket.objects.filter(
            wallet__user=request.user, bucket_type=CreditBucketType.CARRY_OVER
        ).order_by("-created_at")

        serializer = CarryOverHistorySerializer(queryset, many=True)
        return Response(serializer.data)


ACQUISITION_GROWTH_DESCRIPTION = """\
User Acquisition & Paid Growth (owner, 2026-12-16): one row per UTC day of
the period, oldest first, every day present (a day with none is 0), and the
totals of the period and of the same-length period just before it.

**range**: `7d`, `30d`, `60d` (default) or `90d` are that many UTC days ending
today. `6m` and `12m` run from the day after the same date 6 or 12 calendar
months ago through today (on 16 Dec, `6m` is 17 Jun to 16 Dec). Any other
value is a 400.

**new_registered_users**: teachers who signed up themselves, counted on the
UTC day their email was verified (a Google sign-up: the day it activated).
Not counted: students, school admins and teachers invited by a school
license (even after they verify by resetting their password, or later buy a
plan). A teacher counts as self-signed when their earliest subscription is
the individual sign-up plan made with the account; a sign-up whose free
trial could not be started has none and is not counted. Complete for every
day.

**new_paying_users**: users who paid for the first time that day: the
earliest start of a Stripe-billed individual plan (the "paying" of the
conversion numbers), so each user once, ever. First payments are exact only
from `paying_history_from`: a day that begins before it has
`new_paying_users: null` (no data), not 0.

**totals**: `current` and `previous` (the same number of days just before
`start_date`) and `percent_change` = (current - previous) / previous * 100,
2 decimals. `percent_change` is null when `previous` is 0. A total that
covers a no-data day is null, and so is its percent.
"""

ACQUISITION_GROWTH_EXAMPLE = {
    "range": "7d",
    "start_date": "2026-12-10",
    "end_date": "2026-12-16",
    "days": 7,
    "previous_start_date": "2026-12-03",
    "previous_end_date": "2026-12-09",
    "paying_history_from": "2026-11-25T09:14:02Z",
    "series": [
        {"date": "2026-12-10", "new_registered_users": 3, "new_paying_users": 1},
        {"date": "2026-12-11", "new_registered_users": 0, "new_paying_users": 0},
        {"date": "2026-12-12", "new_registered_users": 2, "new_paying_users": 0},
        {"date": "2026-12-13", "new_registered_users": 1, "new_paying_users": 0},
        {"date": "2026-12-14", "new_registered_users": 4, "new_paying_users": 2},
        {"date": "2026-12-15", "new_registered_users": 2, "new_paying_users": 0},
        {"date": "2026-12-16", "new_registered_users": 0, "new_paying_users": 0},
    ],
    "totals": {
        "new_registered_users": {"current": 12, "previous": 8, "percent_change": 50.0},
        "new_paying_users": {"current": 3, "previous": 0, "percent_change": None},
    },
}


CREDIT_USAGE_DESCRIPTION = """\
Daily AI credit usage (owner, 2026-12-17): one row per UTC day of the period,
oldest first, every day present (a day with no usage is 0), and the totals of
the period and of the same-length period just before it. On the page this one
chart replaces Week over Week Usage and Daily Credit Burn; their feeds
(`weekly-credit-trends`, `daily-credit-consumption`) are unchanged.

**range**: `7d`, `30d`, `60d` (default) or `90d` are that many UTC days ending
today. `6m` and `12m` run from the day after the same date 6 or 12 calendar
months ago through today (on 17 Dec, `6m` is 18 Jun to 17 Dec). Any other
value is a 400.

**Who**: ALL teachers on the platform, not only the beta cohort. Refunded
charges are left out. School admins' charges (school analytics such as the
weekly school summary) are NOT included, nor are students' or super admins'.

**credits**: AI credits, rounded half up. Each day is rounded on its own, and
each total from the unrounded sum, so a total can differ by 1 or so from the
sum of its days.

**totals**: `current`, `previous` and `percent_change` = (current - previous)
/ previous * 100 on the unrounded amounts, 2 decimals. `percent_change` is
null when `previous` is 0 (usage records begin 26 Mar 2026, so a previous
period before that is 0).
"""

CREDIT_USAGE_EXAMPLE = {
    "range": "7d",
    "start_date": "2026-12-11",
    "end_date": "2026-12-17",
    "days": 7,
    "previous_start_date": "2026-12-04",
    "previous_end_date": "2026-12-10",
    "series": [
        {"date": "2026-12-11", "credits": 412},
        {"date": "2026-12-12", "credits": 96},
        {"date": "2026-12-13", "credits": 0},
        {"date": "2026-12-14", "credits": 538},
        {"date": "2026-12-15", "credits": 640},
        {"date": "2026-12-16", "credits": 377},
        {"date": "2026-12-17", "credits": 121},
    ],
    "totals": {"current": 2184, "previous": 1820, "percent_change": 20.0},
}


QUEUE_PRESSURE_DESCRIPTION = """\
AI Processing Load & Queue Pressure (owner, 2026-12-17): how many AI tasks
(grading, uploads, feedback, summaries, lesson creation) are running and
waiting right now, and for each bucket of the window (a UTC hour, day, week
or month) the most that were running and waiting at the same moment (the
peak, not a snapshot).

**window**: `24h` (default) is the 24 UTC hours ending with the current one,
`7d` the 168 hours ending with the current one, `30d`, `60d` and `90d` the
30, 60 or 90 UTC days ending today (daily buckets), `6m` the 26 weeks ending
with the current one (a week starts Monday 00:00 UTC; `bucket` is `week`),
`12m` the 12 calendar months ending with the current one (UTC; `bucket` is
`month`). Oldest first, every bucket present (0 when none); the last bucket
is still running. Any other value is a 400.

**feature**: optional; one of the keys in `features` counts that feature's
tasks only. Any other value is a 400.

**Waiting** (queued): from the moment a task was made until it started (or
ended without starting). A task retried by hand waits from its retry; once it
has started, that wait is no longer counted. **Running** (processing): from
its start until it ended.

A task waiting more than 24 hours, or running more than 2 hours, is stale: it
stops counting at that point, in the series and in the header numbers. A task
that ended with no end time recorded ends when it was last written.

`currently_processing` and `currently_queued` are the tasks running and
waiting at `as_of`.
"""

QUEUE_PRESSURE_EXAMPLE = {
    "window": "24h",
    "bucket": "hour",
    "start": "2026-12-16T13:00:00Z",
    "end": "2026-12-17T13:00:00Z",
    "as_of": "2026-12-17T12:30:00Z",
    "filters": {"feature": None},
    "currently_processing": 3,
    "currently_queued": 12,
    "series": [
        {"start": "2026-12-16T13:00:00Z", "peak_queued": 4, "peak_processing": 2},
        {"start": "2026-12-16T14:00:00Z", "peak_queued": 0, "peak_processing": 0},
        {"start": "2026-12-17T12:00:00Z", "peak_queued": 15, "peak_processing": 3},
    ],
    "features": [
        {"key": key, "label": feature.label}
        for key, feature in queue_numbers.FEATURES.items()
    ],
}


TIMING_CARDS_DESCRIPTION = """\
Timing & Load headline cards (owner, 2026-12-17): four numbers for the top of
the page, over a window of `queue-pressure` (its `window` and `feature`
values, the same 400s). Here **window** defaults to `60d`, the 60 UTC days
ending today (the chart's default stays `24h`). The cards cover the window's
whole span, `start` to `end`: for `6m` the 26 weeks, for `12m` the 12
calendar months. A card with no jobs has null numbers and a count of 0.

- **grading_turnaround**: grading jobs that succeeded in the window, from
  the request to the result. Always grading: `feature` does not change it.
- **queue_wait**: AI jobs that started in the window, from the request to the
  start. Follows `feature`.
- **success_rate**: AI jobs that ended in the window and succeeded or failed,
  each counted once by how it ended. Cancelled jobs and files refused for
  credits (parked, or stopped mid-batch) are left out. Follows `feature`.
- **api_response_time**: API requests (under `/api/`) timed in the hours of
  the window, in milliseconds: `p50_ms`, `p95_ms` (estimated within fixed time
  buckets; 30 s or more shows 30000) and `count`. Not timed: health checks,
  the API docs, Stripe webhooks, CORS preflights, file and streaming
  downloads. Each hour is kept 366 days (hours timed before that keep went
  live were kept 60 days). `measured_since` is where the numbers start: when timing
  began or, when later, the oldest hour still kept. After the window's
  start, the numbers cover only part of the window. Every field is null when
  no request was timed.

Times are seconds with 1 decimal. `p95_seconds` is a real job's time: 95% of
the jobs took that long or less. A job retried by hand is left out of both
times (once it has run, the start of its wait isn't known); its result still
counts in `success_rate`.
"""

TIMING_CARDS_EXAMPLE = {
    "window": "60d",
    "start": "2026-10-19T00:00:00Z",
    "end": "2026-12-18T00:00:00Z",
    "as_of": "2026-12-17T12:30:00Z",
    "filters": {"feature": None},
    "cards": {
        "grading_turnaround": {"p50_seconds": 42.0, "p95_seconds": 310.5, "count": 128},
        "queue_wait": {"p50_seconds": 1.2, "p95_seconds": 48.0, "count": 402},
        "success_rate": {"percent": 97.25, "success_count": 389, "failure_count": 11},
        "api_response_time": {
            "p50_ms": 84.6,
            "p95_ms": 412.5,
            "count": 18342,
            "measured_since": "2026-12-17T09:12:44Z",
        },
    },
}


PEAK_USAGE_DESCRIPTION = """\
Peak usage (owner, 2026-12-17): for each UTC hour of the day, 0 to 23 (all
24 rows, 0 when none), over a window of UTC days ending today, for ALL
teachers on the platform (not only the beta cohort). Hours are UTC.

**range**: as acquisition-growth: `7d`, `30d`, `60d` (default) or `90d` UTC
days ending today; `6m` and `12m` from the day after the same date 6 or 12
calendar months ago through today. Any other value is a 400.

Each row has the totals over the window and their per-day averages (the
total divided by `days`, 2 decimals):

- **total_credits** / **avg_credits_per_day**: AI credits used in that hour
  (refunded usage left out).
- **unique_active_users**: distinct teachers who used the app in that hour on
  any day of the window. **avg_active_users_per_day**: each day's distinct
  teachers in that hour, summed, divided by `days`.
- **ai_jobs** / **avg_ai_jobs_per_day**: AI jobs started in that hour: one
  per non-refunded AI charge (a charge spread over two credit buckets is one
  job).

Usage up to now only; the window includes today. `peak-usage-hours` (beta
cohort, all time) is a different feed and is unchanged.
"""

PEAK_USAGE_EXAMPLE = {
    "range": "7d",
    "start_date": "2026-12-11",
    "end_date": "2026-12-17",
    "days": 7,
    "hours": [
        {
            "hour_24h": 0,
            "total_credits": 0,
            "avg_credits_per_day": 0.0,
            "unique_active_users": 0,
            "avg_active_users_per_day": 0.0,
            "ai_jobs": 0,
            "avg_ai_jobs_per_day": 0.0,
        },
        {
            "hour_24h": 14,
            "total_credits": 84,
            "avg_credits_per_day": 12.0,
            "unique_active_users": 9,
            "avg_active_users_per_day": 3.43,
            "ai_jobs": 21,
            "avg_ai_jobs_per_day": 3.0,
        },
    ],
}


FEATURE_ADOPTION_DESCRIPTION = """\
Feature adoption over a window of UTC days, for ALL teachers on the platform
(school admins, super admins and students are left out). Default window: the
60 days ending today. `plan` narrows every number to teachers whose CURRENT
plan is that one. Only AI features count: one bar per AI feature, every time.

- **Active teacher**: had access at the end of the window (a paid plan, a
  running trial or a school license; a BETA plan is not access) AND, in the
  window, signed in or used the app. A window that starts before the first
  activity record counts every teacher with access.
- **Plan at the end of the window**: the current plan when the window ends
  today. For a past end date, individual plans and trials are rebuilt from
  their history and school licenses use the current allocation.
- `cards.ai_usage_rate`: of the active teachers, the share who used at least
  one AI feature.
- `cards.ai_actions`: every AI action (charge) in the window, refunds left
  out, automatic ones (weekly course summaries, summary refreshes) included.
  A charge split over two credit buckets is one action.
- `cards.top_feature`: the feature used by the most active teachers; ties are
  listed in `tied_with`.
- `cards.avg_features_per_teacher`: distinct AI features per active teacher
  who used at least one.
- `feature_mix`: credit shares and average AI credits per action by group,
  every teacher's actions in the window.
- `feature_adoption`: per AI feature, active teachers eligible for it (a
  plan-gated feature needs a plan that includes it) and how many of them used
  it. `percent` is null when no teacher is eligible.

`feature-usage-mix` is unchanged (lifetime, beta-program teachers).
"""

FEATURE_ADOPTION_EXAMPLE = {
    "window": {"start_date": "2026-10-18", "end_date": "2026-12-16", "days": 60},
    "filters": {"plan": None},
    "active_teachers": 10,
    "cards": {
        "ai_usage_rate": {
            "percent": 70.0,
            "teachers_using_ai": 7,
            "active_teachers": 10,
        },
        "ai_actions": {"total": 1425},
        "top_feature": {
            "feature": "Grading Assignment",
            "label": "Grading",
            "teachers": 7,
            "tied_with": [],
        },
        "avg_features_per_teacher": {"average": 4.29, "teachers_using_ai": 7},
    },
    "feature_mix": {
        "grading_percent": 61.2,
        "creation_percent": 9.1,
        "feedback_percent": 6.4,
        "other_percent": 23.3,
        "avg_credits_grading": 2.5,
        "avg_credits_creation": 3.1,
        "avg_credits_feedback": 0.4,
        "avg_credits_other": 1.2,
        "primary_driver": "GRADING",
    },
    "feature_adoption": [
        {
            "feature": "Grading Assignment",
            "label": "Grading",
            "plan_gated": False,
            "teachers_used": 7,
            "eligible_teachers": 10,
            "percent": 70.0,
            "actions": 398,
        }
    ],
}


class BetaAnaylicChartViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsSuperAdmin]

    def get_queryset(self):
        return get_teacher_beta_profiles()

    def get_cohort_usage_logs(self):
        # Refunded charges are credits given back, not used (owner 2026-12-02).
        return CreditUsageLog.objects.filter(
            wallet__user_id__in=self.get_queryset().values("user_id"),
            is_refunded=False,
        )

    @extend_schema(exclude=True)
    def retrieve(self, request, *args, **kwargs):
        raise NotImplementedError("Should not be called")

    @extend_schema(exclude=True)
    def list(self, request, *args, **kwargs):
        raise NotImplementedError("Should not be called")

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Daily credit consumption",
        description="Get daily credit consumption for the beta program, in AI credits.",
        responses={
            200: OpenApiResponse(response=DailyTimeSeriesSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="daily-credit-consumption",
        url_name="daily-credit-consumption",
    )
    def daily_credit_consumption(self, request, *args, **kwargs):
        # 4. Daily Time Series (Last 60 Days)
        sixty_days_ago = timezone.now().date() - timedelta(days=60)
        raw_usage = (
            self.get_cohort_usage_logs()
            .filter(created_at__date__gte=sixty_days_ago)
            .annotate(day=TruncDay("created_at"))
            .values("day")
            .annotate(total=Sum("amount"))
            .order_by("day")
        )
        usage_dict = {d["day"].date(): d["total"] for d in raw_usage}

        daily_time_series = []
        for i in range(61):
            target_date = sixty_days_ago + timedelta(days=i)
            daily_time_series.append(
                {
                    "date": target_date,
                    "credits": display_credits(usage_dict.get(target_date, 0)),
                }
            )

        serializer = DailyTimeSeriesSerializer(daily_time_series, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Weekly credit trends",
        description="Get weekly credit trends for the beta program: the last 12 "
        "weeks up to the current week, oldest first, in AI credits. A week with "
        "no usage shows 0.",
        responses={
            200: OpenApiResponse(response=WeeklyGrowthSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="weekly-credit-trends",
        url_name="weekly-credit-trends",
    )
    def weekly_credit_trends(self, request, *args, **kwargs):
        # Always 12 calendar weeks in a row (owner, 2026-11-27): the current
        # week (from Monday 00:00 UTC, as TruncWeek) and the 11 before it,
        # oldest first; a week with no usage is 0. Only usage up to now:
        # future-dated rows are left out.
        now = timezone.now()
        today = now.astimezone(dt_timezone.utc).date()
        current_week = today - timedelta(days=today.weekday())
        weeks = [current_week - timedelta(weeks=n) for n in range(11, -1, -1)]
        first_week_start = datetime.combine(
            weeks[0], datetime.min.time(), tzinfo=dt_timezone.utc
        )

        weekly_usage = (
            self.get_cohort_usage_logs()
            .filter(created_at__gte=first_week_start, created_at__lte=now)
            .annotate(week=TruncWeek("created_at", tzinfo=dt_timezone.utc))
            .values("week")
            .annotate(total=Sum("amount"))
        )
        usage_by_week = {w["week"].date(): w["total"] for w in weekly_usage}

        weekly_growth = [
            {
                "week_start": week,
                "total_credits": display_credits(usage_by_week.get(week, 0)),
            }
            for week in weeks
        ]

        serializer = WeeklyGrowthSerializer(weekly_growth, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Peak usage hours",
        description="Get peak usage hours for the beta program, counting usage "
        "up to now, in AI credits.",
        responses={
            200: OpenApiResponse(response=PeakUsageHourSerializer),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="peak-usage-hours",
        url_name="peak-usage-hours",
    )
    def peak_usage_hours(self, request, *args, **kwargs):
        # Only usage up to now: future-dated rows do not add to an hour.
        hourly_distribution = (
            self.get_cohort_usage_logs()
            .filter(created_at__lte=timezone.now())
            .annotate(hour=ExtractHour("created_at"))
            .values("hour")
            .annotate(total=Sum("amount"))
            .order_by("hour")
        )

        peak_usage = [
            {"hour_24h": h["hour"], "total_credits": display_credits(h["total"])}
            for h in hourly_distribution
        ]

        serializer = PeakUsageHourSerializer(peak_usage, many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="AI credits per submission",
        description="Get the average AI credits per submission, per day, for the "
        "beta program.",
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="daily-credit-consumption-grouping",
        url_name="daily-credit-consumption-grouping",
    )
    def daily_credit_consumption_grouping(self, request, *args, **kwargs):
        # Time series stats showing the average AI credits consumed daily per AI action for each feature
        # Three lines: Grading, Feedback, Assignment Creation

        sixty_days_ago = timezone.now().date() - timedelta(days=60)

        grading_cats = ["Grading Assignment"]
        feedback_cats = ["Formatted Grade", "Student Summary"]
        creation_cats = [
            "Assignment Extraction",
            "Assignment Generation",
            "Lesson Generation",
        ]

        category_trends = (
            self.get_cohort_usage_logs()
            .filter(created_at__date__gte=sixty_days_ago)
            .annotate(
                day=TruncDay("created_at"),
                category=Case(
                    When(feature__in=grading_cats, then=Value("grading")),
                    When(feature__in=feedback_cats, then=Value("feedback")),
                    When(feature__in=creation_cats, then=Value("creation")),
                    default=Value("other"),
                ),
            )
            .filter(category__in=["grading", "feedback", "creation"])
            .values("day", "category")
            .annotate(avg_tokens=Avg("amount"))
            .order_by("day")
        )

        trends_map = {}
        for item in category_trends:
            date = item["day"].date()
            cat = item["category"]
            avg = item["avg_tokens"]
            if date not in trends_map:
                trends_map[date] = {"grading": 0, "feedback": 0, "creation": 0}
            trends_map[date][cat] = avg

        consumption_series = []
        for i in range(61):
            target_date = sixty_days_ago + timedelta(days=i)
            day_data = trends_map.get(
                target_date, {"grading": 0, "feedback": 0, "creation": 0}
            )
            consumption_series.append(
                {
                    "date": target_date,
                    "avg_tokens_grading": display_credits(
                        day_data["grading"], AVERAGE_PLACES
                    ),
                    "avg_tokens_feedback": display_credits(
                        day_data["feedback"], AVERAGE_PLACES
                    ),
                    "avg_tokens_creation": display_credits(
                        day_data["creation"], AVERAGE_PLACES
                    ),
                }
            )

        serializer = FeatureConsumptionTimeSeriesSerializer(
            consumption_series, many=True
        )
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Feature mix across group",
        description="Analyzes the proportional split of AI credit spend across five user tiers (quintiles). "
        "Each group represents 20% of the user base, ranked by total consumption. "
        "Used for identifying behavioral differences between light and power users.",
        responses={200: UsageQuintileResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="feature-mix-across-groups",
        url_name="feature-mix-across-groups",
    )
    def feature_mix_across_groups(self, request, *args, **kwargs):
        profiles = self.get_queryset().order_by("total_credits_used")
        total_count = profiles.count()

        if total_count == 0:
            return Response({"quintiles": []})

        quintile_size = max(1, total_count // 5)
        quintiles_data = []

        grading_cats = ["Grading Assignment"]
        feedback_cats = ["Formatted Grade", "Student Summary"]
        creation_cats = [
            "Assignment Extraction",
            "Assignment Generation",
            "Lesson Generation",
        ]

        for i in range(5):
            start_idx = i * quintile_size
            # The last quintile takes any remainders
            if i == 4:
                group_profiles = profiles[start_idx:]
            else:
                group_profiles = profiles[start_idx : start_idx + quintile_size]

            user_ids = group_profiles.values_list("user_id", flat=True)
            user_count = group_profiles.count()

            # Aggregate spend for this group
            group_usage = CreditUsageLog.objects.filter(
                wallet__user_id__in=user_ids, is_refunded=False
            ).aggregate(
                grading=Sum("amount", filter=Q(feature__in=grading_cats)),
                feedback=Sum("amount", filter=Q(feature__in=feedback_cats)),
                creation=Sum("amount", filter=Q(feature__in=creation_cats)),
                total=Sum("amount"),
            )

            total_spend = group_usage["total"] or 1
            grading_sum = group_usage["grading"] or 0
            feedback_sum = group_usage["feedback"] or 0
            creation_sum = group_usage["creation"] or 0
            other_sum = max(0, total_spend - grading_sum - feedback_sum - creation_sum)

            quintiles_data.append(
                {
                    "group_label": f"Group {i + 1}",
                    "user_count": user_count,
                    "user_ids": list(user_ids),
                    "grading_percent": round((grading_sum / total_spend) * 100, 2),
                    "feedback_percent": round((feedback_sum / total_spend) * 100, 2),
                    "creation_percent": round((creation_sum / total_spend) * 100, 2),
                    "other_percent": round((other_sum / total_spend) * 100, 2),
                }
            )

        serializer = UsageQuintileResponseSerializer({"quintiles": quintiles_data})
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Conversion intent distribution",
        description="Categorizes users by the number of conversion signals they meet (0-2). "
        "Signals: High Consumption (at least 60% of their credits used) and Recent "
        "Activity (active in the last 7 days).",
        responses={200: IntentSignalResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="intent-signal-distribution",
        url_name="intent-signal-distribution",
    )
    def intent_signal_distribution(self, request, *args, **kwargs):
        # The rules live in billing.intent_signals (brief 4); the loop keeps
        # the user_ids order the chart has always had.
        profiles = signal_rules.annotate_signals(
            self.get_queryset(), signal_rules.request_now(request)
        )

        import typing

        # One bucket per signal count, 0 to 2 (Step 2, SM ruling 2026-11-25:
        # 0 is shown too).
        distribution: typing.Dict[int, typing.Dict[str, typing.Any]] = {
            count: {"user_count": 0, "user_ids": []}
            for count in signal_rules.SIGNAL_COUNTS
        }

        for profile in profiles:
            signals = profile.signal_count

            if signals in distribution:
                distribution[signals]["user_count"] += 1
                distribution[signals]["user_ids"].append(profile.user_id)

        data = [
            {
                "signal_count": count,
                "user_count": info["user_count"],
                "user_ids": info["user_ids"],
            }
            for count, info in distribution.items()
        ]

        serializer = IntentSignalResponseSerializer({"distribution": data})
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Monthly churn",
        description="Churn for each of the last 12 calendar months (UTC), oldest "
        "first, for all individual teachers (not only the beta cohort): of the "
        "teachers paying (active, Stripe-billed individual plan) at the start of "
        "the month, the share not paying at its end because their paid "
        "subscription ended. A switch to another paid plan is not lost. The "
        "current month is partial (to now). Months that begin before subscription "
        "start and end times were recorded exactly have no_data true and null "
        "figures.",
        responses={200: ChurnMonthlyResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="churn-monthly",
        url_name="churn-monthly",
    )
    def churn_monthly(self, request, *args, **kwargs):
        months = conversion_numbers.monthly_churn(signal_rules.request_now(request))
        serializer = ChurnMonthlyResponseSerializer({"months": months})
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Credit usage distribution",
        description="Histogram showing how many users fall into each 10% bracket of their credit allocation.",
        responses={200: CreditUsageDistributionResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="credit-usage-distribution",
        url_name="credit-usage-distribution",
    )
    def credit_usage_distribution(self, request, *args, **kwargs):
        profiles = self.get_queryset()

        import typing

        # Initialize buckets
        buckets: typing.Dict[str, typing.Dict[str, typing.Any]] = {
            f"{i}-{i + 10}%": {"user_count": 0, "user_ids": []}
            for i in range(0, 100, 10)
        }

        for profile in profiles:
            initial = profile.initial_beta_credits or 1
            used = profile.total_credits_used or 0
            percentage = (used / initial) * 100

            # Determine bucket (0-9, 10-19, ..., 90-100+)
            bucket_idx = min(int(percentage // 10) * 10, 90)
            bucket_key = f"{bucket_idx}-{bucket_idx + 10}%"

            if bucket_key in buckets:
                buckets[bucket_key]["user_count"] += 1
                buckets[bucket_key]["user_ids"].append(profile.user_id)

        data = [
            {
                "bucket": key,
                "user_count": val["user_count"],
                "user_ids": val["user_ids"],
            }
            for key, val in buckets.items()
        ]

        serializer = CreditUsageDistributionResponseSerializer({"distribution": data})
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Feature Usage Mixture",
        description="Lifetime figures for the beta-program teachers, unchanged. "
        "For a date window over all teachers, with adoption per feature, use "
        "beta-chart/feature-adoption/.",
        responses={200: BetaFeatureMixSerializer},
    )
    @action(detail=False, methods=["GET"], url_path="feature-usage-mix")
    def feature_usage_mix(self, request, *args, **kwargs):
        """
        Analyses how teachers are allocating their credit budget.
        Used to determine which features are 'Core' vs 'Secondary'.
        """

        # 1. Define categories
        grading_cats = ["Grading Assignment"]
        feedback_cats = ["Formatted Grade", "Student Summary"]
        creation_cats = [
            "Assignment Extraction",
            "Assignment Generation",
            "Lesson Generation",
        ]

        # 2. The cohort's totals, one row per profile, and the event counts
        # from the cohort's usage logs in a query of their own. They used to
        # be one aggregate over a join with the logs, which repeated each
        # profile once per log row and inflated every sum (SM ruling,
        # 2026-11-25); the shares were right only because the same factor
        # scaled both sides.
        mix_stats = self.get_queryset().aggregate(
            total_spent=Sum("total_credits_used"),
            total_grading=Sum("credits_used_grading"),
            total_creation=Sum("credits_used_creation"),
            total_feedback=Sum("credits_used_feedback"),
            total_views=Sum("analytics_view_count"),
        )
        mix_stats.update(
            self.get_cohort_usage_logs().aggregate(
                grading_events=Count("id", filter=Q(feature__in=grading_cats)),
                creation_events=Count("id", filter=Q(feature__in=creation_cats)),
                feedback_events=Count("id", filter=Q(feature__in=feedback_cats)),
                other_events=Count(
                    "id",
                    filter=~Q(feature__in=grading_cats + feedback_cats + creation_cats),
                ),
            )
        )

        total_spent = mix_stats["total_spent"] or 1
        total_grading = mix_stats["total_grading"] or 0
        total_creation = mix_stats["total_creation"] or 0
        total_feedback = mix_stats["total_feedback"] or 0
        total_other = max(
            0, total_spent - total_grading - total_creation - total_feedback
        )

        data = {
            "grading_percent": round((total_grading / total_spent) * 100, 2),
            "creation_percent": round((total_creation / total_spent) * 100, 2),
            "feedback_percent": round((total_feedback / total_spent) * 100, 2),
            "other_percent": round((total_other / total_spent) * 100, 2),
            "avg_tokens_grading": display_credits(
                total_grading / (mix_stats["grading_events"] or 1), AVERAGE_PLACES
            ),
            "avg_tokens_creation": display_credits(
                total_creation / (mix_stats["creation_events"] or 1), AVERAGE_PLACES
            ),
            "avg_tokens_feedback": display_credits(
                total_feedback / (mix_stats["feedback_events"] or 1), AVERAGE_PLACES
            ),
            "avg_tokens_other": display_credits(
                total_other / (mix_stats["other_events"] or 1), AVERAGE_PLACES
            ),
            "total_analytics_views": mix_stats["total_views"] or 0,
            "views_per_user": round(
                (mix_stats["total_views"] or 0) / (self.get_queryset().count() or 1), 1
            ),
            "primary_driver": (
                "GRADING" if total_grading > total_creation else "CREATION"
            ),
        }

        serializer = BetaFeatureMixSerializer(data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Feature adoption",
        description=FEATURE_ADOPTION_DESCRIPTION,
        parameters=[FeatureAdoptionQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=FeatureAdoptionResponseSerializer,
                examples=[
                    OpenApiExample(
                        "Last 60 days",
                        value=FEATURE_ADOPTION_EXAMPLE,
                        response_only=True,
                    )
                ],
            ),
            400: OpenApiResponse(
                description="A bad query value: one field error per parameter.",
                examples=[
                    OpenApiExample(
                        "End date in the future",
                        value={
                            "success": False,
                            "message": "end_date can't be after today (UTC).",
                            "error": {
                                "field_errors": {
                                    "end_date": ["end_date can't be after today (UTC)."]
                                }
                            },
                        },
                        response_only=True,
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="feature-adoption",
        url_name="feature-adoption",
    )
    def feature_adoption(self, request, *args, **kwargs):
        query = FeatureAdoptionQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        body = adoption_numbers.adoption(
            query.validated_data["window"], query.validated_data.get("plan")
        )
        return Response(FeatureAdoptionResponseSerializer(body).data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="User acquisition & paid growth",
        description=ACQUISITION_GROWTH_DESCRIPTION,
        parameters=[AcquisitionGrowthQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=AcquisitionGrowthResponseSerializer,
                examples=[
                    OpenApiExample(
                        "Last 7 days",
                        value=ACQUISITION_GROWTH_EXAMPLE,
                        response_only=True,
                    )
                ],
            ),
            400: OpenApiResponse(
                description="A range that isn't one of the six values.",
                examples=[
                    OpenApiExample(
                        "Unknown range",
                        value={
                            "success": False,
                            "message": RANGE_MESSAGE,
                            "error": {"field_errors": {"range": [RANGE_CHOICES_TEXT]}},
                        },
                        response_only=True,
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="acquisition-growth",
        url_name="acquisition-growth",
    )
    def acquisition_growth(self, request, *args, **kwargs):
        query = AcquisitionGrowthQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        body = growth_numbers.growth(query.validated_data["range"])
        return Response(AcquisitionGrowthResponseSerializer(body).data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Daily AI credit usage",
        description=CREDIT_USAGE_DESCRIPTION,
        parameters=[CreditUsageQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=CreditUsageResponseSerializer,
                examples=[
                    OpenApiExample(
                        "Last 7 days",
                        value=CREDIT_USAGE_EXAMPLE,
                        response_only=True,
                    )
                ],
            ),
            400: OpenApiResponse(
                description="A range that isn't one of the six values.",
                examples=[
                    OpenApiExample(
                        "Unknown range",
                        value={
                            "success": False,
                            "message": RANGE_MESSAGE,
                            "error": {"field_errors": {"range": [RANGE_CHOICES_TEXT]}},
                        },
                        response_only=True,
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="credit-usage",
        url_name="credit-usage",
    )
    def credit_usage(self, request, *args, **kwargs):
        query = CreditUsageQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        body = usage_numbers.usage(query.validated_data["range"])
        return Response(CreditUsageResponseSerializer(body).data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="AI processing load & queue pressure",
        description=QUEUE_PRESSURE_DESCRIPTION,
        parameters=[QueuePressureQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=QueuePressureResponseSerializer,
                examples=[
                    OpenApiExample(
                        "Last 24 hours (series shortened)",
                        value=QUEUE_PRESSURE_EXAMPLE,
                        response_only=True,
                    )
                ],
            ),
            400: OpenApiResponse(
                description="A window or feature that isn't one of its values.",
                examples=[
                    OpenApiExample(
                        "Unknown window",
                        value={
                            "success": False,
                            "message": WINDOW_MESSAGE,
                            "error": {
                                "field_errors": {"window": [WINDOW_CHOICES_TEXT]}
                            },
                        },
                        response_only=True,
                    ),
                    OpenApiExample(
                        "Unknown feature",
                        value={
                            "success": False,
                            "message": FEATURE_MESSAGE,
                            "error": {
                                "field_errors": {"feature": [FEATURE_CHOICES_TEXT]}
                            },
                        },
                        response_only=True,
                    ),
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="queue-pressure",
        url_name="queue-pressure",
    )
    def queue_pressure(self, request, *args, **kwargs):
        query = QueuePressureQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        body = queue_numbers.pressure(
            query.validated_data["window"], query.validated_data.get("feature")
        )
        return Response(QueuePressureResponseSerializer(body).data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Timing & load headline cards",
        description=TIMING_CARDS_DESCRIPTION,
        parameters=[TimingCardsQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=TimingCardsResponseSerializer,
                examples=[
                    OpenApiExample(
                        "Last 24 hours", value=TIMING_CARDS_EXAMPLE, response_only=True
                    )
                ],
            ),
            400: OpenApiResponse(
                description="A window or feature that isn't one of its values.",
                examples=[
                    OpenApiExample(
                        "Unknown window",
                        value={
                            "success": False,
                            "message": WINDOW_MESSAGE,
                            "error": {
                                "field_errors": {"window": [WINDOW_CHOICES_TEXT]}
                            },
                        },
                        response_only=True,
                    ),
                    OpenApiExample(
                        "Unknown feature",
                        value={
                            "success": False,
                            "message": FEATURE_MESSAGE,
                            "error": {
                                "field_errors": {"feature": [FEATURE_CHOICES_TEXT]}
                            },
                        },
                        response_only=True,
                    ),
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="timing-cards",
        url_name="timing-cards",
    )
    def timing_cards(self, request, *args, **kwargs):
        query = TimingCardsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        body = timing_numbers.cards(
            query.validated_data["window"], query.validated_data.get("feature")
        )
        return Response(TimingCardsResponseSerializer(body).data)

    @extend_schema(
        tags=["Beta Analytics Charts"],
        summary="Peak usage by hour (all teachers)",
        description=PEAK_USAGE_DESCRIPTION,
        parameters=[PeakUsageQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=PeakUsageResponseSerializer,
                examples=[
                    OpenApiExample(
                        "Last 7 days (2 of the 24 rows shown)",
                        value=PEAK_USAGE_EXAMPLE,
                        response_only=True,
                    )
                ],
            ),
            400: OpenApiResponse(
                description="A range that isn't one of the six values.",
                examples=[
                    OpenApiExample(
                        "Unknown range",
                        value={
                            "success": False,
                            "message": RANGE_MESSAGE,
                            "error": {"field_errors": {"range": [RANGE_CHOICES_TEXT]}},
                        },
                        response_only=True,
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="peak-usage",
        url_name="peak-usage",
    )
    def peak_usage(self, request, *args, **kwargs):
        query = PeakUsageQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        body = peak_numbers.peak_usage(query.validated_data["range"])
        return Response(PeakUsageResponseSerializer(body).data)


class BetaAnalyticViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = BetaProfile.objects.all()
    permission_classes = [IsSuperAdmin]

    @extend_schema(exclude=True)
    def retrieve(self, request, *args, **kwargs):
        raise NotImplementedError("Should not be called")

    @extend_schema(exclude=True)
    def list(self, request, *args, **kwargs):
        raise NotImplementedError("Should not be called")

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Log analytics dashboard view",
        description="Records when a user views or interacts with the analytics dashboard. "
        "This tracking data is used to measure engagement with analytics features "
        "and identify power users for conversion targeting.",
        responses={
            204: OpenApiResponse(
                description="View successfully logged. No content returned."
            ),
        },
    )
    @action(detail=False, methods=["GET"], url_path="log-view")
    def log_view(self, request, *args, **kwargs):
        """
        Endpoint for the frontend to report an when the user is view the
        analytic page or interacting with the dashboards
        """

        AnalyticsService.track_analytics_view(request.user)
        return Response({}, status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Get beta program summary statistics",
        description="Retrieve high-level summary metrics for the entire beta cohort, including "
        "total users, recent activity rates, average credit consumption (in AI "
        "credits), capacity "
        "utilization, and onboarding speed. Cached for 15 minutes to optimize performance. "
        "The conversion page numbers (paying users, new trial sign-ups, the trial "
        "conversion rate and 30-day churn) cover all individual teachers, not only "
        "the beta cohort.",
        responses={
            200: OpenApiResponse(
                response=BetaSummarySerializer,
                description="Beta program summary statistics",
            ),
        },
    )
    @action(detail=False, methods=["GET"], url_path="beta/summary")
    def summary(self, request, *args, **kwargs):
        standard_allocation = 20_000_000
        # The four signal rules (billing.intent_signals). The cohort is every
        # profile, as it always was (DESIGN section 10, backlog).
        signal = signal_rules.flag_q(signal_rules.request_now(request))

        stats = self.get_queryset().aggregate(
            total=Count("id"),
            active_recent=Count("id", filter=signal["active_last_week"]),
            avg_usage=Avg("total_credits_used"),
            hit_cap=Count("id", filter=Q(has_hit_cap=True)),
            avg_days_to_action=Avg("days_to_first_action"),
            high_consumption=Count("id", filter=signal["at_60_percent"]),
        )

        total = stats["total"] or 1
        average_used = stats["avg_usage"] or 0

        unused_credits_percent = max(
            0, ((standard_allocation - average_used) / standard_allocation) * 100
        )

        data = {
            "total_beta_users": total,
            "active_last_7_days_percent": round(
                (stats["active_recent"] / total) * 100, 2
            ),
            "avg_credits_used": display_credits(stats["avg_usage"]),
            "percent_users_at_cap": round((stats["hit_cap"] / total) * 100, 2),
            "avg_days_to_first_action": round(stats["avg_days_to_action"] or 0, 1),
            "credit_used_greater_than_60_percent": round(
                (stats["high_consumption"] / total) * 100, 2
            ),
            "percent_unused_credits": round(unused_credits_percent, 2),
            # Absolute counts
            "credit_used_greater_than_60_count": stats["high_consumption"],
            "active_last_7_days_count": stats["active_recent"],
        }
        # Step 4 (owner, 2026-11-25): all individual teachers, not the cohort.
        now = signal_rules.request_now(request)
        signups, trials, converted, rate = conversion_numbers.trial_numbers(now)
        churn = conversion_numbers.rolling_churn(now)
        data.update(
            {
                "paying_users_count": conversion_numbers.paying_users_count(),
                "conversion_start_date": settings.CONVERSION_START_DATE,
                "new_trial_signups_count": signups,
                "trial_conversion_trials_count": trials,
                "trial_conversion_converted_count": converted,
                "trial_conversion_percent": rate,
                "churn_30d_base_count": churn.base_count,
                "churn_30d_lost_count": churn.lost_count,
                "churn_30d_percent": churn.churn_percent,
            }
        )

        serializer = BetaSummarySerializer(data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Get beta credit usage statistics",
        description="""
            Statistical breakdown of the 20,000 AI credit Beta Cohort (figures in AI credits)

        This endpoint provides comprehensive usage metrics for the beta program, including:
        - Percentiles (p50, p90, p99)
        - Average usage and first action time
        - Credit consumption distribution (per credit bucket)
        - Daily and hourly usage trends

        Used to determine optimal pricing tiers for the August launch.
        """,
        responses={
            200: OpenApiResponse(
                response=BetaCohortStatsSerializer,
                description="Beta credit usage statistics",
            ),
        },
    )
    @action(detail=False, methods=["GET"], url_path="beta/credit-usage-stats")
    def credit_usage_stats(self, request, *args, **kwargs):
        """
        Statistical breakdown of 10 Million / 10k AI Credit Beta Cohort
        Used to determine pricing tiers for the August launch
        """
        usage_values = (
            self.get_queryset()
            .values_list("total_credits_used", flat=True)
            .order_by("total_credits_used")
        )

        count = usage_values.count()
        if count == 0:
            return Response(
                {"message": "No beta usage data recorded yet"},
                status=status.HTTP_204_NO_CONTENT,
            )

        # 1. Percentiles
        median_index = min(int(count * 0.5), count - 1)
        p90_index = min(int(count * 0.9), count - 1)
        median_credits = usage_values[median_index]
        p90_credits = usage_values[p90_index]

        # 2. Aggregates
        aggregates = self.get_queryset().aggregate(
            avg_used=Avg("total_credits_used"),
            avg_days_to_cap=Avg(
                F("last_active_at__date") - F("joined_beta_at__date"),
                filter=Q(
                    has_hit_cap=True,
                    last_active_at__isnull=False,
                    joined_beta_at__isnull=False,
                ),
            ),
        )

        avg_used = aggregates["avg_used"] or 0
        avg_days_delta = aggregates["avg_days_to_cap"]
        avg_days_to_reach_cap = avg_days_delta.days if avg_days_delta is not None else 0
        standard_allocation = 20_000_000
        unused_credits_pct = max(
            0, ((standard_allocation - avg_used) / standard_allocation) * 100
        )

        data = {
            "standard_allocation": display_credits(standard_allocation),
            "total_users_analyzed": count,
            "average_credit_used": display_credits(avg_used),
            "median_credit_used": display_credits(median_credits),
            "p90_credit_used": display_credits(p90_credits),
            "average_days_to_reach_cap": avg_days_to_reach_cap,
            "percent_unused_credits": round(unused_credits_pct, 2),
        }

        serializer = BetaCohortStatsSerializer(data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Identify and search conversion leads",
        description="Returns a ranked list of teacher leads ordered by conversion probability "
        "and total credits used. Includes detailed metrics and behavioral flags "
        "for targeted sales outreach. Supports searching by name or email.",
        parameters=[
            OpenApiParameter(
                name="ordering",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[*signal_rules.ORDERING_VALUES, *lead_filters.SORT_VALUES],
                description=signal_rules.ORDERING_DOC,
            ),
            OpenApiParameter(
                name="signals_min",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[*signal_rules.SIGNAL_COUNTS],
                description=lead_filters.help_text("signals_min"),
            ),
            *(
                OpenApiParameter(
                    name=flag,
                    type=OpenApiTypes.STR,
                    location=OpenApiParameter.QUERY,
                    required=False,
                    enum=["true", "false"],
                    description=lead_filters.help_text(flag),
                )
                for flag in signal_rules.FLAGS
            ),
            OpenApiParameter(
                name="last_login_after",
                type=OpenApiTypes.DATETIME,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("last_login_after"),
            ),
            OpenApiParameter(
                name="last_login_before",
                type=OpenApiTypes.DATETIME,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("last_login_before"),
            ),
            OpenApiParameter(
                name="activated_after",
                type=OpenApiTypes.DATETIME,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("activated_after"),
            ),
            OpenApiParameter(
                name="activated_before",
                type=OpenApiTypes.DATETIME,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("activated_before"),
            ),
            OpenApiParameter(
                name="credit_usage_min",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("credit_usage_min"),
            ),
            OpenApiParameter(
                name="credit_usage_max",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("credit_usage_max"),
            ),
            OpenApiParameter(
                name="credits_left_min",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("credits_left_min"),
            ),
            OpenApiParameter(
                name="credits_left_max",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("credits_left_max"),
            ),
            OpenApiParameter(
                name="papers_graded_min",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("papers_graded_min"),
            ),
            OpenApiParameter(
                name="papers_graded_max",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("papers_graded_max"),
            ),
            OpenApiParameter(
                name="assignments_created_min",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("assignments_created_min"),
            ),
            OpenApiParameter(
                name="assignments_created_max",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("assignments_created_max"),
            ),
            OpenApiParameter(
                name="plan_tier",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[value for value, _ in PlanTier.choices],
                description=lead_filters.help_text("plan_tier"),
            ),
            OpenApiParameter(
                name="plan_category",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[value for value, _ in PlanCategory.choices],
                description=lead_filters.help_text("plan_category"),
            ),
            OpenApiParameter(
                name="plan_interval",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[value for value, _ in BillingInterval.choices],
                description=lead_filters.help_text("plan_interval"),
            ),
            OpenApiParameter(
                name="has_plan",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=lead_filters.help_text("has_plan"),
            ),
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                required=False,
                description="Search by user's first name, last name, middle name, or email",
            ),
            OpenApiParameter(
                name="page",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Page number for pagination",
            ),
            OpenApiParameter(
                name="page_size",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Number of results per page (max 100)",
            ),
        ],
        responses={
            200: OpenApiResponse(
                response=ConversionLeadListSerializer(many=True),
                description="Ranked list of high-intent conversion leads with scoring and metrics",
                # One row per example: drf-spectacular wraps each value as one
                # item of the paginated results (brief 4, R1c).
                examples=[
                    OpenApiExample(
                        name="Conversion Leads Example",
                        value={
                            "id": "3f1c2a7e-8b4d-4e6a-9c15-7d2e0b9a4f31",
                            "name": "Ada Okafor",
                            "email": "teacher1@school.edu",
                            "score": 100.0,
                            "metrics": {
                                "credit_usage": 46,
                                "usage_percentage": 92.3,
                                "login_days": 15,
                                "last_active": "2026-11-10",
                                "primary_use_case": "Grading",
                            },
                            "flags": {
                                "at_60_percent": True,
                                "active_last_week": True,
                            },
                            "plan_tier": "PRO",
                            "plan_category": "INDIVIDUAL",
                            "plan_interval": "MONTHLY",
                            "credits_left": 3,
                            "papers_graded": 214,
                            "assignments_created": 38,
                            "activated_at": "2026-09-02T08:14:00Z",
                        },
                        description="Example showing two leads ranked by conversion probability",
                    ),
                    OpenApiExample(
                        name="Conversion Leads Example 2",
                        value={
                            "id": "b7d94e12-5a3c-4f80-a1e6-2c8f6d3b9e07",
                            "name": "Ben Mwangi",
                            "email": "teacher2@school.edu",
                            "score": 50.0,
                            "metrics": {
                                "credit_usage": 32,
                                "usage_percentage": 65.8,
                                "login_days": 12,
                                "last_active": "2026-11-09",
                                "primary_use_case": "Creation",
                            },
                            "flags": {
                                "at_60_percent": False,
                                "active_last_week": True,
                            },
                            "plan_tier": None,
                            "plan_category": None,
                            "plan_interval": None,
                            "credits_left": 17,
                            "papers_graded": 40,
                            "assignments_created": 25,
                            "activated_at": "2026-09-21T14:40:00Z",
                        },
                        description="Example showing two leads ranked by conversion probability",
                    ),
                ],
            ),
        },
    )
    @action(detail=False, methods=["GET"], url_path="beta/intent-signals")
    def intent_signals(self, request, *args, **kwargs):
        """
        Returns all teacher leads ranked by conversion probability.
        Supports searching by user's first name, last name, middle name, or email.
        Used for Sales outreach and conversion planning.
        """

        now = signal_rules.request_now(request)

        # The four "power user" rules - at least 80% of the beta credit grant
        # used, logins on 8 or more distinct days, activity in the last 7 days,
        # and more grading than assignment creation - were once applied here as
        # a filter. The endpoint now ranks every teacher lead instead, and the
        # same signals are reported per lead under "flags" below.

        # 1. Fetch the leads with their conversion probability score
        queryset = self.get_queryset().filter(user__user_type=UserTypes.TEACHER)

        search_query = request.query_params.get("search")
        if search_query:
            queryset = queryset.filter(
                Q(user__first_name__icontains=search_query)
                | Q(user__last_name__icontains=search_query)
                | Q(user__middle_name__icontains=search_query)
                | Q(user__email__icontains=search_query)
            )

        # The signals (billing.intent_signals), their optional filters and
        # the optional `signals` ordering (brief 4). No param: the order and
        # payload are what they were.
        queryset = signal_rules.annotate_signals(queryset, now)
        signal_filters = signal_rules.SignalFilterSet(
            request.query_params, queryset=queryset, request=request
        )
        if not signal_filters.is_valid():
            raise translate_validation(signal_filters.errors)
        queryset = signal_filters.qs

        # The user list's plan and last-login filters (lead_filters).
        plan_filters = lead_filters.LeadFilterSet(
            request.query_params, queryset=queryset, request=request
        )
        if not plan_filters.is_valid():
            raise translate_validation(plan_filters.errors)
        queryset = plan_filters.qs

        ordering = request.query_params.get("ordering")
        if ordering in lead_filters.SORT_VALUES:
            leads = lead_filters.apply_sort(queryset, ordering).select_related("user")
        elif ordering in signal_rules.ORDERING_VALUES:
            leads = queryset.select_related("user").order_by(
                *signal_rules.ordering_terms(
                    ordering.startswith("-"), id_field="user_id"
                )
            )
        else:
            leads = queryset.select_related("user").order_by(
                "-conversion_probability", "-total_credits_used"
            )

        page = self.paginate_queryset(leads)
        leads = page if page is not None else leads

        # 2. Structure the response for the Sales Team
        leads = list(leads)
        usage = lead_filters.row_values(p.user_id for p in leads)
        data = lead_rows(leads, usage)
        for row, p in zip(data, leads, strict=True):
            row.update(
                {name: usage[p.user_id][name] for name in lead_filters.ROW_FIELDS}
            )

        serializer = ConversionLeadListSerializer(data, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Detailed usage data for a specific high-intent lead",
        description=(
            "Returns daily consumption trends (in AI credits), feature mix "
            "percentages, and engagement metrics for a specific user ID."
        ),
        responses={200: BetaUserDetailResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        url_path="intent-signal-detail/(?P<user_id>[^/.]+)",
        url_name="intent-signal-detail",
    )
    def intent_signal_detail(self, request, user_id=None, *args, **kwargs):
        profile = get_object_or_404(
            signal_rules.annotate_signals(
                BetaProfile.objects.all(), signal_rules.request_now(request)
            ),
            user__id=user_id,
        )

        # 1. Lead Profile & Metrics
        # The usage number is the wallet's, as on the list (S10). The
        # feature mix below keeps its own beta counters and their total.
        wallet = lead_filters.row_values([profile.user_id])[profile.user_id]
        total_used = profile.total_credits_used or 0
        initial = profile.initial_beta_credits or 1

        lead_info = {
            "id": profile.user.id,
            "name": profile.user.get_full_name(),
            "email": profile.user.email,
            "score": round(profile.conversion_probability, 1),
            "metrics": {
                "credit_usage": wallet["credits_used"],
                "usage_percentage": round(
                    (wallet["credits_used_raw"] / initial) * 100, 1
                ),
                "login_days": profile.distinct_login_days,
                "last_active": (
                    profile.last_active_at.date() if profile.last_active_at else None
                ),
                "primary_use_case": primary_use_case(profile),
            },
            "flags": {name: getattr(profile, name) for name in signal_rules.FLAGS},
            # The lead row's other fields, the same user-list values (S11).
            **{name: wallet[name] for name in lead_filters.ROW_FIELDS},
        }

        # 2. Daily Consumption (Last 60 Days)
        sixty_days_ago = timezone.now().date() - timedelta(days=60)
        raw_usage = (
            CreditUsageLog.objects.filter(
                wallet__user_id=user_id,
                created_at__date__gte=sixty_days_ago,
                is_refunded=False,
            )
            .annotate(day=TruncDay("created_at"))
            .values("day")
            .annotate(total=Sum("amount"))
            .order_by("day")
        )
        usage_dict = {d["day"].date(): d["total"] for d in raw_usage}

        daily_time_series = []
        for i in range(61):
            target_date = sixty_days_ago + timedelta(days=i)
            daily_time_series.append(
                {
                    "date": target_date,
                    "credits": display_credits(usage_dict.get(target_date, 0)),
                }
            )

        # 3. Feature Mix Percentages
        divisor = total_used or 1
        grading = profile.credits_used_grading
        creation = profile.credits_used_creation
        feedback = profile.credits_used_feedback
        other = max(0, total_used - grading - creation - feedback)

        feature_mix = {
            "grading_percent": round((grading / divisor) * 100, 2),
            "creation_percent": round((creation / divisor) * 100, 2),
            "feedback_percent": round((feedback / divisor) * 100, 2),
            "other_percent": round((other / divisor) * 100, 2),
        }

        # 4. Assemble Final Response
        data = {
            **lead_info,
            "daily_usage": daily_time_series,
            "feature_mix": feature_mix,
            "dashboard_view_count": profile.analytics_view_count,
        }

        serializer = BetaUserDetailResponseSerializer(data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Ask AI questions about the Beta Cohort",
        description=(
            "Feeds all beta analytics data (usage, intent, features) "
            "into the AI to answer complex business questions."
        ),
        request=CustomAIPrompt,
        responses={200: ai_job_schema(CustomAIReply)},
    )
    @action(
        detail=False,
        methods=["POST"],
        url_path="beta/custom-ai-prompt",
        throttle_classes=[CustomAIPromptThrottle],
    )
    @with_ai_job_id
    def custom_ai_prompt(self, request, *args, **kwargs):
        serializer = CustomAIPrompt(data=request.data)
        serializer.is_valid(raise_exception=True)

        prompt = serializer.validated_data["prompt"]
        chat_session = get_or_create_dashboard_chat_session(
            request.user,
            AssistantType.SUPER_ADMIN_ANALYTICS,
        )

        # 1. Gather all the context data from other endpoints
        try:
            summary_data = self.summary(request, *args, **kwargs).data
        except Exception:
            summary_data = {}

        try:
            credit_usage_data = self.credit_usage_stats(request, *args, **kwargs).data
        except Exception:
            credit_usage_data = {}

        # The top 10 of the leads list (billing.views.top_leads/lead_rows),
        # the same rows the list shows, full rows included (the owner's
        # decision, 2026-11-11; docs/evidence/ai-prompt-leads-beta). Query
        # params are ignored. It used to slice the list's paginated Response,
        # which always raised and was swallowed, so the AI got "[]".
        try:
            intent_leads = ConversionLeadSerializer(
                lead_rows(top_leads(signal_rules.request_now(request), 10)),
                many=True,
            ).data
        except DatabaseError as exc:
            # The type only: an error's own text can carry row values.
            logger.error(
                "Custom AI prompt: the lead block could not be built (%s).",
                type(exc).__name__,
            )
            intent_leads = []

        # 3. Get Feature Mix from the Chart ViewSet internally
        from .views import BetaAnaylicChartViewSet

        chart_viewset = BetaAnaylicChartViewSet()
        chart_viewset.request = request

        try:
            daily_credit_consumption_data = chart_viewset.daily_credit_consumption(
                request, *args, **kwargs
            ).data
        except Exception:
            daily_credit_consumption_data = {}

        try:
            weekly_credit_trends_data = chart_viewset.weekly_credit_trends(
                request, *args, **kwargs
            ).data
        except Exception:
            weekly_credit_trends_data = {}

        try:
            peak_usage_hours_data = chart_viewset.peak_usage_hours(
                request, *args, **kwargs
            ).data
        except Exception:
            peak_usage_hours_data = {}

        try:
            daily_credit_consumption_grouping_data = (
                chart_viewset.daily_credit_consumption_grouping(
                    request, *args, **kwargs
                ).data
            )
        except Exception:
            daily_credit_consumption_grouping_data = {}

        try:
            feature_mix_across_groups_data = chart_viewset.feature_mix_across_groups(
                request, *args, **kwargs
            ).data
        except Exception:
            feature_mix_across_groups_data = {}

        try:
            intent_signal_distribution_data = chart_viewset.intent_signal_distribution(
                request, *args, **kwargs
            ).data
        except Exception:
            intent_signal_distribution_data = {}

        try:
            feature_mix = chart_viewset.feature_usage_mix(request, *args, **kwargs).data
        except Exception:
            feature_mix = {}

        # 5. Construct the contextual prompt
        context_template = f"""
        You are the 'Beta Conversion Strategist' for Grade Automator Plus.
        Your goal is to analyze the following data and answer the Super Admin's query.

        ### BUSINESS LOGIC DEFINITIONS:
        - HIGH CONSUMPTION: User has used at least 60% of their AI credit grant.
        - STICKY: User was active in the last 7 days.
        - CONVERSION SCORE: 50 points for each of the two signals above (0-100).

        ### COHORT SUMMARY:
        {summary_data}

        ### USAGE STATISTICS & DISTRIBUTIONS:
        {credit_usage_data}

        ### TOP 10 HIGH-INTENT LEADS (For specific outreach):
        {intent_leads}

        ### DAILY CREDIT CONSUMPTION
        {daily_credit_consumption_data}

        ### WEEKLY CREDIT TRENDS METRIC
        {weekly_credit_trends_data}

        ### PEAK USAGE HOURS
        {peak_usage_hours_data}

        ### DAILY CREDIT CONSUMPTION BASED ON GROUPINGS (GRADING, CREATION, FEEDBACK, OTHERS)
        {daily_credit_consumption_grouping_data}

        ### FEATURE MIXTURE ACROSS GROUPING
        {feature_mix_across_groups_data}

        ### INTENT SIGNAL DISTRIBUTION DATA
        {intent_signal_distribution_data}

        ### FEATURE MIX (Value Drivers):
        {feature_mix}
        ---

        """

        try:
            with transaction.atomic():

                append_dashboard_chat_message(chat_session, RoleType.USER, prompt)
                ai_feedback = ai_processor.custom_ai_prompt_retry(
                    request.user,
                    context_template,
                    prompt,
                    UserTypes.SUPER_ADMIN,
                    feature="Superadmin Custom AI Prompt",
                    task_type="custom_ai_prompt:superadmin",
                )

                append_dashboard_chat_message(
                    chat_session,
                    RoleType.ASSISTANT,
                    ai_feedback,
                )

                data = {
                    "response": ai_feedback,
                }

                serializer = CustomAIReply(data)
                return Response(serializer.data)

        except PERMANENT_AI_REFUSALS as e:
            # Leaving the atomic block by exception already rolled back the
            # user's chat message, same as any other failure.
            log_refusal(logger, "Superadmin custom AI prompt", e)
            return refusal_response(e)
        except Exception as e:
            logger.error("Custom AI prompt failed", exc_info=e)
            return Response(
                {
                    "error": describe_user_error(
                        e,
                        fallback_message=(
                            "The AI couldn't process your request. Please " "try again."
                        ),
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @extend_schema(
        tags=["Beta Analytics"],
        summary="Get custom AI prompt conversation history",
        responses={200: DashboardChatSessionSerializer},
    )
    @action(detail=False, methods=["GET"], url_path="beta/custom-ai-prompt/history")
    def custom_ai_prompt_history(self, request, *args, **kwargs):
        session = get_or_create_dashboard_chat_session(
            request.user,
            AssistantType.SUPER_ADMIN_ANALYTICS,
        )
        session = (
            ChatSession.objects.filter(id=session.id)
            .prefetch_related("chatmessage_set")
            .get()
        )
        serializer = DashboardChatSessionSerializer(session)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        tags=["Beta Profile"],
        summary="List all Beta Usage Profiles",
        description=(
            "Retrieves a prioritized list of beta users. Use this to identify high-intent power "
            "users or users at risk of churning."
        ),
        parameters=[
            OpenApiParameter(
                name="conversion_probability__gte",
                type=OpenApiTypes.FLOAT,
                location=OpenApiParameter.QUERY,
                description="Filter for users with a conversion probability higher than this value (e.g., 75.0).",
            ),
        ],
    ),
    retrieve=extend_schema(
        tags=["Beta Profile"],
        summary="Detailed Beta User Insights",
        description=(
            "Get a deep-dive into a specific user's usage patterns, credit velocity, "
            "and feature engagement mix."
        ),
    ),
    update=extend_schema(
        tags=["Beta Profile"], summary="Update Beta Profile (Admin Only)"
    ),
    partial_update=extend_schema(
        tags=["Beta Profile"], summary="Patch Beta Profile (Admin Only)"
    ),
    destroy=extend_schema(tags=["Beta Profile"], summary="Remove User from Beta Track"),
)
class BetaProfileViewSet(viewsets.ModelViewSet):
    """
    ViewSet for SuperAdmins to monitor and manage Beta User engagement.

    Optimized with select_related to prevent N+1 queries on the User relation.
    """

    queryset = BetaProfile.objects.select_related("user").all()
    serializer_class = BetaProfileSerializer

    # Strictly for SuperAdmins (Founders)
    permission_classes = [IsSuperAdmin]

    # Advanced Search and Filtering
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]

    # Filter by intent signals and credit status
    filterset_fields = {
        "has_hit_cap": ["exact"],
        "has_hit_80_percent": ["exact"],
        "conversion_probability": ["gte", "lte"],
        "joined_beta_at": ["gte", "lte"],
        "last_active_at": ["gte", "lte"],
    }

    # Search by User identity
    search_fields = ["user__email", "user__first_name", "user__last_name"]

    # Default ordering by probability of conversion
    ordering_fields = [
        "conversion_probability",
        "usage_velocity",
        "total_credits_used",
        "joined_beta_at",
    ]
    ordering = ["-conversion_probability"]

    http_method_names = ["get", "option", "patch", "delete"]

    def get_queryset(self):
        """
        Optional: Custom logic to further restrict or annotate the queryset.
        Ensures the Founder only sees relevant data.
        """
        return super().get_queryset()
