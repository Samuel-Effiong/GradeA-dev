"""The dashboard AI assistant and the weekly email narratives: a failed AI call
is not charged (owner, 2026-12-13; NFR-CRD-04), and nothing a user sees
changes."""

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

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

    def test_a_request_with_no_answer_is_uncharged_and_reads_as_before(self):
        for route, user in self.people.items():
            with self.subTest(route=route):
                response = self.ask(route, reply("", 100), reply(None, 200), OSError())
                self.assertEqual(response.status_code, 500)
                self.assertEqual(
                    response.json()["message"],
                    "We couldn't generate a response right now. Please try again.",
                )
                self.assertSpent(user)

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
