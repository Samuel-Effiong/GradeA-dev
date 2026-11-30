"""D12 (owner 2026-11-30, option A): the Stripe API version is pinned to the
one the code is written against, 2026-02-25.clover.

Before: nothing set it. Calls used the stripe library's built-in default
(stripe 14.4.1 sends 2026-02-25.clover), so a library upgrade would change
every request's field shapes without anyone choosing it, and the receipt
client did not pass a version at all.

Now: settings.STRIPE_API_VERSION, set as stripe.api_version where the key is
set (billing/imports.py), passed to both StripeClient instances, and a test
that fails when the library's own default moves, so an upgrade is a decision.
Webhook payloads use the version configured on the Stripe endpoint, which
the code can't set; a delivery on another version is logged as a WARNING.
"""

from unittest.mock import patch

import stripe
from django.conf import settings
from django.test import RequestFactory, SimpleTestCase
from stripe._api_version import _ApiVersion

from billing import webhooks
from billing.imports import stripe as configured_stripe

PINNED = "2026-02-25.clover"


class PinnedVersionTests(SimpleTestCase):
    def test_the_setting_names_the_version_the_code_is_written_against(self):
        self.assertEqual(settings.STRIPE_API_VERSION, PINNED)

    def test_the_client_sends_the_pinned_version(self):
        self.assertEqual(configured_stripe.api_version, settings.STRIPE_API_VERSION)

    def test_the_library_default_still_matches_so_an_upgrade_is_a_decision(self):
        """If this fails, a stripe library upgrade moved its default API
        version. Check the field shapes the code reads (invoice payments,
        charge links) before moving STRIPE_API_VERSION."""
        self.assertEqual(_ApiVersion.CURRENT, settings.STRIPE_API_VERSION)

    def test_the_receipt_client_sends_the_pinned_version(self):
        from billing.receipts import _receipt_stripe_client

        with patch.object(stripe, "StripeClient") as client:
            _receipt_stripe_client()
        self.assertEqual(
            client.call_args.kwargs["stripe_version"], settings.STRIPE_API_VERSION
        )

    def test_the_license_client_sends_the_pinned_version(self):
        from billing.license_stripe_mutation import _client

        with patch.object(stripe, "StripeClient") as client:
            _client(5.0)
        self.assertEqual(
            client.call_args.kwargs["stripe_version"], settings.STRIPE_API_VERSION
        )


class WebhookVersionWarningTests(SimpleTestCase):
    def event(self, version):
        return {"id": "evt_v", "type": "charge.refunded", "api_version": version}

    def test_a_delivery_on_another_version_is_a_warning(self):
        with self.assertLogs("billing.webhooks", "WARNING") as logs:
            webhooks.warn_if_api_version_differs(self.event("2024-06-20"))
        self.assertIn("2024-06-20", logs.output[0])
        self.assertIn(PINNED, logs.output[0])

    def test_a_delivery_on_the_pinned_version_is_quiet(self):
        with self.assertNoLogs("billing.webhooks", "WARNING"):
            webhooks.warn_if_api_version_differs(self.event(PINNED))

    def test_a_delivery_with_no_version_is_quiet(self):
        with self.assertNoLogs("billing.webhooks", "WARNING"):
            webhooks.warn_if_api_version_differs({"id": "evt_v", "type": "x"})

    def test_the_webhook_view_checks_every_delivery(self):
        request = RequestFactory().post(
            "/stripe/webhook", data=b"{}", content_type="application/json"
        )
        with patch.object(
            webhooks.stripe.Webhook,
            "construct_event",
            return_value=self.event("2024-06-20"),
        ), patch.object(webhooks, "_record_and_dispatch") as dispatch:
            dispatch.return_value = webhooks.HttpResponse(status=200)
            with self.assertLogs("billing.webhooks", "WARNING"):
                webhooks.stripe_webhook(request)
        dispatch.assert_called_once()
