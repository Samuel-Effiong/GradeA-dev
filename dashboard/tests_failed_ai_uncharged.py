"""The dashboard AI assistant and the weekly email narratives: a failed AI call
is not charged (owner, 2026-12-13; NFR-CRD-04). An assistant whose every try
failed answers ASSISTANT_ANSWER_FAILED; the emails read as before."""

import json
from unittest.mock import patch

import httpx
import openai
from django.core.cache import cache
from django.db import DatabaseError
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APITestCase

from billing.access_control import AIFeatureNotAvailableError
from billing.errors import InsufficientCreditsError
from billing.services import SubscriptionService
from billing.testing.uncharged import UnchargedMixin, reply
from classrooms.models import Course, School, Session
from dashboard.tasks import (
    send_weekly_course_summaries,
    send_weekly_school_admin_summaries,
)
from users.models import CustomUser, UserTypes

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
NARRATIVE = json.dumps(
    {
        "overall_narrative": "Fine.",
        "at_risk_narrative": "None.",
        "commonality_narrative": "None.",
        "intervention_narrative": "None.",
        "teacher_activity_narrative": "Active.",
    }
)


NO_ANSWER = {
    "reason_code": "ASSISTANT_ANSWER_FAILED",
    "error": "The AI didn't return an answer. You weren't charged.",
    "remediation": (
        "Try again. If it keeps happening, contact support and quote the reference."
    ),
    "error_class": "MODEL",
    "retryable": False,
}


def timeout():
    return openai.APITimeoutError(request=httpx.Request("POST", "https://ai.test"))


def no_choices():
    empty = reply("", 100)
    empty.choices = []
    return empty


def no_usage():
    bare = reply("An answer.", 100)
    bare.usage = None
    return bare


class RefundFailsOnce:
    """The real refund, except that call number `failing` (from 0) fails."""

    def __init__(self, real, failing):
        self.real, self.left = real, failing

    def __call__(self, *args, **kwargs):
        self.left -= 1
        if self.left == -1:
            raise RuntimeError("the refund failed")
        return self.real(*args, **kwargs)


def person(email, user_type, **extra):
    return CustomUser.objects.create_user(
        email=email,
        password="testpass123",  # pragma: allowlist secret
        user_type=user_type,
        is_active=True,
        **extra,
    )


class Assistant(UnchargedMixin):
    def setUp(self):
        cache.clear()
        school = School.objects.create(name="Uncharged School")
        self.people = {
            "teacher-admin-custom-ai-prompt": person(
                "ua.teacher@example.com", UserTypes.TEACHER
            ),
            "school-admin-custom-ai-prompt": person(
                "ua.admin@example.com", UserTypes.SCHOOL_ADMIN, school=school
            ),
        }
        for user in self.people.values():
            self.fund(user)

    def ask(self, route, *replies):
        self.client.force_authenticate(user=self.people[route])
        with self.provider(*replies):
            return self.client.post(
                reverse(route), {"prompt": "How is it going?"}, format="json"
            )

    def assertNoAnswer(self, response):
        """Owner, 2026-12-13, word for word."""
        self.assertEqual(response.status_code, 502, response.content[:300])
        body = response.json()["error"]["field_errors"]
        self.assertEqual(
            {key: body[key] for key in NO_ANSWER}, NO_ANSWER, "the owner's text"
        )

    def assertPlainError(self, response):
        """Today's answer, which says nothing about credits."""
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json()["message"],
            "We couldn't generate a response right now. Please try again.",
        )
        self.assertNotIn("charged", response.content.decode())

    def test_a_request_with_no_answer_is_uncharged_and_says_so(self):
        for route, user in self.people.items():
            for replies in (
                (reply("", 100), reply(None, 200), timeout()),
                (timeout(), timeout(), reply("", 100)),
                (no_choices(), no_usage(), reply("", 100)),
            ):
                with self.subTest(route=route):
                    self.assertNoAnswer(self.ask(route, *replies))
                    self.assertSpent(user)

    def test_a_fault_of_ours_in_any_try_keeps_the_plain_error(self):
        for route, user in self.people.items():
            for replies in (
                (DatabaseError(), reply("", 100), reply("", 100)),
                (reply("", 100), reply("", 100), DatabaseError()),
            ):
                with self.subTest(route=route):
                    self.assertPlainError(self.ask(route, *replies))
                    self.assertSpent(user)

    def test_a_refusal_after_a_failed_try_keeps_its_own_error(self):
        route, user = next(iter(self.people.items()))
        for refusal, code in (
            (InsufficientCreditsError("none"), "INSUFFICIENT_CREDITS"),
            (
                AIFeatureNotAvailableError("Not on your plan."),
                "AI_FEATURE_NOT_AVAILABLE",
            ),
        ):
            with self.subTest(code=code):
                response = self.ask(route, reply("", 100), refusal)
                self.assertIn(response.status_code, (402, 403))
                self.assertEqual(
                    response.json()["error"]["field_errors"]["reason_code"], code
                )
                self.assertSpent(user)

    def test_a_super_admin_gets_the_same_answer(self):
        route = "dashboard-custom-ai-prompt"
        self.people[route] = person(
            "ua.super@example.com", UserTypes.SUPER_ADMIN, is_superuser=True
        )
        self.assertNoAnswer(self.ask(route, timeout(), timeout(), reply("", 1)))

    def test_only_the_try_that_answers_is_charged(self):
        for route, user in self.people.items():
            with self.subTest(route=route):
                response = self.ask(route, reply("", 100), reply("Well.", 700))
                self.assertEqual(response.status_code, 200, response.content[:300])
                self.assertEqual(response.json()["data"]["response"], "Well.")
                self.assertSpent(user, 700)


@override_settings(BILLING_HOLDS_ENABLED=True, CACHES=LOCMEM)
class AssistantHoldsOn(Assistant, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False, CACHES=LOCMEM)
class AssistantHoldsOff(Assistant, APITestCase):
    holds_on = False

    def test_a_charge_we_could_not_return_never_reads_as_uncharged(self):
        """With holds off a refund can fail; then the charge stands."""
        real = SubscriptionService.refund_credits
        for failing in range(3):
            for route in self.people:
                flaky = patch.object(
                    SubscriptionService,
                    "refund_credits",
                    side_effect=RefundFailsOnce(real, failing),
                )
                with self.subTest(failing=failing, route=route), flaky:
                    response = self.ask(route, *[reply("", 100) for _ in range(3)])
                    self.assertPlainError(response)


class WeeklyNarratives(UnchargedMixin):
    def setUp(self):
        school = School.objects.create(name="Weekly School")
        self.teacher = person("uw.teacher@example.com", UserTypes.TEACHER)
        self.admin = person(
            "uw.admin@example.com", UserTypes.SCHOOL_ADMIN, school=school
        )
        for user in (self.teacher, self.admin):
            user.settings.notify_weekly_summary = True
            user.settings.save(update_fields=["notify_weekly_summary"])
            self.fund(user)
        Course.objects.create(
            name="Physics",
            teacher=self.teacher,
            session=Session.objects.create(name="Term", teacher=self.teacher),
        )
        self.tasks = (
            (send_weekly_course_summaries, self.teacher),
            (send_weekly_school_admin_summaries, self.admin),
        )

    def send(self, task, content, tokens):
        with patch("dashboard.tasks.send_email_task.delay") as email:
            with self.provider(reply(content, tokens)):
                task.apply().get()
        # The email goes out with or without the AI text, as before.
        email.assert_called_once()
        return email.call_args.kwargs["html_message"]

    def test_a_failed_narrative_is_uncharged_and_the_email_still_goes(self):
        for task, user in self.tasks:
            for content in ("", "not json", "{}"):
                with self.subTest(task=task.name, content=content):
                    self.send(task, content, 300)
                    self.assertSpent(user)

    def test_a_narrative_costs_what_it_did(self):
        for task, user in self.tasks:
            with self.subTest(task=task.name):
                self.assertIn("Fine.", self.send(task, NARRATIVE, 300))
                self.assertSpent(user, 300)


@override_settings(BILLING_HOLDS_ENABLED=True)
class WeeklyNarrativesHoldsOn(WeeklyNarratives, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False)
class WeeklyNarrativesHoldsOff(WeeklyNarratives, APITestCase):
    holds_on = False


class DocsTests(SimpleTestCase):
    def test_the_api_docs_say_what_a_failure_answers_and_costs(self):
        paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
        assistants = [p for p in paths if p.rstrip("/").endswith("/custom-ai-prompt")]
        dashboards = [p for p in assistants if "/dashboard/" in p]
        self.assertEqual(len(dashboards), 3, assistants)
        for path in dashboards:
            with self.subTest(path=path):
                self.assertIn(
                    "ASSISTANT_ANSWER_FAILED",
                    paths[path]["post"]["responses"]["502"]["description"],
                )
        (summary,) = [p for p in paths if p.rstrip("/").endswith("/student-summary")]
        ((_, operation),) = [
            item for item in paths[summary].items() if item[0] in ("get", "post")
        ]
        self.assertIn("A summary that fails is not charged.", operation["description"])
