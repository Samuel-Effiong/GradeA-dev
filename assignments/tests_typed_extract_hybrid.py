"""Typed assignments the AI reads as a mix are accepted (owner 2026-12-03,
ruling 2A).

QA on beta 91cd74ac0: create-async tasks e8fafa00 (Creative Writing Prompt)
and f005e5c1 (Lab Report) FAILED after the paid extraction call, with a
ValidationError from AssignmentSerializer.validate. The real reply for the
Creative Writing text (captured locally, test_data/
typed_creative_writing_reply.json) says assignment_type ESSAY over one ESSAY
and three SHORT-ANSWER questions, and validate() refuses a non-HYBRID type
whose questions are not all of that type.

Now, on the server, right after ai_assignment_content_only (the H-18 filter
is kept):

* mixed question types: assignment_type is HYBRID;
* one question type that differs from the stated one: assignment_type is
  that question type;
* total_points is the sum of the question points (the AI proposes points
  when the document gives none; the teacher can edit them), and
  question_count is the number of questions.

    python manage.py test assignments.tests_typed_extract_hybrid
"""

import copy
import json
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import status

from assignments.models import Assignment, AssignmentTypes
from assignments.services import AssignmentProcessingService, settle_type_and_points
from assignments.tasks import (
    extract_assignment_background_task,
    update_assignment_background_task,
)
from assignments.tests_typed_assignment_format import (
    EXTRACT,
    TypedBase,
    give_credits,
    payload,
)
from students.models import BackgroundTaskStatus

FIXTURE = json.loads(
    (
        Path(__file__).parent / "test_data" / "typed_creative_writing_reply.json"
    ).read_text(encoding="utf-8")
)


def creative_writing_reply():
    return copy.deepcopy(FIXTURE["reply"])


def question(number, question_type, points):
    q = copy.deepcopy(payload()["questions"][0])
    q.update(question_number=number, question_type=question_type, points=points)
    return q


def reply(assignment_type, *questions, total_points=None):
    r = payload()
    r.update(
        assignment_type=assignment_type,
        questions=list(questions),
        question_count=len(questions),
        total_points=total_points,
    )
    return r


class TheQaReplyIsAccepted(TypedBase):
    """The real reply, through create-async and its task."""

    def test_the_fixture_is_the_refused_shape(self):
        r = creative_writing_reply()
        self.assertEqual(r["assignment_type"], "ESSAY")
        self.assertEqual(
            [q["question_type"] for q in r["questions"]],
            ["ESSAY", "SHORT-ANSWER", "SHORT-ANSWER", "SHORT-ANSWER"],
        )

    @patch(EXTRACT, side_effect=lambda *a, **k: creative_writing_reply())
    def test_create_async_saves_it_as_hybrid(self, mock_ai):
        give_credits(self.teacher)
        with patch("assignments.views.launch_processing_task") as launch:
            response = self.client.post(
                reverse("assignment-create-async"),
                {
                    "course": str(self.course.id),
                    "raw_input": FIXTURE["raw_input"],
                    "title": "Creative Writing Prompt",
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        task = launch.call_args.args[1]
        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        extract_assignment_background_task.apply(
            args=list(args), kwargs={**kwargs, "processing_task_id": str(task.id)}
        )
        task.refresh_from_db()
        self.assertEqual(task.status, BackgroundTaskStatus.SUCCESS, task.error)
        assignment = Assignment.objects.get(title="Creative Writing Prompt")
        self.assertEqual(assignment.assignment_type, AssignmentTypes.HYBRID)
        self.assertEqual(assignment.total_points, 80)
        self.assertEqual(assignment.question_count, 4)
        assert assignment.questions is not None
        self.assertEqual(len(assignment.questions), 4)


class EveryTypedPathAccepts(TypedBase):
    MIXED = staticmethod(
        lambda *a, **k: reply(
            "OBJECTIVE", question(1, "ESSAY", 20), question(2, "OBJECTIVE", 5)
        )
    )

    def setUp(self):
        super().setUp()
        give_credits(self.teacher)

    def assert_hybrid(self, assignment):
        assignment.refresh_from_db()
        self.assertEqual(assignment.assignment_type, AssignmentTypes.HYBRID)
        self.assertEqual(assignment.total_points, 25)
        self.assertEqual(assignment.question_count, 2)

    def test_create(self):
        with patch(EXTRACT, side_effect=self.MIXED):
            response = self.client.post(
                reverse("assignment-list"),
                {"course": str(self.course.id), "raw_input": "typed", "title": "C"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assert_hybrid(Assignment.objects.get(title="C"))

    def test_patch(self):
        assignment = self.make_assignment()
        with patch(EXTRACT, side_effect=self.MIXED):
            response = self.client.patch(
                reverse("assignment-detail", kwargs={"pk": assignment.id}),
                {"raw_input": "typed"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_hybrid(assignment)

    def test_update_async(self):
        assignment = self.make_assignment()
        with patch("assignments.views.launch_processing_task") as launch:
            self.client.patch(
                reverse("assignment-update-async", kwargs={"pk": assignment.id}),
                {"raw_input": "typed"},
                format="json",
            )
        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        with patch(EXTRACT, side_effect=self.MIXED):
            update_assignment_background_task.apply(args=list(args), kwargs=kwargs)
        self.assert_hybrid(assignment)

    def test_the_h18_filter_still_applies(self):
        def with_extra(*a, **k):
            r = self.MIXED()
            r["teacher"] = "someone-else"
            r["status"] = "PUBLISHED"
            return r

        assignment = self.make_assignment()
        teacher_before = assignment.teacher_id
        with patch(EXTRACT, side_effect=with_extra):
            AssignmentProcessingService.update_assignment_from_extraction(
                self.teacher, assignment, "typed"
            )
        assignment.refresh_from_db()
        self.assertEqual(assignment.teacher_id, teacher_before)
        self.assertEqual(assignment.status, "DRAFT")
        self.assertEqual(assignment.assignment_type, AssignmentTypes.HYBRID)


class SettleTypeAndPoints(SimpleTestCase):
    def settle(self, r):
        return settle_type_and_points(r)

    def test_mixed_types_are_hybrid(self):
        r = self.settle(
            reply("ESSAY", question(1, "ESSAY", 10), question(2, "SHORT-ANSWER", 5))
        )
        self.assertEqual(r["assignment_type"], "HYBRID")

    def test_one_type_that_differs_from_the_stated_one_wins(self):
        r = self.settle(
            reply(
                "ESSAY",
                question(1, "SHORT-ANSWER", 5),
                question(2, "SHORT-ANSWER", 5),
            )
        )
        self.assertEqual(r["assignment_type"], "SHORT-ANSWER")

    def test_a_consistent_reply_is_unchanged(self):
        before = reply(
            "ESSAY", question(1, "ESSAY", 10), question(2, "ESSAY", 5), total_points=15
        )
        self.assertEqual(self.settle(copy.deepcopy(before)), before)

    def test_hybrid_over_one_type_stays_hybrid(self):
        r = self.settle(reply("HYBRID", question(1, "ESSAY", 10)))
        self.assertEqual(r["assignment_type"], "HYBRID")

    def test_total_points_follow_the_question_points(self):
        for stated in (None, 0, 100):
            with self.subTest(total_points=stated):
                r = self.settle(
                    reply(
                        "ESSAY",
                        question(1, "ESSAY", 10),
                        question(2, "ESSAY", 5),
                        total_points=stated,
                    )
                )
                self.assertEqual(r["total_points"], 15)

    def test_question_count_is_the_number_of_questions(self):
        r = reply("ESSAY", question(1, "ESSAY", 10), question(2, "ESSAY", 5))
        r["question_count"] = 0
        self.assertEqual(self.settle(r)["question_count"], 2)

    def test_a_fractional_sum_leaves_total_points_alone(self):
        # total_points is an integer field: 7.5 cannot be stored, so the
        # stated total is kept rather than a value the save would refuse.
        r = self.settle(
            reply(
                "ESSAY",
                question(1, "ESSAY", 2.5),
                question(2, "ESSAY", 5),
                total_points=8,
            )
        )
        self.assertEqual(r["total_points"], 8)

    def test_a_question_with_no_type_does_not_count(self):
        for missing in (None, ""):
            with self.subTest(question_type=missing):
                r = self.settle(
                    reply(
                        "ESSAY",
                        question(1, "SHORT-ANSWER", 5),
                        question(2, missing, 5),
                    )
                )
                self.assertEqual(r["assignment_type"], "SHORT-ANSWER")

    def test_no_question_types_at_all_leave_the_stated_type(self):
        r = self.settle(reply("ESSAY", question(1, None, 5), question(2, None, 5)))
        self.assertEqual(r["assignment_type"], "ESSAY")

    def test_points_on_only_some_questions_keep_the_stated_total(self):
        partial = question(2, "ESSAY", 5)
        del partial["points"]
        for missing in (partial, question(2, "ESSAY", None)):
            with self.subTest(points=missing.get("points", "absent")):
                r = self.settle(
                    reply(
                        "ESSAY",
                        question(1, "ESSAY", 10),
                        copy.deepcopy(missing),
                        total_points=20,
                    )
                )
                self.assertEqual(r["total_points"], 20)

    def test_no_questions_is_left_alone(self):
        r = {"title": "T", "assignment_type": "ESSAY", "total_points": 5}
        self.assertEqual(self.settle(dict(r)), r)
