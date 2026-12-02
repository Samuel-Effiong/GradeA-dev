"""D12 (owner 2026-11-30, option A): the Stripe API version is pinned to the
one the code is written against. Owner 2026-12-02 (option B): the pin moved
from 2026-02-25.clover to 2026-05-27.dahlia, the version the live webhook
endpoint sends, keeping stripe 14.4.1. No dahlia change touches a field,
event, call or expand the code uses: clover and dahlia share the invoice
payments layout.

Before: nothing set it. Calls used the stripe library's built-in default
(stripe 14.4.1 sends 2026-02-25.clover), so a library upgrade would change
every request's field shapes without anyone choosing it, and the receipt
client did not pass a version at all.

Now: settings.STRIPE_API_VERSION, set as stripe.api_version where the key is
set (billing/imports.py), passed to both StripeClient instances, and a test
that fails when the library's own default moves, so an upgrade is a decision.
The pin is deliberately ahead of the library default (stripe 14.4.1 defaults
to 2026-02-25.clover).
Webhook payloads use the version configured on the Stripe endpoint, which
the code can't set; a delivery on another version is logged as a WARNING.
"""

import ast
from pathlib import Path
from unittest.mock import patch

import stripe
from django.conf import settings
from django.test import RequestFactory, SimpleTestCase
from stripe._api_version import _ApiVersion

from billing import webhooks
from billing.imports import stripe as configured_stripe

PINNED = "2026-05-27.dahlia"
# stripe 14.4.1's own default API version (stripe/_api_version.py).
LIBRARY_DEFAULT = "2026-02-25.clover"


class PinnedVersionTests(SimpleTestCase):
    def test_the_setting_names_the_version_the_code_is_written_against(self):
        self.assertEqual(settings.STRIPE_API_VERSION, PINNED)

    def test_the_client_sends_the_pinned_version(self):
        self.assertEqual(configured_stripe.api_version, settings.STRIPE_API_VERSION)

    def test_the_library_default_has_not_moved_so_an_upgrade_is_a_decision(self):
        """If this fails, a stripe library upgrade moved its default API
        version. Read that library's migration guide (stripe 15 stops
        StripeObject behaving as a dict) before changing LIBRARY_DEFAULT."""
        self.assertEqual(_ApiVersion.CURRENT, LIBRARY_DEFAULT)

    def test_the_pin_is_a_deliberate_move_ahead_of_the_library_default(self):
        """Owner 2026-12-02: dahlia on stripe 14.4.1, not the library's
        clover. Stripe versions start with their release date."""
        self.assertNotEqual(settings.STRIPE_API_VERSION, LIBRARY_DEFAULT)
        self.assertGreater(settings.STRIPE_API_VERSION[:10], LIBRARY_DEFAULT[:10])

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


class CheckoutSessionUiModeTests(SimpleTestCase):
    """2026-03-25.dahlia renamed Checkout Session ui_mode values (hosted ->
    hosted_page, and so on), and the old values are refused. No Checkout
    Session the app creates sends ui_mode, so Stripe's default applies."""

    APP_DIRS = ("AutoGrader", "billing", "users", "classrooms", "students")

    def app_files(self):
        root = Path(settings.BASE_DIR)
        for name in self.APP_DIRS:
            for path in (root / name).rglob("*.py"):
                parts = set(path.relative_to(root).parts)
                if parts & {"tests", "migrations", "live_qa"} or path.name.startswith(
                    ("test_", "tests_", "tests.py")
                ):
                    continue
                yield path

    def session_creates(self):
        for path in self.app_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "create"
                    and ast.unparse(node.func.value).endswith("checkout.Session")
                ):
                    yield path, node

    def test_the_scan_finds_the_session_creates(self):
        self.assertGreaterEqual(len(list(self.session_creates())), 3)

    def test_no_checkout_session_create_sends_ui_mode(self):
        for path, node in self.session_creates():
            with self.subTest(path=str(path), line=node.lineno):
                self.assertNotIn("ui_mode", {k.arg for k in node.keywords})

    def test_no_app_code_names_ui_mode(self):
        # The creates above take some keywords from dicts built elsewhere.
        for path in self.app_files():
            with self.subTest(path=str(path)):
                self.assertNotIn("ui_mode", path.read_text(encoding="utf-8"))
