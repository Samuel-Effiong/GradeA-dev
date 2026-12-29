"""Epic I-2 push 2: the benchmark's hard dollar stop (owner, 2026-12-27).

A billed benchmark run sums the provider's usage.cost and refuses any call
that could pass the ceiling. No real call is made here: the transport is a
stand-in that returns a reply with a set cost.
"""

from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from ai_processor.benchmark.runner import MODE_LIVE, CostCeilingReached, _Tape


def _reply(cost, tokens=1000):
    message = SimpleNamespace(content="{}")
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(total_tokens=tokens, cost=cost),
        model="stand-in",
    )


class TheDollarCeiling(SimpleTestCase):
    def tape_with(self, costs, ceiling):
        replies = iter(costs)
        made = []

        def original(_self, system_prompt, user_prompt, **_kwargs):
            made.append(user_prompt)
            return _reply(next(replies))

        tape = _Tape(MODE_LIVE, cost_ceiling_usd=ceiling)
        return tape, tape.wrap(original), made

    def test_no_call_is_made_that_could_pass_the_ceiling(self):
        tape, call, made = self.tape_with([0.1, 0.1, 0.1], ceiling="0.25")

        call(None, "s", "one")
        call(None, "s", "two")
        with self.assertRaises(CostCeilingReached):
            call(None, "s", "three")

        self.assertEqual(made, ["one", "two"])
        self.assertEqual(tape.cost_usd, Decimal("0.2"))
        self.assertIn("ceiling", tape.stopped)

    def test_once_stopped_every_later_call_is_refused(self):
        tape, call, made = self.tape_with([0.2, 0.01], ceiling="0.3")

        call(None, "s", "one")
        for prompt in ("two", "three"):
            with self.assertRaises(CostCeilingReached):
                call(None, "s", prompt)

        self.assertEqual(made, ["one"])

    def test_a_reply_without_a_readable_cost_stops_the_run(self):
        for missing in (None, "free", float("nan")):
            with self.subTest(cost=missing):
                tape, call, made = self.tape_with([missing, 0.01], ceiling="10")

                call(None, "s", "one")
                with self.assertRaises(CostCeilingReached):
                    call(None, "s", "two")

                self.assertEqual(made, ["one"])
                self.assertIn("no readable cost", tape.stopped)

    def test_the_cost_of_each_reply_is_kept(self):
        tape, call, _made = self.tape_with([0.0123], ceiling="10")

        call(None, "s", "one")

        [entry] = tape.entries.values()
        self.assertEqual(entry["cost_usd"], "0.01230000")
        self.assertIsNone(tape.stopped)

    def test_no_ceiling_counts_but_never_stops(self):
        tape, call, made = self.tape_with([5, None, 5], ceiling=None)

        for prompt in ("one", "two", "three"):
            call(None, "s", prompt)

        self.assertEqual(len(made), 3)
        self.assertEqual(tape.cost_usd, Decimal("10"))
        self.assertIsNone(tape.stopped)


class TheRunEndsAfterTheStop(SimpleTestCase):
    def test_no_paper_after_the_stop_is_graded(self):
        from unittest.mock import patch

        from ai_processor.benchmark import runner
        from ai_processor.services import AIProcessor

        graded = []

        def original(_self, system_prompt, user_prompt, **_kwargs):
            return _reply(0.4)

        def grade_with_retry(user, questions, answers, **kwargs):
            # Like the real retry: a refused call is caught, not raised.
            graded.append(answers)
            try:
                AIProcessor._AIProcessor__ai_model(  # type: ignore[attr-defined]
                    None, "s", str(len(graded))
                )
            except CostCeilingReached:
                return None
            return {}

        with (
            patch.object(AIProcessor, "_AIProcessor__ai_model", original),
            patch(
                "ai_processor.services.ai_processor.extract_grade_with_retry",
                grade_with_retry,
            ),
        ):
            run = runner.execute_benchmark(None, mode=MODE_LIVE, cost_ceiling_usd="1")

        # 0.4 + 0.4 = 0.8; a third 0.4 could pass 1, so the third paper's
        # call is refused and no fourth paper starts.
        self.assertEqual(len(graded), 3)
        self.assertEqual(len(run["results"]), 3)
        self.assertEqual(run["cost_usd"], "0.80000000")
        self.assertIn("ceiling", run["stopped"])
