"""GET billing/credit-requests is always paginated (owner, 2026-12-02, option
A): {count, next, previous, results}, 20 a page, page_size up to 100, newest
first with the id as the tie-break. Who sees what does not change.
"""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from billing.tests.test_credit_request_email_hide_approve import generated_schema
from billing.tests.test_credit_requests import BASE, ON, Fixture, model
from classrooms.models import School
from users.models import CustomUser, UserTypes


@ON
class CreditRequestPaginationTests(Fixture):
    def setUp(self):
        self.make_school()

    def rows(self, n, teacher=None, status="DECLINED", when=None):
        """`n` answered requests (a teacher may have only one open), all made
        at `when`, or one minute apart."""
        made = [
            model().objects.create(
                teacher=teacher or self.teacher,
                license_subscription=self.license_sub,
                requested_blocks=1,
                status=status,
                decided_by=self.admin,
            )
            for _ in range(n)
        ]
        now = timezone.now()
        for i, row in enumerate(made):
            row.created_at = when or now - timedelta(minutes=i)
        model().objects.bulk_update(made, ["created_at"])
        return made

    def get(self, user, params=None):
        api = APIClient()
        api.force_authenticate(user)
        return api.get(BASE, params or {})

    def ids(self, reply):
        self.assertEqual(reply.status_code, 200, reply.content)
        return [row["id"] for row in reply.data["results"]]

    def test_twenty_a_page_by_default_newest_first(self):
        made = self.rows(23)
        reply = self.get(self.admin)
        self.assertEqual(set(reply.data), {"count", "next", "previous", "results"})
        self.assertEqual(reply.data["count"], 23)
        self.assertEqual(self.ids(reply), [str(r.pk) for r in made[:20]])
        self.assertIsNone(reply.data["previous"])
        second = self.get(self.admin, {"page": 2})
        self.assertEqual(self.ids(second), [str(r.pk) for r in made[20:]])
        self.assertIsNone(second.data["next"])
        self.assertIsNotNone(second.data["previous"])

    def test_no_requests_is_an_empty_page(self):
        reply = self.get(self.admin)
        self.assertEqual(
            dict(reply.data),
            {"count": 0, "next": None, "previous": None, "results": []},
        )

    def test_page_size_is_capped_at_one_hundred(self):
        self.rows(101)
        self.assertEqual(len(self.ids(self.get(self.admin, {"page_size": 5}))), 5)
        capped = self.get(self.admin, {"page_size": 500})
        self.assertEqual(len(self.ids(capped)), 100)
        self.assertEqual(capped.data["count"], 101)

    def test_the_status_filter_comes_first_and_stays_in_the_links(self):
        declined = self.rows(5)
        self.rows(4, status="WITHDRAWN")
        reply = self.get(self.admin, {"status": "DECLINED", "page_size": 2, "page": 2})
        self.assertEqual(reply.data["count"], 5)
        self.assertEqual(self.ids(reply), [str(r.pk) for r in declined[2:4]])
        for link in ("next", "previous"):
            query = parse_qs(urlsplit(reply.data[link]).query)
            self.assertEqual(query["status"], ["DECLINED"], link)
            self.assertEqual(query["page_size"], ["2"], link)
        api = APIClient()
        api.force_authenticate(self.admin)
        self.assertEqual(self.ids(api.get(reply.data["next"])), [str(declined[4].pk)])

    def test_an_unknown_status_is_still_a_400(self):
        reply = self.get(self.admin, {"status": "NOPE"})
        self.assertEqual(reply.status_code, 400)

    def test_a_page_past_the_end_is_404(self):
        self.rows(3)
        for page in ("2", "x", "0"):
            with self.subTest(page=page):
                self.assertEqual(self.get(self.admin, {"page": page}).status_code, 404)

    def test_requests_made_at_the_same_time_are_never_repeated_or_lost(self):
        made = self.rows(25, when=timezone.now())
        seen = []
        for page in range(1, 6):
            seen += self.ids(self.get(self.admin, {"page": page, "page_size": 5}))
        # The id breaks the tie, so the whole order is fixed.
        self.assertEqual(seen, sorted((str(r.pk) for r in made), reverse=True))

    def test_each_role_pages_only_what_it_may_see(self):
        mine = self.rows(3)
        others = self.rows(2, teacher=self.other)
        everyone = {str(r.pk) for r in mine + others}
        stranger = CustomUser.objects.create_user(
            email="cr-page-stranger@else.edu",
            password="test123",  # pragma: allowlist secret
            user_type=UserTypes.SCHOOL_ADMIN,
            school=School.objects.create(name="Else page"),
        )
        second_admin = CustomUser.objects.create_user(
            email="cr-page-second@school.edu",
            password="test123",  # pragma: allowlist secret
            user_type=UserTypes.SCHOOL_ADMIN,
            school=self.school,
            is_active=True,
        )
        for user, expected in (
            (self.teacher, {str(r.pk) for r in mine}),
            (self.other, {str(r.pk) for r in others}),
            (self.admin, everyone),
            (second_admin, everyone),
            (self.super_admin, everyone),
            (stranger, set()),
        ):
            with self.subTest(user=user.email):
                reply = self.get(user)
                self.assertEqual(set(self.ids(reply)), expected)
                self.assertEqual(reply.data["count"], len(expected))

    def test_the_number_of_queries_does_not_grow_with_the_page(self):
        self.rows(2)
        self.get(self.admin)  # the first call also makes one-off queries
        with CaptureQueriesContext(connection) as few:
            self.get(self.admin)
        self.rows(15, teacher=self.other)
        with CaptureQueriesContext(connection) as many:
            self.assertEqual(len(self.ids(self.get(self.admin))), 17)
        self.assertEqual(len(many), len(few))

    def test_the_generated_schema_shows_the_page(self):
        schema = generated_schema()
        operation = schema["paths"][BASE]["get"]
        self.assertEqual(
            {p["name"] for p in operation["parameters"] if p["in"] == "query"},
            {"page", "page_size", "status"},
        )
        body = operation["responses"]["200"]["content"]["application/json"]["schema"]
        page = schema["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(
            set(page["properties"]), {"count", "next", "previous", "results"}
        )
        self.assertEqual(
            page["properties"]["results"]["items"]["$ref"],
            "#/components/schemas/CreditRequest",
        )
        counts = schema["paths"][f"{BASE}/counts"]["get"]
        self.assertEqual(counts.get("parameters", []), [])


@ON
class CreditRequestListDocsTests(Fixture):
    """The list and counts operations explain themselves in the API docs
    (SM, 2026-12-02), and their examples have the shape of a real reply."""

    def setUp(self):
        self.make_school()
        self.schema = generated_schema()

    def reply(self, path):
        api = APIClient()
        api.force_authenticate(self.admin)
        reply = api.get(path)
        self.assertEqual(reply.status_code, 200, reply.content)
        body = reply.json()
        self.assertEqual(set(body), {"success", "message", "data"})
        return body["data"]

    def example(self, operation):
        content = operation["responses"]["200"]["content"]["application/json"]
        (example,) = content["examples"].values()
        return example["value"]

    def test_the_list_has_a_summary_and_a_description(self):
        operation = self.schema["paths"][BASE]["get"]
        self.assertTrue(operation["summary"])
        for words in (
            "Teacher",
            "License admin",
            "Super admin",
            "always paginated",
            "20 requests a page",
            "up to 100",
            "newest first",
            "`next` and `previous`",
            "**400**",
            "**404**",
            "`{success, message, data}`",
            "`data.results`",
        ):
            self.assertIn(words, operation["description"])

    def test_status_lists_the_six_values_with_their_labels(self):
        operation = self.schema["paths"][BASE]["get"]
        (status,) = [p for p in operation["parameters"] if p["name"] == "status"]
        for value, label in (
            ("PENDING", "Waiting"),
            ("APPROVED", "Approved"),
            ("GRANTED", "Credits added"),
            ("DECLINED", "Declined"),
            ("WITHDRAWN", "Withdrawn"),
            ("CLOSED", "Closed"),
        ):
            self.assertIn(f"`{value}` ({label})", status["description"])

    def test_the_list_example_is_a_page_shaped_like_a_real_one(self):
        model().objects.create(
            teacher=self.teacher,
            license_subscription=self.license_sub,
            requested_blocks=1,
            status="DECLINED",
            decided_by=self.admin,
        )
        real = self.reply(BASE)
        example = self.example(self.schema["paths"][BASE]["get"])
        self.assertEqual(set(example), set(real))
        self.assertEqual(example["count"], 21)
        self.assertIn("/billing/credit-requests?page=2", example["next"])
        self.assertIsNone(example["previous"])
        (row,) = example["results"]
        self.assertEqual(set(row), set(real["results"][0]))
        self.assertEqual(row["status_label"], "Declined")

    def test_counts_has_a_summary_a_description_and_a_real_shaped_example(self):
        operation = self.schema["paths"][f"{BASE}/counts"]["get"]
        self.assertTrue(operation["summary"])
        for words in ("License admin", "Super admin", "all zeros", "`answered`"):
            self.assertIn(words, operation["description"])
        self.assertEqual(
            set(self.example(operation)), set(self.reply(f"{BASE}/counts"))
        )

    def test_the_other_lists_keep_the_placeholder_page_example(self):
        # The page example values belong to this list only.
        from AutoGrader.pagination import StandardPageNumberPagination

        page = StandardPageNumberPagination().get_paginated_response_schema({})
        self.assertEqual(page["properties"]["count"]["example"], 123)
