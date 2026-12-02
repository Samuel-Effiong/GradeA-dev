"""The super admin's offline request rows show the credit request they answer
(beta bug fix, owner 2026-12-02).

LicenseOverageOfflineRequest stores credit_request_id, but the list, the
detail and the approve and reject replies left it out.
"""

from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from billing import credit_requests
from billing.models import LicenseOverageOfflineRequest
from billing.tests.test_credit_request_email_hide_approve import generated_schema
from billing.tests.test_credit_requests import ON, PRICE, SEND, Fixture, model

NAME = "license-overage-offline-request"
PATH = "/api/v1/license-overage-offline-requests"
FIELD = "credit_request_id"
DESCRIPTION = "The teacher's credit request this offline request answers, or null."


@ON
class OfflineRequestCreditRequestIdTests(Fixture):
    def setUp(self):
        self.make_school()
        self.api = APIClient()

    def buy(self, credit_request=None):
        """The school admin's purchase-overage call, paid for offline."""
        body = {
            "total_blocks": 2,
            "allocations": {str(self.teacher.id): 2},
            "success_url": "https://app.test/ok",
            "cancel_url": "https://app.test/cancel",
            "payment_method": "offline_request",
        }
        if credit_request is not None:
            body[FIELD] = str(credit_request.pk)
        self.api.force_authenticate(self.admin)
        url = reverse(
            "license-subscription-purchase-overage", args=[self.license_sub.pk]
        )
        with patch(SEND):
            response = self.api.post(url, body, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.data["request_id"]

    def call(self, action, pk=None, body=None, user=None):
        self.api.force_authenticate(user or self.super_admin)
        url = reverse(f"{NAME}-{action}", args=[pk] if pk else [])
        with patch(SEND):
            if body is None:
                return self.api.get(url)
            return self.api.post(url, body, format="json")

    def data(self, *args, **kwargs):
        response = self.call(*args, **kwargs)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["data"]  # the body as the frontend gets it

    def approve(self, pk):
        return self.data("approve", pk, {"amount_confirmed_cents": 2 * PRICE})

    def reject(self, pk):
        return self.data("reject", pk, {"rejection_reason": "No payment found."})

    def test_a_linked_request_shows_the_id_in_the_list_detail_and_approve(self):
        request = self.new_request()
        pk = self.buy(request)
        (row,) = self.data("list")["results"]
        for shown in (row, self.data("detail", pk), self.approve(pk)):
            self.assertEqual(shown[FIELD], str(request.pk))

    def test_a_linked_request_shows_the_id_in_the_reject_reply(self):
        request = self.new_request()
        self.assertEqual(self.reject(self.buy(request))[FIELD], str(request.pk))

    def test_without_a_credit_request_the_value_is_null_everywhere(self):
        pk = self.buy()
        (row,) = self.data("list")["results"]
        shown = [row, self.data("detail", pk), self.approve(pk)]
        shown.append(self.reject(self.buy()))
        for reply in shown:
            self.assertIn(FIELD, reply)
            self.assertIsNone(reply[FIELD])

    def test_the_id_stays_after_the_credit_request_ends(self):
        # Rejected, so it waits again; then the teacher withdraws it.
        withdrawn = self.new_request()
        first = self.buy(withdrawn)
        self.reject(first)
        credit_requests.withdraw_request(withdrawn.pk, self.teacher)
        # Closed while the offline request still waits for review.
        closed = self.new_request()
        second = self.buy(closed)
        with patch(SEND):
            credit_requests.close_request(closed.pk, credit_requests.TEACHER_LEFT)
        self.assertEqual(self.status(withdrawn), "WITHDRAWN")
        self.assertEqual(self.status(closed), "CLOSED")
        self.assertEqual(self.data("detail", first)[FIELD], str(withdrawn.pk))
        self.assertEqual(self.data("detail", second)[FIELD], str(closed.pk))
        # A plain column, not a foreign key: a deleted request leaves its id.
        model().objects.filter(pk=closed.pk).delete()
        self.assertEqual(self.data("detail", second)[FIELD], str(closed.pk))
        self.assertEqual(self.data("detail", second)["status"], "PENDING")

    def test_linked_rows_add_no_queries(self):
        for _ in range(5):
            self.buy()
        self.data("list")  # the first call also makes one-off queries
        with CaptureQueriesContext(connection) as unlinked:
            self.data("list")
        for row in LicenseOverageOfflineRequest.objects.all():
            row.credit_request_id = uuid4()
            row.save(update_fields=[FIELD])
        with CaptureQueriesContext(connection) as linked:
            rows = self.data("list")["results"]
        self.assertTrue(all(row[FIELD] for row in rows))
        self.assertEqual(len(linked), len(unlinked))

    def test_the_routes_stay_super_admin_only(self):
        pk = self.buy(self.new_request())
        calls = [
            ("list", None, None),
            ("detail", pk, None),
            ("approve", pk, {"amount_confirmed_cents": 2 * PRICE}),
            ("reject", pk, {"rejection_reason": "No."}),
        ]
        for user in (self.admin, self.teacher):
            for action, row_pk, body in calls:
                with self.subTest(user=user.email, action=action):
                    response = self.call(action, row_pk, body, user=user)
                    self.assertEqual(response.status_code, 403)

    def test_the_generated_schema_documents_a_nullable_uuid(self):
        schema = generated_schema()
        row = schema["components"]["schemas"]["LicenseOverageOfflineRequestList"]
        field = row["properties"][FIELD]
        self.assertEqual(
            (field["type"], field["format"], field["readOnly"], field["nullable"]),
            ("string", "uuid", True, True),
        )
        self.assertEqual(field["description"], DESCRIPTION)
        ref = "#/components/schemas/LicenseOverageOfflineRequestList"
        for method, path in (
            ("get", f"{PATH}/{{id}}"),
            ("post", f"{PATH}/{{id}}/approve"),
            ("post", f"{PATH}/{{id}}/reject"),
        ):
            reply = schema["paths"][path][method]["responses"]["200"]
            self.assertEqual(
                reply["content"]["application/json"]["schema"]["$ref"], ref
            )
        listed = schema["paths"][PATH]["get"]["responses"]["200"]
        page_ref = listed["content"]["application/json"]["schema"]["$ref"]
        page = schema["components"]["schemas"][page_ref.rsplit("/", 1)[1]]
        self.assertEqual(page["properties"]["results"]["items"]["$ref"], ref)
