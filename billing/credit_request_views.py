"""Epic B1c: the credit-request API (plan 08 §3.8), under
/api/v1/billing/credit-requests. Dark (404) while CREDIT_REQUESTS_ENABLED is
off.

    POST   /billing/credit-requests              a licensed teacher asks
    GET    /billing/credit-requests              own / license's / all,
                                                 always paginated
    GET    /billing/credit-requests/counts       license admin, super admin
    POST   /billing/credit-requests/{id}/approve license admin, super admin
                                                 (not in the API docs)
    POST   /billing/credit-requests/{id}/decline license admin, super admin
    POST   /billing/credit-requests/{id}/withdraw the requesting teacher
"""

import logging

import stripe
from django.http import Http404
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from AutoGrader.error_messages import describe_user_error
from AutoGrader.pagination import StandardPageNumberPagination

from . import credit_requests
from .license_service import LicenseSubscriptionService
from .models import CreditRequest, CreditRequestStatus

logger = logging.getLogger(__name__)


class CreditRequestSerializer(serializers.ModelSerializer):
    teacher_name = serializers.SerializerMethodField()
    teacher_email = serializers.EmailField(source="teacher.email", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    decided_by_name = serializers.SerializerMethodField()

    class Meta:
        model = CreditRequest
        fields = [
            "id",
            "teacher",
            "teacher_name",
            "teacher_email",
            "license_subscription",
            "requested_blocks",
            "approved_blocks",
            "message",
            "status",
            "status_label",
            "note",
            "decline_reason",
            "decided_by_name",
            "decided_at",
            "purchase_intent",
            "offline_request",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_teacher_name(self, obj):
        return obj.teacher.get_full_name() or obj.teacher.email

    def get_decided_by_name(self, obj):
        user = obj.decided_by
        return (user.get_full_name() or user.email) if user else None


class CreateCreditRequestSerializer(serializers.Serializer):
    requested_blocks = serializers.IntegerField(
        min_value=1,
        # None (no cap) is fine for DRF; only its type stub says int.
        max_value=LicenseSubscriptionService.MAX_BLOCKS_PER_PURCHASE,  # type: ignore[arg-type]
    )
    message = serializers.CharField(
        max_length=500, required=False, allow_blank=True, default=""
    )


class ApproveCreditRequestSerializer(serializers.Serializer):
    blocks = serializers.IntegerField(
        min_value=1,
        max_value=LicenseSubscriptionService.MAX_BLOCKS_PER_PURCHASE,  # type: ignore[arg-type]
        required=False,
    )
    payment_method = serializers.ChoiceField(
        choices=["stripe", "offline_request"], default="stripe"
    )
    success_url = serializers.URLField(required=False)
    cancel_url = serializers.URLField(required=False)


class DeclineCreditRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True)


def _refusal(exc):
    return Response({"detail": str(exc)}, status=exc.status_code)


CREDIT_REQUESTS = ["Credit Requests"]
COUNTS_REPLY = inline_serializer(
    "CreditRequestCounts",
    {
        "pending": serializers.IntegerField(),
        "answered": serializers.IntegerField(),
        "granted": serializers.IntegerField(),
        "declined": serializers.IntegerField(),
    },
)
APPROVE_REPLY = inline_serializer(
    "CreditRequestApproved",
    {"request": CreditRequestSerializer(), "purchase": serializers.DictField()},
)


LIST_SUMMARY = "List credit requests, one page at a time, newest first"

LIST_DESCRIPTION = """\
Who sees which requests:

- **Teacher:** their own requests.
- **License admin:** every request on the licenses of the schools they
  manage (and their own, if they asked for any).
- **Super admin:** every request.

The list is **always paginated**: 20 requests a page by default, and
`page_size` takes up to 100 (a larger number gives 100). Requests are sorted
**newest first**; requests made at the same moment are sorted by id, so no
request repeats or goes missing between pages.

`status` filters before paging, and it stays in the `next` and `previous`
links. An unknown `status` gives **400**. A `page` past the last page gives
**404**. No requests at all is a 200 with `count` 0 and empty `results`.

Every reply is wrapped as `{success, message, data}`, so the page is in
`data` and the requests are in **`data.results`**. The schema and the
example below show `data`.
"""

STATUS_DESCRIPTION = (
    "Only requests in this status. One of: "
    + "; ".join(f"`{value}` ({label})" for value, label in CreditRequestStatus.choices)
    + ". Leave it out for every status."
)

#: One request in the list example, with made-up ids and names. The API
#: docs put it in a page themselves (CreditRequestPagination).
LIST_ROW_EXAMPLE = {
    "id": "3f1c2b9a-6d4e-4a8b-9c1d-2e3f4a5b6c7d",
    "teacher": "8a7b6c5d-4e3f-4a2b-9c1d-0e9f8a7b6c5d",
    "teacher_name": "Jordan Lee",
    "teacher_email": "teacher@example.com",
    "license_subscription": "5e4d3c2b-1a09-4f8e-8d7c-6b5a49382716",
    "requested_blocks": 2,
    "approved_blocks": None,
    "message": "Grading the end-of-term essays.",
    "status": "DECLINED",
    "status_label": "Declined",
    "note": "",
    "decline_reason": "Please use your remaining credits first.",
    "decided_by_name": "Sam Rivera",
    "decided_at": "2026-12-01T10:15:00Z",
    "purchase_intent": None,
    "offline_request": None,
    "created_at": "2026-12-01T09:00:00Z",
    "updated_at": "2026-12-01T10:15:00Z",
}

#: The page values of the list example.
LIST_PAGE_EXAMPLE = {
    "count": 21,
    "next": "https://api.example.com/api/v1/billing/credit-requests?page=2&status=DECLINED",
    "previous": None,
}


class CreditRequestPagination(StandardPageNumberPagination):
    """The house paginator; only its API docs example values differ, so the
    list example shows a credit-request page, not DRF's placeholder one."""

    def get_paginated_response_schema(self, schema):
        page = super().get_paginated_response_schema(schema)
        for name, value in LIST_PAGE_EXAMPLE.items():
            page["properties"][name]["example"] = value
        return page


COUNTS_SUMMARY = "Count the credit requests you can answer"

COUNTS_DESCRIPTION = """\
How many credit requests the caller can answer, by state:

- **License admin:** the requests on the licenses of the schools they manage.
- **Super admin:** every request.
- Anyone else gets all zeros.

`pending` counts the requests still waiting (`PENDING`). `answered` counts
every other status (`APPROVED`, `GRANTED`, `DECLINED`, `WITHDRAWN`,
`CLOSED`). `granted` and `declined` count those two statuses on their own,
so they are also inside `answered`.

The reply is wrapped as `{success, message, data}`, so the counts are in
`data`. The schema and the example below show `data`.
"""

COUNTS_REPLY_EXAMPLE = {"pending": 3, "answered": 12, "granted": 8, "declined": 2}


@extend_schema(tags=CREDIT_REQUESTS)
@extend_schema_view(
    list=extend_schema(
        tags=CREDIT_REQUESTS,
        summary=LIST_SUMMARY,
        description=LIST_DESCRIPTION,
        parameters=[
            OpenApiParameter(
                "status",
                str,
                OpenApiParameter.QUERY,
                enum=CreditRequestStatus.values,
                description=STATUS_DESCRIPTION,
            )
        ],
        responses=CreditRequestSerializer(many=True),
        examples=[
            OpenApiExample(
                "A page",
                summary="The first page of declined requests",
                value=LIST_ROW_EXAMPLE,
                response_only=True,
                status_codes=["200"],
            )
        ],
    ),
    create=extend_schema(
        tags=CREDIT_REQUESTS,
        request=CreateCreditRequestSerializer,
        responses={201: CreditRequestSerializer},
    ),
    counts=extend_schema(
        tags=CREDIT_REQUESTS,
        summary=COUNTS_SUMMARY,
        description=COUNTS_DESCRIPTION,
        responses=COUNTS_REPLY,
        examples=[
            OpenApiExample(
                "Counts",
                value=COUNTS_REPLY_EXAMPLE,
                response_only=True,
                status_codes=["200"],
            )
        ],
    ),
    # Owner, 2026-11-27: hidden from the API docs only (the frontend gives
    # overage credit another way); the route works exactly as before, and
    # removing it needs its own yes.
    approve=extend_schema(
        exclude=True,
        tags=CREDIT_REQUESTS,
        request=ApproveCreditRequestSerializer,
        responses=APPROVE_REPLY,
    ),
    decline=extend_schema(
        tags=CREDIT_REQUESTS,
        request=DeclineCreditRequestSerializer,
        responses=CreditRequestSerializer,
    ),
    withdraw=extend_schema(
        tags=CREDIT_REQUESTS, request=None, responses=CreditRequestSerializer
    ),
)
class CreditRequestViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]
    # A plain ViewSet does not page by itself: list() uses this, and the API
    # docs read it from here.
    pagination_class = CreditRequestPagination
    lookup_value_regex = "[0-9a-fA-F-]{36}"

    def initial(self, request, *args, **kwargs):
        # Sign-in is checked first, so an anonymous caller gets 401 as on
        # every other route; a signed-in one gets 404 while the flag is off.
        super().initial(request, *args, **kwargs)
        if not credit_requests.enabled():
            raise Http404

    def list(self, request):
        rows = credit_requests.visible_to(request.user)
        wanted = request.query_params.get("status")
        if wanted:
            if wanted not in CreditRequestStatus.values:
                return Response(
                    {"status": [f"Unknown status {wanted!r}."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            rows = rows.filter(status=wanted)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(rows, request, view=self)
        return paginator.get_paginated_response(
            CreditRequestSerializer(page, many=True).data
        )

    def create(self, request):
        serializer = CreateCreditRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            row = credit_requests.create_request(
                request.user,
                data["requested_blocks"],
                data.get("message", ""),
            )
        except credit_requests.CreditRequestError as exc:
            return _refusal(exc)
        return Response(
            CreditRequestSerializer(row).data, status=status.HTTP_201_CREATED
        )

    @action(detail=False, methods=["get"], url_path="counts")
    def counts(self, request):
        return Response(credit_requests.counts_for(request.user))

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        serializer = ApproveCreditRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            result = credit_requests.approve_request(
                pk,
                request.user,
                blocks=data.get("blocks"),
                payment_method=data["payment_method"],
                success_url=data.get("success_url"),
                cancel_url=data.get("cancel_url"),
            )
        except credit_requests.CreditRequestError as exc:
            return _refusal(exc)
        except ValueError as exc:
            return Response(
                {
                    "detail": describe_user_error(
                        exc,
                        fallback_message="We couldn't start the overage purchase. Please try again.",
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except stripe.error.StripeError:
            logger.exception("Stripe error approving credit request %s", pk)
            return Response(
                {"detail": "An unexpected error occurred."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        row = CreditRequest.objects.select_related("teacher", "decided_by").get(pk=pk)
        return Response(
            {"request": CreditRequestSerializer(row).data, "purchase": result}
        )

    @action(detail=True, methods=["post"], url_path="decline")
    def decline(self, request, pk=None):
        serializer = DeclineCreditRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            row = credit_requests.decline_request(
                pk, request.user, serializer.validated_data.get("reason", "")
            )
        except credit_requests.CreditRequestError as exc:
            return _refusal(exc)
        return Response(CreditRequestSerializer(row).data)

    @action(detail=True, methods=["post"], url_path="withdraw")
    def withdraw(self, request, pk=None):
        try:
            row = credit_requests.withdraw_request(pk, request.user)
        except credit_requests.CreditRequestError as exc:
            return _refusal(exc)
        return Response(CreditRequestSerializer(row).data)
