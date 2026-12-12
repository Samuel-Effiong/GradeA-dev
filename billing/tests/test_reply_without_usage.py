"""A provider reply with no `usage` returns its credit hold at once (owner,
2026-12-12).

`execute_graded_task` read `response.usage.total_tokens` after the block that
returns the hold had ended, so a call outside a metered unit kept its estimate
reserved until the stale-hold sweep, about 40 minutes later. The call still
fails, and still charges nothing.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings

from ai_processor.models import AICallRecord, CallOutcome
from ai_processor.services import AIProcessor
from billing.holds import metered_unit
from billing.models import AIJob, CreditUsageLog, CreditWallet, SettlementRecord
from billing.testing.holds import ai_ready_teacher, ai_response, call_ai, estimate_for

PROVIDER = "_AIProcessor__ai_model"


def no_usage():
    response = ai_response(500)
    response.usage = None
    return response


def no_total():
    response = ai_response(500)
    response.usage.total_tokens = None
    return response


class ReplyWithoutUsage(TestCase):
    def fails_uncharged(self, email, reply, *, in_unit=False):
        funded = estimate_for() + 10_000
        teacher = ai_ready_teacher(email, funded)
        # AttributeError is what the call raised before; callers still see one.
        with patch.object(AIProcessor, PROVIDER, return_value=reply):
            with self.assertRaises(AttributeError) as caught:
                if in_unit:
                    with metered_unit():
                        call_ai(teacher)
                else:
                    call_ai(teacher)
        wallet = CreditWallet.objects.get(user=teacher)
        self.assertEqual(wallet.reserved_credits, 0, "the hold was not returned")
        self.assertEqual(wallet.total_remaining_credits(), funded)
        self.assertFalse(CreditUsageLog.objects.exists())
        self.assertFalse(SettlementRecord.objects.exists())
        # The call itself stays on record.
        self.assertEqual(AICallRecord.objects.get().outcome, CallOutcome.CHARGE_FAILED)
        return caught.exception

    @override_settings(BILLING_HOLDS_ENABLED=True)
    def test_a_single_calls_hold_is_returned_at_once(self):
        for name, reply in (("usage", no_usage()), ("total", no_total())):
            with self.subTest(missing=name):
                AICallRecord.objects.all().delete()
                self.fails_uncharged(f"nu.{name}@example.com", reply)
                job = AIJob.objects.latest("created_at")
                self.assertEqual(
                    (job.job_type, job.status, job.released_credits),
                    ("SINGLE_CALL", "FAILED", job.reserved_credits),
                )

    @override_settings(BILLING_HOLDS_ENABLED=True)
    def test_inside_a_unit_the_units_own_exit_still_returns_it(self):
        self.fails_uncharged("nu.unit@example.com", no_usage(), in_unit=True)

    @override_settings(BILLING_HOLDS_ENABLED=False)
    def test_with_holds_off_nothing_is_charged(self):
        self.fails_uncharged("nu.off@example.com", no_usage())
        self.assertFalse(AIJob.objects.exists())
