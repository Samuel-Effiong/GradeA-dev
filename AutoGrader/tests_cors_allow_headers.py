"""
Browsers must be allowed to send, and to read, the headers our API uses.

Idempotency-Key:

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

If-Match, ETag and Retry-After (2026-12-31): PATCH /api/v1/lessons/{id}
answers 428 without If-Match, but the preflight did not allow the header, so
no browser could save a lesson. The version to send comes from the ETag of
the read, and our docs tell clients to wait for Retry-After; a browser hides
both unless they are exposed.
4. A preflight for PATCH on a lesson allows if-match, for an allowed origin
   only.
5. A real lesson read exposes ETag; Retry-After is exposed too.
6. Guard: every request header our code reads is allowed by CORS, or is
   listed below as one that browser code does not need to send.

The allowed origin is http://localhost:3000. It is allowed in every
ENVIRONMENT (the local list and the localhost regex), so the test doesn't
depend on the .env.
"""

import re
from pathlib import Path

from corsheaders.defaults import default_headers
from django.apps import apps
from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from lessons import service
from lessons.models import LessonSource
from tags._c1_test_fixtures import World

QUOTE_ROUTE = "/api/v1/submissions-credit-estimate/"
ALLOWED_ORIGIN = "http://localhost:3000"
DISALLOWED_ORIGIN = "https://not-an-allowed-origin.example.com"
LESSON_ROUTE = "/api/v1/lessons/00000000-0000-0000-0000-000000000000"

# Request headers the code reads that browser code does not need to send.
NOT_SENT_BY_BROWSER_CODE = {
    # Set by the proxies in front of the app.
    "x-forwarded-for",
    "x-forwarded-proto",
    "x-real-ip",
    "x-envoy-external-address",
    "cf-connecting-ip",
    # Set by Stripe on its webhook calls.
    "stripe-signature",
    # Optional, for clients that are not browsers: the server makes its own id.
    "x-request-id",
}

# request.headers.get("X"), request.headers["X"], or a constant in place of "X".
HEADERS_READ = re.compile(r"""request\.headers(?:\.get\(|\[)\s*(["']?)([\w-]+)\1""")
META_READ = re.compile(r"""["']HTTP_([A-Z0-9_]+)["']""")
HEADER_CONSTANTS = {"REQUEST_ID_HEADER": "x-request-id"}


def _exposed_headers(response):
    raw = response.headers.get("access-control-expose-headers", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _request_headers_read():
    """{header: files that read it}, from the source of our own apps."""
    base = Path(settings.BASE_DIR).resolve()
    roots = {base / "AutoGrader"}
    for config in apps.get_app_configs():
        path = Path(config.path).resolve()
        if path.parent == base:
            roots.add(path)
    found: dict[str, set[str]] = {}
    for root in roots:
        for source in root.rglob("*.py"):
            name = source.relative_to(base)
            if any(part.startswith(("test", "_c1_test")) for part in name.parts):
                continue
            text = source.read_text(encoding="utf-8")
            # Celery task headers are not HTTP headers.
            text = text.replace("task.request.headers", "")
            headers = [
                HEADER_CONSTANTS.get(header, header)
                for _, header in HEADERS_READ.findall(text)
            ]
            headers += [h.replace("_", "-") for h in META_READ.findall(text)]
            for header in headers:
                found.setdefault(header.lower(), set()).add(str(name))
    return found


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

    def _lesson_preflight(self, origin):
        return self.client.options(
            LESSON_ROUTE,
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="PATCH",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,content-type,if-match",
        )

    def test_lesson_save_preflight_allows_if_match(self):
        response = self._lesson_preflight(ALLOWED_ORIGIN)
        self.assertEqual(
            response.headers.get("access-control-allow-origin"), ALLOWED_ORIGIN
        )
        self.assertIn("PATCH", response.headers["access-control-allow-methods"])
        self.assertIn("if-match", self._allowed_headers(response))

    def test_lesson_save_preflight_refuses_another_origin(self):
        response = self._lesson_preflight(DISALLOWED_ORIGIN)
        self.assertNotIn("access-control-allow-origin", response.headers)
        self.assertNotIn("access-control-allow-headers", response.headers)

    def test_every_request_header_we_read_is_allowed(self):
        read = _request_headers_read()
        # The scan works: it sees the headers we know are read.
        self.assertLessEqual(
            {"if-match", "idempotency-key", "x-request-id", "stripe-signature"},
            set(read),
        )
        allowed = {h.lower() for h in settings.CORS_ALLOW_HEADERS}
        blocked = {
            header: sorted(files)
            for header, files in read.items()
            if header not in allowed | NOT_SENT_BY_BROWSER_CODE
        }
        self.assertEqual(
            blocked,
            {},
            "Browsers cannot send these headers: add them to CORS_ALLOW_HEADERS, "
            "or to NOT_SENT_BY_BROWSER_CODE with the reason.",
        )


@override_settings(LESSONS_ENABLED=True, TAGS_ENABLED=True)
class CorsExposeHeadersTests(TestCase):
    def test_a_lesson_read_exposes_its_etag(self):
        teacher = World().build().teacher
        lesson = service.create_lesson(
            teacher,
            title="Fractions",
            content={"type": "doc", "content": []},
            source=LessonSource.UPLOAD,
        )
        client = APIClient()
        client.force_authenticate(teacher)
        url = f"/api/v1/lessons/{lesson.pk}"

        response = client.get(url, HTTP_ORIGIN=ALLOWED_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["ETag"], '"1"')
        self.assertLessEqual(
            {"etag", "retry-after", "x-request-id"}, _exposed_headers(response)
        )

        response = client.get(url, HTTP_ORIGIN=DISALLOWED_ORIGIN)
        self.assertNotIn("access-control-allow-origin", response.headers)
