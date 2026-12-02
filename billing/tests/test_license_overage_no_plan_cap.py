"""D5 (owner 2026-11-30): school admins have no overage purchase limit.

A license overage purchase is never held to the plan's `max_overage_blocks`
(that cap is for individual plans and is unchanged; billing.tests.
test_overage_cap pins it). Pinned here for every license path: the school
admin's card checkout and offline request, the super admin grant, a credit
request approval, and the checkout completing.

Two other limits (SM rulings 2026-11-30):
- `MAX_BLOCKS_PER_PURCHASE` (1000 per purchase, a typo guard) stays for now,
  pending the owner. Setting it to None lifts it everywhere: one line.
- `CreditWallet.overage_blocks_used` was a smallint, so a license teacher
  past 32,767 blocks in a cycle made the grant fail. Widened to an integer.
"""

from unittest.mock import patch

from billing.errors import BillingRequestError
from billing.license_service import LicenseSubscriptionService
from billing.models import (
    CreditWallet,
    LicenseOverageOfflineRequest,
    LicenseOveragePurchaseIntent,
)
from billing.tests.test_credit_requests import (
    BLOCK,
    CUSTOMER,
    SEND,
    SESSION_CREATE,
    Fixture,
    cr,
    fake_session,
    model,
)

URLS = {"success_url": "https://app.test/ok", "cancel_url": "https://app.test/cancel"}
PLAN_CAP = 2
OVER = 5


class LicenseOverageHasNoPlanCapTests(Fixture):
    def setUp(self):
        self.make_school()
        self.plan.max_overage_blocks = PLAN_CAP
        self.plan.save(update_fields=["max_overage_blocks"])

    def buy(self, user, blocks=OVER, payment_method="stripe"):
        with patch(SEND), patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            with self.captureOnCommitCallbacks(execute=True):
                return LicenseSubscriptionService.initiate_overage_purchase(
                    self.license_sub,
                    user,
                    total_blocks=blocks,
                    allocations={str(self.teacher.pk): blocks},
                    payment_method=payment_method,
                    **URLS,
                )

    def test_the_school_admin_can_buy_past_the_plan_cap_by_card(self):
        self.assertEqual(self.buy(self.admin)["action"], "checkout")
        intent = LicenseOveragePurchaseIntent.objects.get()
        self.assertEqual(intent.total_blocks, OVER)

    def test_the_checkout_completing_grants_every_block(self):
        self.buy(self.admin)
        self.complete(LicenseOveragePurchaseIntent.objects.get())
        self.assertEqual(self.overage_credits(self.teacher), OVER * BLOCK)

    def test_the_school_admin_can_ask_to_pay_offline_past_the_plan_cap(self):
        self.buy(self.admin, payment_method="offline_request")
        self.assertEqual(LicenseOverageOfflineRequest.objects.get().total_blocks, OVER)

    def test_the_super_admin_can_grant_past_the_plan_cap(self):
        self.assertEqual(self.buy(self.super_admin)["action"], "granted")
        self.assertEqual(self.overage_credits(self.teacher), OVER * BLOCK)

    def test_a_credit_request_can_be_approved_past_the_plan_cap(self):
        request = self.new_request(blocks=OVER)
        with patch(CUSTOMER, return_value="cus_cr"), patch(
            SESSION_CREATE, return_value=fake_session()
        ):
            cr().approve_request(
                request.pk, self.admin, blocks=OVER, payment_method="stripe", **URLS
            )
        row = model().objects.get(pk=request.pk)
        self.assertEqual((row.status, row.approved_blocks), ("APPROVED", OVER))

    def test_repeat_purchases_are_not_capped_per_cycle(self):
        for _ in range(3):
            self.buy(self.super_admin)
        self.assertEqual(self.overage_credits(self.teacher), 3 * OVER * BLOCK)

    # The per-purchase typo guard

    def test_the_per_purchase_guard_still_stops_a_typo(self):
        limit = LicenseSubscriptionService.MAX_BLOCKS_PER_PURCHASE
        assert limit is not None  # the guard is on by default (int | None)
        with self.assertRaises(BillingRequestError):
            self.buy(self.super_admin, blocks=limit + 1)

    def test_setting_the_guard_to_none_lifts_it(self):
        with patch.object(LicenseSubscriptionService, "MAX_BLOCKS_PER_PURCHASE", None):
            self.assertEqual(
                self.buy(self.super_admin, blocks=1001)["action"], "granted"
            )

    # The block counter

    def test_a_teacher_past_32767_blocks_in_a_cycle_still_gets_the_grant(self):
        wallet = CreditWallet.objects.get(user=self.teacher)
        CreditWallet.objects.filter(pk=wallet.pk).update(overage_blocks_used=32_760)
        self.buy(self.super_admin, blocks=10)
        wallet.refresh_from_db()
        self.assertEqual(wallet.overage_blocks_used, 32_770)
