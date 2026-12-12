"""
QA-ONLY: lower an account's spendable AI credits to a chosen amount.

Lets a tester reach "low on credits" and "out of credits" without paying for
AI work. Behind the same three guards as the time-travel endpoint
(billing/qa_time_travel.py): ENABLE_BILLING_TIME_TRAVEL, a Stripe TEST key,
and superadmin auth.

Everything lives in this module so it can be deleted whole, with its route in
billing/urls.py and its label in audit/serializers.py.

The removal is written the way an expiry is: used_credits goes up on each
bucket touched and one EXPIRE entry (positive amount) records it. So a later
expiry, rollover or renewal, which all work from total - used, counts only
what was left. It is never AI usage: no CONSUME entry, no CreditUsageLog.
Credits on hold for running work are not touched.
"""

import logging

from django.db import models, transaction
from django.http import Http404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from AutoGrader.error_messages import describe_user_error
from classrooms.permissions import IsSuperAdmin
from users.models import CustomUser

from .credit_units import display_credits
from .errors import BillingRequestError
from .holds import spendable_credits
from .locks import lock_wallet_first
from .models import (
    CONVERSION_FACTOR,
    CreditBucketType,
    CreditLedger,
    CreditLedgerType,
    CreditWallet,
)
from .qa_time_travel import _time_travel_enabled

logger = logging.getLogger(__name__)

#: The order CreditWallet.consume_credits empties bucket types in.
TAKE_ORDER = (
    CreditBucketType.CARRY_OVER,
    CreditBucketType.TRIAL,
    CreditBucketType.MONTHLY,
    CreditBucketType.MANUAL_GRANT,
    CreditBucketType.OVERAGE,
)

#: A raw unit is a thousandth of a credit, so three places are exact.
EXACT_PLACES = 3


def _exact(raw):
    return display_credits(raw, places=EXACT_PLACES)


def _live_buckets_locked(wallet):
    """The wallet's unexpired buckets, locked, in the order AI work uses them
    (type, then soonest expiry with no expiry last, then oldest)."""
    return (
        wallet.buckets.select_for_update()
        .filter(bucket_type__in=TAKE_ORDER)
        .filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now())
        )
        .annotate(
            take_order=models.Case(
                *(
                    models.When(bucket_type=bucket_type, then=models.Value(position))
                    for position, bucket_type in enumerate(TAKE_ORDER)
                ),
                output_field=models.IntegerField(),
            )
        )
        .order_by(
            "take_order", models.F("expires_at").asc(nulls_last=True), "created_at"
        )
    )


def _refuse_above(target, spendable):
    if target > spendable:
        raise BillingRequestError(
            f"This account has {_exact(spendable):g} AI credits available. This "
            "endpoint can only lower credits, so enter "
            f"{spendable // CONVERSION_FACTOR} or less."
        )


@transaction.atomic
def set_spendable_credits(user, credits, *, admin, reason=""):
    """Leave `user` able to spend exactly `credits` AI credits. Returns the
    raw (before, after, on_hold). Raises BillingRequestError, changing
    nothing, when that is more than they have."""
    target = credits * CONVERSION_FACTOR
    wallet = CreditWallet.objects.filter(user=user).first()
    if wallet is None:
        _refuse_above(target, 0)
        return 0, 0, 0

    wallet = lock_wallet_first(wallet)
    before = spendable_credits(wallet)
    _refuse_above(target, before)

    to_remove = before - target
    if to_remove:
        for bucket in _live_buckets_locked(wallet):
            used_before = bucket.used_credits
            taken = bucket.consume_credits(to_remove)
            if not taken:
                continue
            CreditLedger.record(
                user=user,
                bucket=bucket,
                ledger_type=CreditLedgerType.EXPIRE,
                amount=taken,
                reference=(
                    f"Test adjustment: {_exact(taken):g} AI credits removed "
                    "by a super admin."
                ),
                # The account's owner can read this entry: the admin's id only.
                metadata={
                    "source": "qa_set_credits",
                    "adjusted_by": str(admin.id),
                    "reason": reason,
                    "removed_amount": taken,
                    "total_at_start": bucket.total_credits,
                    "used_before_removal": used_before,
                },
            )
            to_remove -= taken
            if not to_remove:
                break
    return before, spendable_credits(wallet), wallet.reserved_credits


class QASetCreditsRequestSerializer(serializers.Serializer):
    user_id = serializers.UUIDField(help_text="The account to lower.")
    credits = serializers.IntegerField(
        min_value=0,
        help_text=(
            "AI credits the account should be left able to spend. Not the "
            "number to remove."
        ),
    )
    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Optional. Saved on the credit history entry, which the account's "
            "owner can read."
        ),
    )

    def validate_user_id(self, value):
        try:
            return CustomUser.objects.get(id=value)
        except CustomUser.DoesNotExist as exc:
            raise serializers.ValidationError(
                f"No user found with id {str(value)!r}."
            ) from exc


class QASetCreditsResponseSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    before = serializers.FloatField(help_text="AI credits available before.")
    after = serializers.FloatField(help_text="AI credits available now.")
    removed = serializers.FloatField(help_text="AI credits removed.")
    on_hold = serializers.FloatField(
        help_text="AI credits held for running work. Never changed here."
    )


class QASetCreditsView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    @extend_schema(
        tags=["QA"],
        summary="QA: lower an account's credits to a chosen amount",
        description=(
            "QA-only. Requires ENABLE_BILLING_TIME_TRAVEL=True, a Stripe TEST "
            "key, and superadmin auth; returns 404 when either setting is "
            "missing.\n\n"
            "`credits` is the number of AI credits the account is left able to "
            "spend, not the number to remove. It can only lower: more than the "
            "account has now is a 400, and the same amount changes nothing. "
            "Credits on hold for running work are left alone and reported as "
            "`on_hold`. Amounts in the response can have up to 3 decimals.\n\n"
            "The removal is not counted as AI usage, but the account's "
            "percent-used figures rise as if the credits were spent. Refunding "
            "a Stripe test payment after its credits were removed leaves the "
            "account owing credits and blocks its AI work."
        ),
        request=QASetCreditsRequestSerializer,
        responses={200: QASetCreditsResponseSerializer},
    )
    def post(self, request, *args, **kwargs):
        if not _time_travel_enabled():
            # 404, not 403: the endpoint is not acknowledged when disabled.
            raise Http404()

        serializer = QASetCreditsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user_id"]
        try:
            before, after, on_hold = set_spendable_credits(
                user,
                serializer.validated_data["credits"],
                admin=request.user,
                reason=serializer.validated_data["reason"],
            )
        except BillingRequestError as exc:
            return Response(
                {"detail": describe_user_error(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        logger.warning(
            "[QA SET CREDITS] Executed by superadmin %s: user=%s raw before=%s "
            "after=%s on_hold=%s",
            request.user.id,
            user.id,
            before,
            after,
            on_hold,
        )
        return Response(
            {
                "user_id": str(user.id),
                "before": _exact(before),
                "after": _exact(after),
                "removed": _exact(before - after),
                "on_hold": _exact(on_hold),
            }
        )
