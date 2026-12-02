"""D8 (owner 2026-11-30, option A): every school admin of the license's
school may buy overage and answer credit requests, not only the license's
named admin_user.

Before: a second SCHOOL_ADMIN of the same school could see the license and
add or remove teachers (LicensePermission scopes by school), but the
overage purchase (`_is_license_school_admin_actor`) and the credit request
answer and lists (`can_answer`, `visible_to`, `answerable_by`) keyed on
`admin_user_id == user.id`, so they refused or hid everything.

The new-request email (W1) goes to every active school admin of the school
too, once each (owner 2026-11-30). An admin of another school, an inactive
admin or a teacher is still refused and not emailed.
"""

from unittest.mock import patch

from rest_framework.test import APIClient

from billing.errors import BillingRequestError
from billing.license_service import LicenseSubscriptionService
from billing.models import LicenseOverageOfflineRequest
from billing.tests.test_credit_requests import (
    BASE,
    CUSTOMER,
    ON,
    SEND,
    SESSION_CREATE,
    Fixture,
    cr,
    fake_session,
    model,
)
from classrooms.models import School
from users.models import CustomUser, UserTypes

URLS = {"success_url": "https://app.test/ok", "cancel_url": "https://app.test/cancel"}


class SecondSchoolAdminTests(Fixture):
    def setUp(self):
        self.make_school()
        self.second = self.make_admin("second", self.school)
        self.request = self.new_request(blocks=2)

    def make_admin(self, tag, school, is_active=True):
        return CustomUser.objects.create_user(
            email=f"cr-{tag}-admin@school.edu",
            password="test123",  # pragma: allowlist secret
            user_type=UserTypes.SCHOOL_ADMIN,
            school=school,
            first_name="Second",
            last_name="Admin",
            is_active=is_active,
        )

    def buy(self, user, payment_method="stripe"):
        with patch(SEND), patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            return LicenseSubscriptionService.initiate_overage_purchase(
                self.license_sub,
                user,
                total_blocks=1,
                allocations={str(self.teacher.pk): 1},
                payment_method=payment_method,
                **URLS,
            )

    # Overage purchase

    def test_a_second_admin_can_buy_overage_by_card(self):
        result = self.buy(self.second)
        self.assertEqual(result["action"], "checkout")

    def test_a_second_admin_can_ask_to_pay_offline(self):
        result = self.buy(self.second, payment_method="offline_request")
        self.assertEqual(result["action"], "offline_request_pending")
        self.assertEqual(LicenseOverageOfflineRequest.objects.count(), 1)

    def test_an_admin_of_another_school_is_still_refused(self):
        outsider = self.make_admin("outside", School.objects.create(name="Other"))
        with self.assertRaises(BillingRequestError):
            self.buy(outsider)

    def test_an_inactive_admin_of_the_school_is_still_refused(self):
        sleeping = self.make_admin("sleeping", self.school, is_active=False)
        with self.assertRaises(BillingRequestError):
            self.buy(sleeping)

    def test_a_teacher_of_the_school_is_still_refused(self):
        with self.assertRaises(BillingRequestError):
            self.buy(self.teacher)

    # Credit requests

    def test_a_second_admin_can_decline_a_request(self):
        with patch(SEND):
            cr().decline_request(self.request.pk, self.second, "Budget")
        row = model().objects.get(pk=self.request.pk)
        self.assertEqual((row.status, row.decided_by_id), ("DECLINED", self.second.pk))

    def test_a_second_admin_can_approve_a_request_by_card(self):
        with patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            cr().approve_request(
                self.request.pk, self.second, payment_method="stripe", **URLS
            )
        self.assertEqual(model().objects.get(pk=self.request.pk).status, "APPROVED")

    def test_an_admin_of_another_school_cannot_answer(self):
        outsider = self.make_admin("outside", School.objects.create(name="Other"))
        with self.assertRaises(cr().CreditRequestError):
            cr().decline_request(self.request.pk, outsider, "No")

    def test_an_inactive_admin_cannot_answer(self):
        sleeping = self.make_admin("sleeping", self.school, is_active=False)
        with self.assertRaises(cr().CreditRequestError):
            cr().decline_request(self.request.pk, sleeping, "No")

    def test_a_second_admin_sees_and_counts_the_school_requests(self):
        self.assertEqual(list(cr().visible_to(self.second)), [self.request])
        self.assertEqual(list(cr().answerable_by(self.second)), [self.request])
        api = APIClient()
        api.force_authenticate(self.second)
        with ON:
            reply = api.get(BASE)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(
            [r["id"] for r in reply.data["results"]], [str(self.request.pk)]
        )

    def test_an_admin_of_another_school_sees_nothing(self):
        outsider = self.make_admin("outside", School.objects.create(name="Other"))
        self.assertEqual(list(cr().visible_to(outsider)), [])
        self.assertEqual(list(cr().answerable_by(outsider)), [])

    # W1 (owner 2026-11-30): every active school admin is told.

    def new_request_recipients(self):
        model().objects.filter(pk=self.request.pk).delete()
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                cr().create_request(self.teacher, 2, "More")
        return [
            tuple(c.kwargs["recipient_list"])
            for c in send.call_args_list
            if c.kwargs.get("subject") == "Tess Teacher asked for more credits"
        ]

    def test_both_school_admins_get_the_new_request_email(self):
        self.assertEqual(
            sorted(self.new_request_recipients()),
            sorted([(self.admin.email,), (self.second.email,)]),
        )

    def test_an_admin_of_another_school_is_not_emailed(self):
        outsider = self.make_admin("outside", School.objects.create(name="Other"))
        self.assertNotIn((outsider.email,), self.new_request_recipients())

    def test_an_inactive_admin_of_the_school_is_not_emailed(self):
        sleeping = self.make_admin("sleeping", self.school, is_active=False)
        self.assertNotIn((sleeping.email,), self.new_request_recipients())

    def test_the_named_admin_gets_one_email_not_two(self):
        recipients = self.new_request_recipients()
        self.assertEqual(recipients.count((self.admin.email,)), 1)

    def test_every_admin_gets_the_same_text(self):
        model().objects.filter(pk=self.request.pk).delete()
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                cr().create_request(self.teacher, 2, "More")
        bodies = {
            c.kwargs["message"]
            for c in send.call_args_list
            if c.kwargs.get("subject") == "Tess Teacher asked for more credits"
        }
        self.assertEqual(len(bodies), 1)
