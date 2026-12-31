"""Epic H slice 2: the teacher chat's AI call (ai_processor/chat_call.py), and
charging for an answer that failed (billing.holds.metered_unit)."""

import json
import re
from unittest import SkipTest
from unittest.mock import patch

import gevent
import httpx
import openai
from django.test import SimpleTestCase, TestCase, override_settings

from ai_processor import services
from ai_processor.call_estimates import CALL_HEADROOM
from ai_processor.chat_call import (
    CHAT_BACKUP_MODELS,
    TASK_TYPE,
    ChatCall,
    ChatCallTimeoutError,
)
from ai_processor.models import AICallRecord
from ai_processor.services import AIProcessor, _ProviderClient
from ai_processor.tests_provider_block import TOOLS, call
from billing.holds import metered_unit
from billing.models import AIJob, CreditUsageLog, CreditWallet, SettlementRecord
from billing.refunds import billing_refund_scope
from billing.testing.holds import ai_ready_teacher, ai_response

MESSAGES = [{"role": "user", "content": "How is Leo?"}]
REPLY = {
    "id": "r",
    "object": "chat.completion",
    "created": 1,
    "model": "x/y",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "46"},
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class _Provider:
    """The real SDK client over a fake network."""

    def __init__(self, answer):
        self.requests = []

        def handle(request):
            self.requests.append(request)
            return answer(request)

        self.processor = AIProcessor()
        self.processor.client = _ProviderClient(
            base_url="https://provider.test/v1",
            api_key="test",  # pragma: allowlist secret
            max_retries=2,
            http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        )

    def call(self, **arguments):
        return self.processor._AIProcessor__ai_model(messages=MESSAGES, **arguments)  # type: ignore[attr-defined]

    def body(self):
        return json.loads(self.requests[-1].content)


def ok(request):
    return httpx.Response(200, json=REPLY)


def busy(request):
    return httpx.Response(503, json={"error": "busy"})


class RequestTest(SimpleTestCase):
    def test_a_chat_call_sends_tools_with_a_plain_reply(self):
        provider = _Provider(ok)
        provider.call(
            tool_schemas=TOOLS,
            max_tokens=3000,
            reasoning={"effort": "low"},
            chat=ChatCall(seconds=60),
        )
        body = provider.body()
        self.assertEqual(body["tools"], TOOLS)
        self.assertNotIn("response_format", body)
        self.assertNotIn("tool_choice", body)
        self.assertEqual(body["model"], services.MAIN_MODEL)
        self.assertEqual(body["models"], [*CHAT_BACKUP_MODELS])
        self.assertFalse([m for m in body["models"] if "nano" in m])
        self.assertIs(body["provider"]["require_parameters"], True)
        self.assertEqual(body["provider"]["data_collection"], "deny")
        self.assertEqual(body["max_tokens"], 3000)
        self.assertEqual(body["reasoning"], {"effort": "low"})

    def test_the_closing_call_keeps_the_tools_but_forbids_them(self):
        provider = _Provider(ok)
        provider.call(tool_schemas=TOOLS, chat=ChatCall(seconds=60, tools_off=True))
        self.assertEqual(provider.body()["tools"], TOOLS)
        self.assertEqual(provider.body()["tool_choice"], "none")

    def test_the_timeout_is_what_is_left(self):
        provider = _Provider(ok)
        provider.call(chat=ChatCall(seconds=7))
        self.assertEqual(
            provider.requests[0].extensions["timeout"],
            {"connect": 7, "read": 7, "write": 7, "pool": 7},
        )

    def test_every_other_call_is_as_before(self):
        plain = call(messages=MESSAGES)
        self.assertEqual(
            plain["extra_body"]["models"], services.DEFAULT_FALLBACK_MODELS
        )
        self.assertEqual(plain["response_format"], {"type": "json_object"})
        self.assertNotIn("require_parameters", plain["extra_body"]["provider"])
        self.assertNotIn("tool_choice", plain)
        self.assertEqual(
            call(messages=MESSAGES, tool_schemas=TOOLS)["response_format"],
            {"type": "json_object"},
        )


class FailureTest(SimpleTestCase):
    def test_a_failed_chat_call_is_not_tried_again_in_secret(self):
        provider = _Provider(busy)
        with self.assertRaises(openai.InternalServerError):
            provider.call(chat=ChatCall(seconds=60))
        self.assertEqual(len(provider.requests), 1)

    def test_other_calls_keep_the_three_tries(self):
        provider = _Provider(busy)
        with patch("time.sleep"), self.assertRaises(openai.InternalServerError):
            provider.call()
        self.assertEqual(len(provider.requests), 3)

    def _slow(self, request):
        gevent.sleep(5)
        return ok(request)

    def test_a_slow_reply_is_cut_off_with_our_own_error(self):
        provider = _Provider(self._slow)
        with patch("gevent.monkey.is_module_patched", return_value=True):
            with self.assertRaises(ChatCallTimeoutError):
                provider.call(chat=ChatCall(seconds=0.05))
            gevent.sleep(0.1)  # the timer is gone: nothing is raised later
            _Provider(ok).call(chat=ChatCall(seconds=0.05))
            gevent.sleep(0.1)
        self.assertTrue(issubclass(ChatCallTimeoutError, Exception))

    def test_another_error_inside_the_limit_stays_itself(self):
        with patch("gevent.monkey.is_module_patched", return_value=True):
            with self.assertRaises(openai.InternalServerError):
                _Provider(busy).call(chat=ChatCall(seconds=5))


class EstimateTest(SimpleTestCase):
    def setUp(self):
        self.asked = MESSAGES + [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "1",
                        "type": "function",
                        "function": {"name": "t", "arguments": '{"name": "Leo"}'},
                    }
                ],
            }
        ]

    def _estimate(self, messages, **extra):
        return services.ai_processor.estimate_messages_cost(
            None, None, messages, task_type=TASK_TYPE, **extra
        )

    def test_tools_and_tool_requests_are_counted_for_the_chat_only(self):
        plain = self._estimate(MESSAGES)
        with_tools = self._estimate(MESSAGES, tool_schemas=TOOLS)
        with_request = self._estimate(self.asked, tool_schemas=TOOLS)
        self.assertLess(plain, with_tools)
        self.assertLess(with_tools, with_request)
        self.assertEqual(self._estimate(self.asked), plain)

    def test_the_spare_room_covers_a_full_reply(self):
        self.assertEqual(CALL_HEADROOM[TASK_TYPE], 3_500)


class _Stop(Exception):
    pass


class _FailedAnswers(TestCase):
    """The same rule, whichever way credits are taken."""

    holds_on: bool

    @classmethod
    def setUpClass(cls):
        if cls is _FailedAnswers:
            raise SkipTest("the base")
        super().setUpClass()

    def setUp(self):
        self.enterContext(override_settings(BILLING_HOLDS_ENABLED=self.holds_on))
        self.teacher = ai_ready_teacher("chat@example.com", 100_000)

    def _ask(self, *costs, fail=True, **unit):
        replies = [ai_response(cost) for cost in costs]
        with patch.object(
            AIProcessor, "_AIProcessor__ai_model", side_effect=replies
        ) as provider:
            with metered_unit(reason="chat", **unit):
                for _ in costs:
                    services.ai_processor.execute_graded_task(
                        self.teacher,
                        "Teacher Chat",
                        TASK_TYPE,
                        messages=MESSAGES,
                        tool_schemas=TOOLS,
                        prompt_version="v",
                        chat=ChatCall(seconds=60),
                    )
                if fail:
                    raise _Stop("the answer failed")
        return provider

    def _spent(self):
        logs = CreditUsageLog.objects.filter(is_refunded=False)
        return sum(log.amount for log in logs)

    def _wallet(self):
        return CreditWallet.objects.get(user=self.teacher)

    def test_a_failed_answer_is_charged_for_the_calls_that_finished(self):
        with self.assertRaises(_Stop):
            self._ask(4_000, 6_000, charge_on_failure=True)
        self.assertEqual(self._spent(), 10_000)
        self.assertEqual(self._wallet().total_remaining_credits(), 90_000)
        self.assertEqual(self._wallet().reserved_credits, 0)

    def test_it_fails_before_any_call_and_costs_nothing(self):
        with self.assertRaises(_Stop):
            self._ask(charge_on_failure=True)
        self.assertEqual(self._spent(), 0)
        self.assertEqual(self._wallet().reserved_credits, 0)

    def test_every_other_failure_stays_free(self):
        with self.assertRaises(_Stop):
            self._ask(4_000)
        self.assertEqual(self._spent(), 0)
        self.assertEqual(self._wallet().total_remaining_credits(), 100_000)

    def test_an_answer_that_worked_is_charged_once(self):
        provider = self._ask_ok()
        self.assertEqual(self._spent(), 10_000)
        self.assertEqual(provider.call_args.kwargs["chat"], ChatCall(seconds=60))
        self.assertEqual(
            set(AICallRecord.objects.values_list("task_type", flat=True)), {TASK_TYPE}
        )

    def _ask_ok(self):
        return self._ask(4_000, 6_000, fail=False, charge_on_failure=True)


class HoldsOnTest(_FailedAnswers):
    holds_on = True

    def test_a_failed_answer_settles_once_and_counts_as_failed(self):
        with self.assertRaises(_Stop):
            self._ask(4_000, 6_000, charge_on_failure=True)
        job = AIJob.objects.get()
        self.assertEqual(SettlementRecord.objects.count(), 1)
        self.assertEqual((job.completed_items, job.failed_items), (0, 1))
        self.assertEqual(job.consumed_credits, 10_000)

    def test_the_first_error_is_the_one_the_caller_sees(self):
        with patch("billing.holds.settle", side_effect=RuntimeError("database")):
            with self.assertLogs("billing.holds", "ERROR"), self.assertRaises(_Stop):
                self._ask(4_000, charge_on_failure=True)


class HoldsOffTest(_FailedAnswers):
    holds_on = False

    def test_an_outer_block_that_fails_still_refunds_them(self):
        with self.assertRaises(_Stop), billing_refund_scope(reason="outer"):
            self._ask(4_000, charge_on_failure=True)
        self.assertEqual(self._spent(), 0)


class OnlyTheChatTest(SimpleTestCase):
    def test_nothing_else_charges_for_a_failure(self):
        """By name, so a variable or a dictionary of arguments is seen too."""
        from ai_processor.tests_provider_block import BASE, SKIP_DIRS

        users = {
            str(path.relative_to(BASE))
            for path in BASE.rglob("*.py")
            if not SKIP_DIRS & set(path.relative_to(BASE).parts)
            and not path.name.startswith("test")
            and re.search(
                "charge_on_failure|keep_on_failure", path.read_text(encoding="utf-8")
            )
        }
        others = {user for user in users if not user.startswith("assistant/")}
        self.assertEqual(others, {"billing/holds.py", "billing/refunds.py"})
