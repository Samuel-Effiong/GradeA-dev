"""D11 (owner 2026-11-30, option A): `manage.py replay_stripe_events --apply`
claims an event the way the live webhook path does, so a replayed event can't
run twice.

Before: the command called the handler straight from a FAILED row, then wrote
SUCCEEDED or FAILED with no fence. A Stripe redelivery arriving meanwhile
claims FAILED rows too (`_claim_stripe_event`), so both ran the handler.

Now: FAILED -> PROCESSING with a fresh token in one conditional UPDATE, then
`webhooks._run_handler_inline`, which marks the handler started and settles
the row fenced on that token. A lost claim is skipped. The automatic replay's
own attempt counter is not touched by a manual run.
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from billing import webhooks
from billing.management.commands.replay_stripe_events import Command
from billing.models import StripeEvent, StripeEventStatus

EVENT_TYPE = "test.replay_command"


class ReplayCommandClaimsTests(TestCase):
    def setUp(self):
        self.row = StripeEvent.objects.create(
            stripe_event_id="evt_replay_1",
            event_type=EVENT_TYPE,
            payload={"object": {"id": "obj_1"}},
            status=StripeEventStatus.FAILED,
            claimed_at=timezone.now() - timedelta(hours=1),
            attempts=1,
            last_error="boom",
        )
        self.handler = MagicMock()
        handlers = patch.dict(webhooks._EVENT_HANDLERS, {EVENT_TYPE: self.handler})
        handlers.start()
        self.addCleanup(handlers.stop)

    def run_command(self, apply=True):
        out, err = StringIO(), StringIO()
        call_command(
            "replay_stripe_events",
            event_id="evt_replay_1",
            apply=apply,
            stdout=out,
            stderr=err,
        )
        return out.getvalue() + err.getvalue()

    def fresh(self):
        return StripeEvent.objects.get(pk=self.row.pk)

    def test_a_replay_runs_the_handler_once_and_settles_the_row(self):
        self.run_command()
        self.handler.assert_called_once_with({"id": "obj_1"})
        row = self.fresh()
        self.assertEqual(row.status, StripeEventStatus.SUCCEEDED)
        self.assertEqual(row.last_error, "")
        self.assertEqual(row.attempts, 2)
        self.assertIsNotNone(row.handler_started_at)

    def test_the_row_is_claimed_while_the_handler_runs(self):
        seen = {}

        def look(obj):
            row = self.fresh()
            seen["status"] = row.status
            seen["claimed_at"] = row.claimed_at

        self.handler.side_effect = look
        self.run_command()
        self.assertEqual(seen["status"], StripeEventStatus.PROCESSING)
        self.assertGreater(seen["claimed_at"], self.row.claimed_at)

    def test_an_event_another_delivery_has_claimed_is_skipped(self):
        """The command listed the row as FAILED; a redelivery claimed it
        before the command got to it."""
        token = timezone.now()
        StripeEvent.objects.filter(pk=self.row.pk).update(
            status=StripeEventStatus.PROCESSING, claimed_at=token
        )
        with patch.object(Command, "_select_events", return_value=[self.row]):
            output = self.run_command()
        self.handler.assert_not_called()
        row = self.fresh()
        self.assertEqual(
            (row.status, row.claimed_at), (StripeEventStatus.PROCESSING, token)
        )
        self.assertIn("SKIP", output)

    def test_a_failing_handler_leaves_the_row_failed_with_its_error(self):
        self.handler.side_effect = RuntimeError("still broken")
        output = self.run_command()
        row = self.fresh()
        self.assertEqual(row.status, StripeEventStatus.FAILED)
        self.assertIn("still broken", row.last_error)
        self.assertIn("FAILED AGAIN", output)

    def test_a_late_settle_does_not_overwrite_a_newer_claim(self):
        """The handler outlived its claim, which a redelivery took over."""
        newer = timezone.now() + timedelta(minutes=5)

        def stolen(obj):
            StripeEvent.objects.filter(pk=self.row.pk).update(claimed_at=newer)

        self.handler.side_effect = stolen
        self.run_command()
        row = self.fresh()
        self.assertEqual(
            (row.status, row.claimed_at), (StripeEventStatus.PROCESSING, newer)
        )

    def test_a_manual_replay_does_not_use_up_an_automatic_attempt(self):
        self.run_command()
        self.assertEqual(self.fresh().auto_replay_attempts, 0)

    def test_a_dry_run_claims_nothing(self):
        self.run_command(apply=False)
        self.handler.assert_not_called()
        row = self.fresh()
        self.assertEqual(row.status, StripeEventStatus.FAILED)
        self.assertEqual(row.attempts, 1)
