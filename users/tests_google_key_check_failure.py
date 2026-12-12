"""Google sign-in when our server cannot check the ID token with Google
(owner 2026-12-12): the existing neutral refusal and one audit event, never a
500.

Checking a token downloads Google's signing keys. google-auth reports a failed
download as TransportError, which is not a ValueError, so it escaped the view.
The real library runs here; only its HTTP layer is stood in, so Google is
never called.
"""

from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.enums import AuditOutcome, ErrorClass
from audit.models import AuditEvent
from users.views import GOOGLE_NO_SIGN_IN, GOOGLE_SIGN_IN_FAILED

LOCMEM_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
PROVIDER_TEXT = "HTTPSConnectionPool(host='www.googleapis.com', port=443): refused"
FAKE_TOKEN = "fake-id-token"  # pragma: allowlist secret


def http_response(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


@override_settings(CACHES=LOCMEM_CACHE)
class GoogleKeyCheckFailureTests(APITestCase):
    def setUp(self):
        self.client.raise_request_exception = False

    def sign_in(self, keys=None, keys_error=None, exchange=None):
        """One sign-in. `keys` / `keys_error` is Google's answer to the key
        download, `exchange` its answer to the code exchange."""
        cache.clear()  # one post a minute
        self.addCleanup(cache.clear)
        AuditEvent.objects.all()._raw_delete(AuditEvent.objects.db)
        if exchange is None:
            exchange = http_response(200, b'{"id_token": "%s"}' % FAKE_TOKEN.encode())
        with patch("requests.post", return_value=exchange), patch(
            "requests.Session.request", return_value=keys, side_effect=keys_error
        ):
            return self.client.post(
                reverse("auth-google-auth"), {"code": "a-code"}, format="json"
            )

    def assert_refused(self, response, text, reason, error_class):
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertEqual(str(response.data["detail"]), text)
        event = AuditEvent.objects.get()
        self.assertEqual(event.outcome, AuditOutcome.FAILURE)
        self.assertEqual(event.reason_code, reason)
        self.assertEqual(event.error_class, error_class)

    def assert_could_not_check(self, response):
        self.assert_refused(
            response,
            GOOGLE_SIGN_IN_FAILED,
            "GOOGLE_EXCHANGE_FAILED",
            ErrorClass.PROVIDER,
        )

    def assert_bad_token(self, response):
        self.assert_refused(
            response, GOOGLE_NO_SIGN_IN, "GOOGLE_TOKEN_INVALID", ErrorClass.USER
        )

    def test_google_unreachable_for_the_key_download(self):
        for error in (requests.ConnectionError, requests.ReadTimeout):
            with self.subTest(error=error.__name__):
                self.assert_could_not_check(
                    self.sign_in(keys_error=error(PROVIDER_TEXT))
                )

    def test_google_answers_the_key_download_with_an_error(self):
        self.assert_could_not_check(self.sign_in(keys=http_response(503, b"")))

    def test_the_failure_is_logged_by_class_and_frames_only(self):
        with self.assertLogs("users.views", level="ERROR") as logs:
            self.sign_in(keys_error=requests.ConnectionError(PROVIDER_TEXT))
        self.assertEqual(len(logs.records), 1)
        self.assertIsNone(logs.records[0].exc_info)
        line = logs.records[0].getMessage()
        self.assertIn("error=TransportError", line)
        for hidden in (PROVIDER_TEXT, "googleapis", FAKE_TOKEN):
            self.assertNotIn(hidden, line)

    def test_a_bad_token_keeps_its_own_answer(self):
        self.assert_bad_token(self.sign_in(keys=http_response(200, b"{}")))

    def test_a_wrong_issuer_is_a_bad_token(self):
        """google-auth raises its base error for this one, not a ValueError."""
        with patch(
            "google.oauth2.id_token.verify_token",
            return_value={"iss": "https://evil.example"},
        ):
            self.assert_bad_token(self.sign_in())

    def test_a_code_exchange_answer_that_is_not_json(self):
        self.assert_could_not_check(
            self.sign_in(exchange=http_response(200, b"<html>busy</html>"))
        )
