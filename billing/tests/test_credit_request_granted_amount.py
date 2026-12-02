"""A granted credit request states and records the blocks the teacher was
actually given (beta bug fix, owner 2026-11-30).

Before:
1. The "credits added" email (W2) always quoted requested_blocks, so a
   request for 2 answered with 5 told the teacher "2 credit blocks".
2. A request granted while PENDING (the unlinked sweep or a failed approve
   put it back, then the earlier purchase completed and matched it by
   credit_request_id) went to GRANTED with approved_blocks still empty.

Now the grant hook takes the teacher's blocks from the purchase itself (the
checkout intent's or the offline request's allocations, or the super admin
grant's own numbers), fills an empty approved_blocks with it, and the email
quotes it. The email wording is unchanged; only the number is.
"""

from unittest.mock import patch

from django.urls import reverse
from rest_framework.test import APIClient

from audit.enums import AuditAction
from audit.models import AuditEvent
from billing.license_service import LicenseSubscriptionService
from billing.models import (
    LicenseOverageOfflineRequest,
    LicenseOveragePurchaseIntent,
    SchoolCreditAllocation,
)
from billing.tests.test_credit_requests import (
    BASE,
    BLOCK,
    CUSTOMER,
    ON,
    PRICE,
    SEND,
    SESSION_CREATE,
    Fixture,
    cr,
    fake_session,
    model,
)

URLS = {"success_url": "https://app.test/ok", "cancel_url": "https://app.test/cancel"}


def granted_messages(send):
    return [
        c.kwargs["message"]
        for c in send.call_args_list
        if c.kwargs.get("subject") == "Your extra credits are ready"
    ]


def w2(admin, n):
    return f"{admin} approved your request. {n} credit blocks have been added to your account."


class GrantedAmountTests(Fixture):
    def setUp(self):
        self.make_school()
        self.request = self.new_request(blocks=2)

    def row(self):
        return model().objects.get(pk=self.request.pk)

    def card(self, blocks=None):
        with patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            cr().approve_request(
                self.request.pk,
                self.admin,
                blocks=blocks,
                payment_method="stripe",
                **URLS,
            )
        return LicenseOveragePurchaseIntent.objects.get()

    def offline(self, blocks=None):
        with patch(SEND):
            cr().approve_request(
                self.request.pk,
                self.admin,
                blocks=blocks,
                payment_method="offline_request",
            )
        return LicenseOverageOfflineRequest.objects.get()

    def approve_offline(self, offline, blocks):
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService.approve_overage_offline_request(
                    offline,
                    self.super_admin,
                    amount_confirmed_cents=blocks * PRICE,
                )
        return send

    # Bug 1: the email quotes what was given.

    def test_card_approved_with_more_than_asked_emails_the_number_given(self):
        intent = self.card(blocks=5)
        send, _, _ = self.complete(intent)
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 5)])

    def test_card_approved_with_fewer_than_asked_emails_the_number_given(self):
        intent = self.card(blocks=1)
        send, _, _ = self.complete(intent)
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 1)])

    def test_super_admin_grant_emails_the_number_given(self):
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                cr().approve_request(self.request.pk, self.super_admin, blocks=3)
        self.assertEqual(granted_messages(send), [w2("Root Team", 3)])

    def test_offline_approval_emails_the_number_given(self):
        offline = self.offline(blocks=4)
        send = self.approve_offline(offline, 4)
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 4)])

    @ON
    def test_purchase_overage_answer_emails_the_number_given(self):
        with patch(SEND), patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            cr().answer_from_purchase(
                self.request.pk,
                self.admin,
                license_id=self.license_sub.pk,
                allocations={str(self.teacher.pk): 6},
                **URLS,
            )
        send, _, _ = self.complete(LicenseOveragePurchaseIntent.objects.get())
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 6)])

    def test_asked_and_given_the_same_still_emails_that_number(self):
        send, _, _ = self.complete(self.card())
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 2)])

    # Bug 2: granted while PENDING records the blocks given.

    def put_back_to_waiting(self):
        """What the unlinked sweep (or step 3 of a failed approve) does:
        PENDING, approved_blocks cleared, nothing linked."""
        cr()._back_to_waiting(self.request.pk)
        row = self.row()
        self.assertEqual((row.status, row.approved_blocks), ("PENDING", None))

    def test_card_paid_after_the_request_went_back_to_waiting(self):
        intent = self.card(blocks=5)
        self.put_back_to_waiting()
        send, _, _ = self.complete(intent)
        row = self.row()
        self.assertEqual((row.status, row.approved_blocks), ("GRANTED", 5))
        self.assertEqual(row.requested_blocks, 2)
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 5)])

    def test_offline_approved_after_the_request_went_back_to_waiting(self):
        offline = self.offline(blocks=3)
        model().objects.filter(pk=self.request.pk).update(
            status="PENDING", approved_blocks=None, offline_request=None
        )
        send = self.approve_offline(offline, 3)
        row = self.row()
        self.assertEqual((row.status, row.approved_blocks), ("GRANTED", 3))
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 3)])

    def test_super_admin_grant_on_a_pending_request_records_its_number(self):
        """The grant path matched by credit_request_id on a PENDING row (the
        crash between approve's steps 1 and 4, then a retried grant)."""
        allocation = cr()._active_allocation(self.teacher.pk)
        self.assertIsNotNone(allocation)
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                LicenseSubscriptionService._grant_overage_offline(
                    self.license_sub,
                    performed_by=self.super_admin,
                    total_blocks=4,
                    allocations={str(self.teacher.pk): 4},
                    credit_request_id=self.request.pk,
                )
        row = self.row()
        self.assertEqual((row.status, row.approved_blocks), ("GRANTED", 4))
        self.assertEqual(granted_messages(send), [w2("Root Team", 4)])

    def test_a_value_already_set_that_matches_is_kept(self):
        self.complete(self.card(blocks=5))
        self.assertEqual(self.row().approved_blocks, 5)

    def test_a_late_paid_earlier_purchase_overwrites_a_different_value(self):
        """Approved 5 (intent A), put back to waiting, re-approved 3 (intent
        B), then A is paid: the teacher got 5, so the record says 5 (SM
        ruling, option a, 2026-11-30)."""
        first = self.card(blocks=5)
        self.put_back_to_waiting()
        with patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session("cs_b")
        ):
            cr().approve_request(
                self.request.pk, self.admin, blocks=3, payment_method="stripe", **URLS
            )
        self.assertEqual(self.row().approved_blocks, 3)
        send, _, _ = self.complete(first)
        row = self.row()
        self.assertEqual((row.status, row.approved_blocks), ("GRANTED", 5))
        self.assertEqual(row.purchase_intent_id, first.pk)
        self.assertEqual(self.overage_credits(self.teacher), 5 * BLOCK)
        self.assertEqual(granted_messages(send), [w2("Ada Admin", 5)])

    # The audit event for "granted" records the blocks given.

    def granted_event(self):
        events = AuditEvent.objects.filter(
            action=AuditAction.CREDIT_REQUEST_DECIDE,
            target_id=self.request.pk,
            metadata__decision="granted",
        )
        self.assertEqual(events.count(), 1)
        return events.get()

    def test_the_granted_audit_event_records_given_and_asked(self):
        self.complete(self.card(blocks=5))
        metadata = self.granted_event().metadata
        self.assertEqual((metadata["blocks"], metadata["requested_blocks"]), (5, 2))

    def test_the_granted_audit_event_after_a_late_payment(self):
        intent = self.card(blocks=5)
        self.put_back_to_waiting()
        self.complete(intent)
        metadata = self.granted_event().metadata
        self.assertEqual((metadata["blocks"], metadata["requested_blocks"]), (5, 2))

    def test_the_activity_log_shows_the_granted_event_with_both_numbers(self):
        self.complete(self.card(blocks=5))
        event = self.granted_event()
        api = APIClient()
        api.force_authenticate(self.super_admin)
        reply = api.get(
            reverse("super-admin-audit-events"), {"target_id": str(self.request.pk)}
        )
        self.assertEqual(reply.status_code, 200, reply.content[:300])
        rows = reply.data["results"]
        mine = [r for r in rows if str(r["id"]) == str(event.pk)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["target_label"], "Credit request")
        self.assertEqual(mine[0]["metadata"]["blocks"], 5)
        self.assertEqual(mine[0]["metadata"]["requested_blocks"], 2)

    def test_create_and_decline_events_keep_only_the_blocks_asked_for(self):
        with patch(SEND):
            cr().decline_request(self.request.pk, self.admin, "Budget")
        events = AuditEvent.objects.filter(target_id=self.request.pk)
        self.assertEqual(events.count(), 2)
        for event in events:
            self.assertEqual(event.metadata["blocks"], 2)
            self.assertNotIn("requested_blocks", event.metadata)

    def test_a_skipped_teacher_closes_with_the_value_untouched(self):
        intent = self.card(blocks=5)
        self.put_back_to_waiting()
        SchoolCreditAllocation.objects.filter(user=self.teacher).update(is_active=False)
        self.complete(intent)
        row = self.row()
        self.assertEqual(row.status, "CLOSED")
        self.assertIsNone(row.approved_blocks)

    # The admin list shows the corrected number, nothing else changes.

    def test_the_admin_list_shows_the_blocks_given(self):
        intent = self.card(blocks=5)
        self.put_back_to_waiting()
        self.complete(intent)
        api = APIClient()
        api.force_authenticate(self.admin)
        with ON:
            reply = api.get(BASE)
        self.assertEqual(reply.status_code, 200)
        rows = reply.data["results"]
        mine = [r for r in rows if r["id"] == str(self.request.pk)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(
            (
                mine[0]["status"],
                mine[0]["requested_blocks"],
                mine[0]["approved_blocks"],
            ),
            ("GRANTED", 2, 5),
        )


class OtherEmailsKeepTheRequestedNumberTests(Fixture):
    """Declined and closed name the request ("your request for {n}"), which
    is what the teacher asked for; they stay on requested_blocks."""

    def setUp(self):
        self.make_school()
        self.request = self.new_request(blocks=2)

    def test_declined_names_the_blocks_asked_for(self):
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                cr().decline_request(self.request.pk, self.admin, "Budget")
        self.assertEqual(
            send.call_args.kwargs["message"],
            'Ada Admin declined your request for 2 credit blocks. Their reason: "Budget".',
        )

    def test_closed_after_approval_names_the_blocks_asked_for(self):
        with patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            cr().approve_request(
                self.request.pk, self.admin, blocks=5, payment_method="stripe", **URLS
            )
        with patch(SEND) as send:
            with self.captureOnCommitCallbacks(execute=True):
                cr().close_request(self.request.pk, cr().TEACHER_LEFT)
        self.assertEqual(
            send.call_args.kwargs["message"],
            "Your request for 2 credit blocks was closed because you are no "
            "longer on CR School's license.",
        )
