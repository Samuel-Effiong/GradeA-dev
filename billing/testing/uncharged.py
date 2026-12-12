"""What the "a failed AI call is not charged" tests share (owner, 2026-12-13;
NFR-CRD-04): a funded user, scripted provider replies, and the charge check.
Only the provider call is replaced, so holds, charges and refunds are real.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

from rest_framework.test import APITestCase

from ai_processor.services import AIProcessor
from billing.models import AIJob, CreditUsageLog, CreditWallet
from billing.testing.holds import fund

if TYPE_CHECKING:
    _Case = APITestCase
else:
    _Case = object

FUNDED = 10_000_000


def reply(content, tokens):
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(
        model="model-x",
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(total_tokens=tokens),
    )


class UnchargedMixin(_Case):
    """Each concrete class sets BILLING_HOLDS_ENABLED and `holds_on`."""

    holds_on: bool

    def fund(self, user):
        """Credits, and the plan check passed (it is not what is tested)."""
        fund(user, FUNDED)
        access = patch(
            "ai_processor.services.can_user_access_ai", return_value=(True, "")
        )
        access.start()
        self.addCleanup(access.stop)

    @contextmanager
    def provider(self, *replies):
        """Exactly these replies (or raised errors), each used."""
        with patch.object(
            AIProcessor, "_AIProcessor__ai_model", side_effect=list(replies)
        ) as model:
            yield model
        self.assertEqual(model.call_count, len(replies), "provider calls")

    def assertSpent(self, user, *amounts):
        """Only `amounts` stand as charges; every other credit is spendable."""
        wallet = CreditWallet.objects.get(user=user)
        logs = CreditUsageLog.objects.filter(wallet=wallet)
        kept = sum(log.amount for log in logs if not log.is_refunded)
        self.assertEqual(kept, sum(amounts))
        self.assertEqual(wallet.total_remaining_credits(), FUNDED - sum(amounts))
        self.assertEqual(wallet.reserved_credits, 0, "a hold was left")
        if self.holds_on:
            self.assertFalse(logs.filter(is_refunded=True).exists())
            self.assertFalse(
                AIJob.objects.filter(wallet=wallet)
                .exclude(status__in=("SETTLED", "FAILED"))
                .exists()
            )
