"""
A browser must be allowed to send Idempotency-Key cross-origin.

POST /api/v1/submissions-credit-estimate/ (the upload quote route) documents
an optional Idempotency-Key header. The beta teacher app sends it, so the
browser first asks in a preflight whether the header is allowed. The
django-cors-headers defaults do not list it, so the preflight reply left it
out and the browser blocked the POST (owner report, 2026-12-11).

Covered here:
1. A preflight asking for idempotency-key gets it back in
   access-control-allow-headers.
2. Every library default header is still allowed.
3. An origin that is not allowed still gets no access-control-allow-origin.

The allowed origin is http://localhost:3000. It is allowed in every
ENVIRONMENT (the local list and the localhost regex), so the test doesn't
depend on the .env.
"""

from corsheaders.defaults import default_headers
from django.test import SimpleTestCase

QUOTE_ROUTE = "/api/v1/submissions-credit-estimate/"
ALLOWED_ORIGIN = "http://localhost:3000"
DISALLOWED_ORIGIN = "https://not-an-allowed-origin.example.com"


class CorsAllowHeadersTests(SimpleTestCase):
    def _preflight(self, origin, request_headers):
        return self.client.options(
            QUOTE_ROUTE,
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS=request_headers,
        )

    @staticmethod
    def _allowed_headers(response):
        raw = response.headers.get("access-control-allow-headers", "")
        return {h.strip().lower() for h in raw.split(",") if h.strip()}

    def test_preflight_allows_idempotency_key(self):
        response = self._preflight(
            ALLOWED_ORIGIN, "authorization,content-type,idempotency-key"
        )
        self.assertEqual(
            response.headers.get("access-control-allow-origin"), ALLOWED_ORIGIN
        )
        self.assertIn("idempotency-key", self._allowed_headers(response))

    def test_library_default_headers_are_still_allowed(self):
        response = self._preflight(ALLOWED_ORIGIN, "authorization,content-type")
        allowed = self._allowed_headers(response)
        for header in default_headers:
            with self.subTest(header=header):
                self.assertIn(header.lower(), allowed)

    def test_disallowed_origin_gets_no_allow_origin(self):
        response = self._preflight(
            DISALLOWED_ORIGIN, "authorization,content-type,idempotency-key"
        )
        self.assertNotIn("access-control-allow-origin", response.headers)
