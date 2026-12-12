"""Assignment generation: a try that gives no usable assignment is not charged,
and the teacher gets ASSIGNMENT_GENERATION_FAILED (owner, 2026-12-12).

Run through the route with only the provider call replaced, with credit holds
on and off. With holds off a call is charged as it returns, so a failed try
shows as a charge and its refund; with holds on it is never charged.
"""

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx
import openai
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from ai_processor.models import AICallRecord
from ai_processor.services import MAX_TOOL_CALL_ROUNDS, AIProcessor
from assignments.models import AssignmentGenerationMessage
from billing.models import (
    AIJob,
    CreditLedger,
    CreditUsageLog,
    CreditWallet,
    PlanFeature,
    PlanFeatureInclusion,
    PlanFeatureKey,
    UserSubscription,
)
from billing.services import SubscriptionService
from billing.testing.holds import ai_ready_teacher
from classrooms.models import Course, Session

PROVIDER = "_AIProcessor__ai_model"
FUNDED = 2_000_000
MESSAGE = "The AI didn't return an assignment. You weren't charged."
REMEDIATION = "Change your request, then try again."
TODAYS_500 = (
    "We couldn't generate an assignment right now. Please try again in a moment."
)
CLARIFY = json.dumps(
    {"needs_clarification": True, "self_assessment": "<p>Which topic?</p>"}
)
DRAFT = json.dumps(
    {
        "title": "Addition",
        "instructions": "Answer the question.",
        "assignment_type": "OBJECTIVE",
        "total_points": 5,
        "question_count": 1,
        "self_assessment": "<p>Done.</p>",
        "questions": [
            {
                "question_number": "1",
                "question_text": "What is 2 + 2?",
                "question_type": "OBJECTIVE",
                "options": ["3", "4"],
                "correct_answer": "4",
                "points": 5,
                "rubric": [],
            }
        ],
    }
)
# A question with no text: the assignment serializer refuses the draft.
BAD_DRAFT = json.dumps({"title": "Addition", "questions": [{"points": "many"}]})


def reply(content, tokens=100, *, tool=False, finish="stop"):
    calls = None
    if tool:
        function = SimpleNamespace(name="no_such_tool", arguments="{}")
        calls = [SimpleNamespace(id="call_1", type="function", function=function)]
    return SimpleNamespace(
        model="model-x",
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=calls),
                finish_reason=finish,
            )
        ],
        usage=None if tokens is None else SimpleNamespace(total_tokens=tokens),
    )


def no_choices(tokens):
    response = reply("", tokens)
    response.choices = None
    return response


def timeout():
    return openai.APITimeoutError(request=httpx.Request("POST", "https://ai.test"))


def status_error(cls, code):
    request = httpx.Request("POST", "https://ai.test")
    return cls("no", response=httpx.Response(code, request=request), body=None)


# The cases are a mixin, so they run only in the two classes at the end.
if TYPE_CHECKING:
    _Case = APITestCase
else:
    _Case = object


class FailedGeneration(_Case):
    """The cases; each runs under both settings of BILLING_HOLDS_ENABLED."""

    holds_on: bool

    def setUp(self):
        self.teacher = ai_ready_teacher(f"gen.{self.holds_on}@example.com", FUNDED)
        feature, _ = PlanFeature.objects.get_or_create(
            key=PlanFeatureKey.AI_PROMPT_ASSIGNMENT_CREATION,
            defaults={"label": "AI prompt creation", "is_gating_feature": True},
        )
        PlanFeatureInclusion.objects.update_or_create(
            plan=UserSubscription.objects.get(user=self.teacher).plan,
            feature=feature,
            defaults={"included": True},
        )
        self.course = Course.objects.create(
            name="Math",
            teacher=self.teacher,
            session=Session.objects.create(name="Term", teacher=self.teacher),
        )
        self.api = APIClient(raise_request_exception=False)
        self.api.force_authenticate(user=self.teacher)

    def generate(self, *replies):
        with patch.object(AIProcessor, PROVIDER, side_effect=list(replies)) as provider:
            response = self.api.post(
                reverse("assignment-generate", kwargs={"course_id": self.course.id}),
                {"prompt": "A short quiz on addition."},
                format="json",
            )
        self.assertEqual(provider.call_count, len(replies), response.content[:300])
        return response

    def assertSpent(self, *amounts):
        """Exactly these charges stand, and every other credit is spendable."""
        wallet = CreditWallet.objects.get(user=self.teacher)
        logs = CreditUsageLog.objects.filter(wallet=wallet)
        kept = [log.amount for log in logs if not log.is_refunded]
        self.assertEqual(sum(kept), sum(amounts))
        self.assertEqual(wallet.total_remaining_credits(), FUNDED - sum(amounts))
        self.assertEqual(wallet.reserved_credits, 0)
        if self.holds_on:
            # Never charged, so nothing to refund.
            self.assertFalse(logs.filter(is_refunded=True).exists())
            self.assertFalse(
                AIJob.objects.exclude(status__in=("SETTLED", "FAILED")).exists()
            )
        else:
            # Append-only: each charge given back has its own REFUND row.
            back = sum(log.amount for log in logs if log.is_refunded)
            refunds = CreditLedger.objects.filter(
                user_id=self.teacher.id, ledger_type="REFUND"
            )
            self.assertEqual(sum(row.amount for row in refunds), back)

    def assertCoded(self, response):
        self.assertEqual(response.status_code, 502, response.content[:300])
        envelope = response.json()["error"]["field_errors"]
        self.assertEqual(
            {key: value for key, value in envelope.items() if key != "reference"},
            {
                "error": MESSAGE,
                "reason_code": "ASSIGNMENT_GENERATION_FAILED",
                "error_class": "MODEL",
                "remediation": REMEDIATION,
                "retryable": False,
                "params": {},
            },
        )
        self.assertEqual(envelope["reference"], response["X-Request-ID"])

    def assertTodays500(self, response):
        self.assertEqual(response.status_code, 500, response.content[:300])
        self.assertEqual(response.json()["message"], TODAYS_500)
        self.assertNotIn("reason_code", str(response.json()))
        self.assertNotIn("charged", str(response.json()))

    # -- no usable assignment ------------------------------------------------

    def test_every_kind_of_unusable_reply_is_coded_and_uncharged(self):
        kinds = {
            "empty": lambda: reply(""),
            "none": lambda: reply(None),
            "no choices": lambda: no_choices(100),
            "broken json": lambda: reply("Sure! Here is"),
            "cut off": lambda: reply(DRAFT[:60], finish="length"),
            "no usage": lambda: reply("", None),
            "no choices, no usage": lambda: no_choices(None),
        }
        for name, make in kinds.items():
            with self.subTest(kind=name):
                self.assertCoded(self.generate(make(), make(), make()))
                self.assertSpent()

    def test_the_calls_stay_on_our_own_record(self):
        self.generate(reply(""), reply(""), reply(""))
        calls = AICallRecord.objects.all()
        self.assertEqual([call.total_tokens for call in calls], [100, 100, 100])

    def test_too_many_tool_rounds_is_coded_and_every_round_uncharged(self):
        rounds = [reply(None, tool=True) for _ in range(3 * MAX_TOOL_CALL_ROUNDS)]
        self.assertCoded(self.generate(*rounds))
        self.assertSpent()

    def test_json_that_is_no_assignment_is_coded_and_uncharged_without_a_retry(self):
        for name, content in (("a list", "[1]"), ("a refused draft", BAD_DRAFT)):
            with self.subTest(reply=name):
                self.assertCoded(self.generate(reply(content)))
                self.assertSpent()
        self.assertFalse(
            AssignmentGenerationMessage.objects.filter(role="ASSISTANT").exists()
        )

    # -- the last try decides --------------------------------------------------

    def test_only_the_try_that_works_is_charged(self):
        response = self.generate(reply("", 100), reply("{", 200), reply(DRAFT, 700))
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertIs(response.json()["data"]["is_draft"], True)
        self.assertSpent(700)

    def test_a_provider_fault_last_keeps_todays_500_and_is_uncharged(self):
        faults = {
            "timeout": timeout(),
            "429": status_error(openai.RateLimitError, 429),
            "5xx": status_error(openai.InternalServerError, 503),
        }
        for name, fault in faults.items():
            with self.subTest(fault=name):
                self.assertTodays500(self.generate(reply(""), reply("{"), fault))
                self.assertSpent()

    def test_an_unusable_reply_last_is_coded_whatever_came_first(self):
        tool_then_timeout = (reply(None, 300, tool=True), timeout())
        self.assertCoded(self.generate(*tool_then_timeout, timeout(), reply("")))
        self.assertSpent()

    # -- what must not change ----------------------------------------------------

    def test_a_draft_is_charged_for_all_its_rounds(self):
        response = self.generate(
            reply(None, 300, tool=True), reply(None, 50, tool=True), reply(DRAFT, 700)
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertSpent(300, 50, 700)

    def test_a_clarifying_question_is_charged(self):
        response = self.generate(reply(CLARIFY, 400))
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertIs(response.json()["data"]["needs_clarification"], True)
        self.assertSpent(400)

    def test_a_draft_we_fail_to_save_is_uncharged_and_keeps_todays_500(self):
        real = AssignmentGenerationMessage.objects.create

        def create(**fields):
            if fields["role"] == "ASSISTANT":
                raise RuntimeError("the save failed")
            return real(**fields)

        with patch.object(
            AssignmentGenerationMessage.objects, "create", side_effect=create
        ):
            self.assertTodays500(self.generate(reply(DRAFT)))
        self.assertSpent()


@override_settings(BILLING_HOLDS_ENABLED=True)
class FailedGenerationHoldsOn(FailedGeneration, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False)
class FailedGenerationHoldsOff(FailedGeneration, APITestCase):
    holds_on = False

    def test_a_refund_that_fails_once_is_tried_again(self):
        real, calls = SubscriptionService.refund_credits, []

        def flaky(task_id, reason=None):
            calls.append(task_id)
            if len(calls) == 1:
                raise RuntimeError("the refund failed")
            return real(task_id, reason=reason)

        with patch.object(SubscriptionService, "refund_credits", side_effect=flaky):
            self.assertCoded(self.generate(reply(""), reply(""), reply("")))
        self.assertSpent()

    def test_we_never_say_uncharged_while_a_charge_stands(self):
        with patch.object(
            SubscriptionService, "refund_credits", side_effect=RuntimeError("down")
        ):
            response = self.generate(reply(""), reply(""), reply(""))
        self.assertTodays500(response)
        self.assertSpent(100, 100, 100)
