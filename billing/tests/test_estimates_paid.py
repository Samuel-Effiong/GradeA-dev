"""Owner 2026-12-02 (bug B): a paper's cost in the estimate history is what
the teacher paid for it.

The call rows say "charged" when a call returned and was metered. With
holds on, a grading try that failed inside the paper's unit is dropped and
never paid, but its call row still says "charged" and carries the unit's
usage id. So the cost comes from the live usage rows of the paper's usage
ids, each id once. A paper whose job ran short (unbilled credits) paid less
than it used and is left out; so is a paper nothing was paid for. Holds off
stays as it was: a refunded try is left out.

    python manage.py test billing.tests.test_estimates_paid
"""

import importlib
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.test import TestCase, override_settings

from ai_processor.models import AICallRecord
from ai_processor.services import AIProcessor, ai_processor
from billing.models import AIJob
from billing.testing.holds import ai_ready_teacher, ai_response, holds
from billing.tests.testing_estimates import make_assignment
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
)

estimates = importlib.import_module("billing.estimates")
PROVIDER = "_AIProcessor__ai_model"
if TYPE_CHECKING:
    _Base = TestCase
else:
    _Base = object


class _Papers(_Base):
    """Real grading units through execute_graded_task; the provider is faked."""

    MODE = ""

    def setUp(self):
        self.teacher = ai_ready_teacher(f"paid.{self.MODE}@example.com", 1_000_000)
        self.assignment = make_assignment(self.teacher)

    def call(self, row):
        AIProcessor.execute_graded_task(
            ai_processor,
            self.teacher,
            "Grading Assignment",
            "grade_assignment",
            user_prompt="Grade this.",
            prompt_version="paid-test",
            assignment=self.assignment,
            processing_task_id=row.pk,
        )

    def graded(self, tokens, *, dropped=()):
        """One paper: each try in `dropped` fails inside the paper's unit
        after its call; then one try of `tokens` succeeds."""
        row = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            assignment=self.assignment,
        )
        unit = holds().metered_unit
        replies = [ai_response(t) for t in [*dropped, *tokens]]
        with patch.object(AIProcessor, PROVIDER, side_effect=replies):
            with unit(processing_task_id=row.pk, reason="paper"):
                for _ in dropped:
                    try:
                        with unit(processing_task_id=row.pk, reason="try"):
                            self.call(row)
                            raise ValueError("unusable reply")
                    except ValueError:
                        pass
                with unit(processing_task_id=row.pk, reason="try"):
                    for _ in tokens:
                        self.call(row)
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            status=BackgroundTaskStatus.SUCCESS
        )
        return row

    def costs(self):
        return sorted(
            p["cost"] for p in estimates.paper_costs(assignment_id=self.assignment.pk)
        )

    def test_a_dropped_try_is_not_in_the_paper_cost(self):
        self.graded([500], dropped=[300])
        self.assertEqual(self.costs(), [500])

    def test_every_paid_call_of_a_paper_counts_once(self):
        self.graded([300, 500])
        self.assertEqual(self.costs(), [800])

    def test_the_estimate_reads_what_was_paid(self):
        for _ in range(10):
            self.graded([500], dropped=[300])
        result = estimates.estimate(self.assignment, 1, teacher=self.teacher)
        self.assertEqual(result["p50"], 500)

    def test_a_paper_nothing_was_paid_for_is_left_out(self):
        # A refused duplicate settle: the call rows name a usage id that no
        # usage row carries.
        row = self.graded([500])
        AICallRecord.objects.filter(processing_task_id=row.pk).update(
            task_id="never-settled"
        )
        self.assertEqual(self.costs(), [])


@override_settings(BILLING_HOLDS_ENABLED=True)
class WithHoldsTests(_Papers, TestCase):
    MODE = "on"

    def test_the_dropped_try_still_has_its_call_row_and_the_units_id(self):
        # Why the call rows cannot give the cost: both say "charged" and
        # carry the one usage id the settlement wrote.
        row = self.graded([500], dropped=[300])
        calls = AICallRecord.objects.filter(processing_task_id=row.pk)
        self.assertEqual(
            sorted(calls.values_list("charged_credits", flat=True)), [300, 500]
        )
        self.assertEqual(calls.values("task_id").distinct().count(), 1)

    def test_a_paper_whose_job_ran_short_is_left_out(self):
        # unbilled credits: the wallet could not pay all it used, so what
        # was paid is below what the paper cost.
        self.graded([500])
        short = self.graded([700])
        job_id = BackgroundProcessingTask.objects.get(pk=short.pk).job_id
        assert job_id is not None
        AIJob.objects.filter(pk=job_id).update(unbilled_credits=200)
        self.assertEqual(self.costs(), [500])


@override_settings(BILLING_HOLDS_ENABLED=False)
class WithoutHoldsTests(_Papers, TestCase):
    MODE = "off"
