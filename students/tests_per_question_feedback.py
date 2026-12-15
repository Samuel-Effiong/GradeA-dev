"""Per-question feedback (owner, 2026-12-15: 1A 2A 3A 4A).

Each question's entry in the formatted grade holds that question's
`strengths` and `areas_for_improvement`, so a page reads Q1 (answer,
strengths, areas for improvement), then Q2. Lines that name no single
question of the paper go to a small `general_feedback` block. The old
top-level lists are still sent, rebuilt from the per-question lists, so the
two never disagree, until the frontend has switched (4A).

Existing feedback is moved by a data migration with no AI (3A): each
top-level line goes to the question its "Question N" / "QN" prefix names.

Run with:
    python manage.py test students.tests_per_question_feedback
"""

import copy
import importlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from django.apps import apps as django_apps
from django.db import connection
from django.test import SimpleTestCase, TestCase

from ai_processor import services as ai_services
from students import services
from students.feedback_projection import (
    read_formatted_grade,
    student_safe_formatted_grade,
)
from students.models import StudentSubmission
from students.question_feedback import GENERAL, with_question_feedback
from students.tests_formatter_input import make_people_and_submission
from students.tests_h279_regrade_pending_approval import HeldBase
from students.tests_manual_grade_formatted_grade import (
    FROM_THE_FORMATTER,
    ManualGradeBase,
)
from students.tests_student_feedback_routes import FORMATTED_TEACHER_ONLY_MARKERS

MIGRATION = "students.migrations.0053_per_question_feedback"
FORMATTER = "assignments.tasks.ai_processor.formatted_grade"


def item(number, **fields):
    return {
        "question_number": number,
        "question_text": f"Q{number}?",
        "max_score": 5,
        "narrative": f"About question {number}.",
        "feedback_for_student": f"Feedback on {number}.",
        **fields,
    }


#: A formatted grade as the old prompt (GRADE_FORMATTER_2) wrote it.
OLD_SHAPE: dict[str, Any] = {
    "overall_performance_summary": {"score_statement": "You scored 7 of 10."},
    "strengths": [
        "Question 1: You named the cause.",
        "**Question 2**: You showed your working.",
        "Q2 - You checked the units.",
        "You wrote neatly.",
    ],
    "areas_for_improvement": [
        "Q1: Add an example.",
        "Questions 1, 2: Explain each step.",
        "Q1–Q2: Use the key terms.",
        "Question 9: Answer every part.",
        "question 2. Label the axes.",
    ],
    "question_by_question_breakdown": [item(1), item("2")],
    "final_recommendations": {"for_student": ["Practice."], "for_teacher": ["T"]},
}

#: What the new prompt (GRADE_FORMATTER_3) asks for: no top-level lists.
NEW_SHAPE: dict[str, Any] = {
    "overall_performance_summary": {"score_statement": "anything"},
    "question_by_question_breakdown": [
        item(
            1,
            strengths=["You named the cause."],
            areas_for_improvement=["Add an example."],
        ),
        item(2, strengths=[], areas_for_improvement=["Label the axes."]),
    ],
    "final_recommendations": {"for_student": ["Practice."], "for_teacher": ["T"]},
}


def held_of(row) -> dict[str, Any]:
    held = row.pending_result
    assert isinstance(held, dict)
    return held


def by_number(formatted):
    return {
        str(entry["question_number"]): entry
        for entry in formatted["question_by_question_breakdown"]
    }


class TheNewShapeTest(SimpleTestCase):
    """with_question_feedback: what every new grading saves."""

    def test_the_top_level_lists_are_rebuilt_from_the_questions(self):
        shaped = with_question_feedback(copy.deepcopy(NEW_SHAPE))
        self.assertEqual(shaped["strengths"], ["Question 1: You named the cause."])
        self.assertEqual(
            shaped["areas_for_improvement"],
            ["Question 1: Add an example.", "Question 2: Label the axes."],
        )
        self.assertEqual(
            shaped[GENERAL], {"strengths": [], "areas_for_improvement": []}
        )

    def test_a_reply_that_also_has_top_level_lists_is_rebuilt_anyway(self):
        reply = copy.deepcopy(NEW_SHAPE)
        reply["strengths"] = ["Question 1: something else entirely."]
        shaped = with_question_feedback(reply)
        self.assertEqual(shaped["strengths"], ["Question 1: You named the cause."])

    def test_a_question_missing_one_list_gets_an_empty_one(self):
        reply = copy.deepcopy(NEW_SHAPE)
        del reply["question_by_question_breakdown"][1]["strengths"]
        shaped = with_question_feedback(reply)
        self.assertEqual(by_number(shaped)["2"]["strengths"], [])

    def test_a_reply_without_per_question_lists_is_split_by_prefix(self):
        shaped = with_question_feedback(copy.deepcopy(OLD_SHAPE))
        questions = by_number(shaped)
        self.assertEqual(questions["1"]["strengths"], ["You named the cause."])
        self.assertEqual(
            questions["2"]["strengths"],
            ["You showed your working.", "You checked the units."],
        )
        self.assertEqual(questions["1"]["areas_for_improvement"], ["Add an example."])
        self.assertEqual(questions["2"]["areas_for_improvement"], ["Label the axes."])
        self.assertEqual(shaped[GENERAL]["strengths"], ["You wrote neatly."])
        self.assertEqual(
            shaped[GENERAL]["areas_for_improvement"],
            [
                "Questions 1, 2: Explain each step.",
                "Q1–Q2: Use the key terms.",
                "Question 9: Answer every part.",
            ],
        )
        # and the lists sent alongside are rebuilt from those
        self.assertEqual(
            shaped["strengths"],
            [
                "Question 1: You named the cause.",
                "Question 2: You showed your working.",
                "Question 2: You checked the units.",
                "You wrote neatly.",
            ],
        )

    def test_anything_that_is_not_a_formatted_grade_passes_through(self):
        for value in (None, "text", [], {"no": "breakdown"}):
            self.assertEqual(with_question_feedback(copy.deepcopy(value)), value)


class TheStudentSeesEachQuestionsFeedbackTest(SimpleTestCase):
    def test_per_question_lists_and_the_general_block_are_shown(self):
        stored = with_question_feedback(copy.deepcopy(OLD_SHAPE))
        stored["question_by_question_breakdown"][0]["areas_for_improvement"].append(
            {"UNCLASSIFIED": "a dictionary is never copied"}
        )
        stored[GENERAL]["for_teacher"] = ["FLAG FOR THE TEACHER"]
        shown = read_formatted_grade(student_safe_formatted_grade(str(stored)))
        second = by_number(shown)["2"]
        self.assertEqual(second["strengths"], by_number(stored)["2"]["strengths"])
        self.assertEqual(second["areas_for_improvement"], ["Label the axes."])
        # a list holding a dictionary is left out whole
        self.assertNotIn("areas_for_improvement", by_number(shown)["1"])
        self.assertEqual(
            shown[GENERAL],
            {
                "strengths": ["You wrote neatly."],
                "areas_for_improvement": stored[GENERAL]["areas_for_improvement"],
            },
        )
        for marker in FORMATTED_TEACHER_ONLY_MARKERS:
            self.assertNotIn(marker, str(shown))

    def test_a_general_block_that_is_not_a_dictionary_is_left_out(self):
        stored = {**copy.deepcopy(OLD_SHAPE), GENERAL: ["odd"]}
        shown = read_formatted_grade(student_safe_formatted_grade(str(stored)))
        self.assertNotIn(GENERAL, shown)


def new_shape_reply():
    return {**copy.deepcopy(NEW_SHAPE), **copy.deepcopy(FROM_THE_FORMATTER)}


class TheTaskSavesTheNewShapeTest(ManualGradeBase):
    def run_task(self, reply, stamp=None):
        from assignments.tasks import format_grade, formatted_grade_async

        with (
            patch(FORMATTER, return_value=reply),
            patch.object(format_grade, "update_state"),
        ):
            if stamp == "format_grade":
                return format_grade(str(self.submission.pk), "a prompt")
            return formatted_grade_async(
                str(self.submission.pk), "a prompt", result_stamp=stamp
            )

    def saved(self):
        return read_formatted_grade(self.stored_formatted())

    def test_a_new_reply_is_saved_with_the_rebuilt_lists(self):
        self.run_task(new_shape_reply())
        saved = self.saved()
        self.assertEqual(by_number(saved)["1"]["strengths"], ["You named the cause."])
        self.assertEqual(saved["strengths"], ["Question 1: You named the cause."])
        self.assertIn(GENERAL, saved)
        self.assertIn("formatted_at", saved)

    def test_an_old_shape_reply_is_split(self):
        self.run_task({**copy.deepcopy(OLD_SHAPE), **FROM_THE_FORMATTER})
        self.assertEqual(
            by_number(self.saved())["1"]["areas_for_improvement"], ["Add an example."]
        )

    def test_format_grade_saves_it_too(self):
        self.run_task(new_shape_reply(), stamp="format_grade")
        self.assertEqual(
            self.saved()["areas_for_improvement"],
            ["Question 1: Add an example.", "Question 2: Label the axes."],
        )

    def test_a_hand_edit_keeps_both_shapes(self):
        for score, stored in (
            (9, copy.deepcopy(OLD_SHAPE)),
            (8, with_question_feedback(copy.deepcopy(NEW_SHAPE))),
        ):
            StudentSubmission.objects.filter(pk=self.submission.pk).update(
                formatted_grade=str(stored)
            )
            self.override(score)
            saved = self.saved()
            for key in ("strengths", "areas_for_improvement"):
                self.assertEqual(saved[key], stored[key])
            self.assertEqual(
                [
                    {
                        k: v
                        for k, v in q.items()
                        if k not in ("max_score", "student_answer")
                    }
                    for q in saved["question_by_question_breakdown"]
                ],
                [
                    {
                        k: v
                        for k, v in q.items()
                        if k not in ("max_score", "student_answer")
                    }
                    for q in stored["question_by_question_breakdown"]
                ],
            )


class EachQuestionCarriesTheStudentsAnswerTest(TheTaskSavesTheNewShapeTest):
    """Point 5 (owner, 2026-12-15, A): student_answer copied from
    feedback.question_evaluations by question number, no AI. A question
    with no matching evaluation has no key: nothing is guessed."""

    def setUp(self):
        super().setUp()
        row = StudentSubmission.objects.get(pk=self.submission.pk)
        feedback: dict[str, Any] = copy.deepcopy(row.feedback or {})
        feedback["question_evaluations"] = [
            {"question_number": "1", "max_points": 10, "student_answer": "<p>Rain</p>"}
        ]
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            feedback=feedback
        )

    def test_new_gradings_copy_it_and_never_guess(self):
        reply = new_shape_reply()
        reply["question_by_question_breakdown"][1]["student_answer"] = "AI GUESS"
        self.run_task(reply)
        questions = by_number(self.saved())
        self.assertEqual(questions["1"]["student_answer"], "<p>Rain</p>")
        self.assertNotIn("student_answer", questions["2"])

    def test_format_grade_copies_it_too(self):
        self.run_task(new_shape_reply(), stamp="format_grade")
        self.assertEqual(by_number(self.saved())["1"]["student_answer"], "<p>Rain</p>")

    def test_the_student_sees_it_on_their_released_paper(self):
        self.run_task(new_shape_reply())
        shown = read_formatted_grade(self.student_reads()["formatted_grade"])
        self.assertEqual(by_number(shown)["1"]["student_answer"], "<p>Rain</p>")


class TheHeldResultGetsTheNewShapeTest(HeldBase):
    def test_the_held_wording_has_per_question_lists(self):
        self.regrade(3)
        with patch(FORMATTER, return_value=new_shape_reply()):
            from assignments.tasks import formatted_grade_async

            formatted_grade_async(
                str(self.submission.pk),
                "a prompt",
                result_stamp=services.held_result_stamp(self.row()),
            )
        held = read_formatted_grade(self.row().pending_result["formatted_grade"])
        self.assertEqual(
            by_number(held)["2"]["areas_for_improvement"], ["Label the axes."]
        )
        self.assertEqual(held["strengths"], ["Question 1: You named the cause."])


class ThePromptTest(SimpleTestCase):
    def test_the_formatter_asks_for_each_questions_lists(self):
        prompt = str(ai_services.GRADE_FORMATTER)
        breakdown = prompt[prompt.index('"question_by_question_breakdown"') :]
        self.assertIn('"strengths"', breakdown)
        self.assertIn('"areas_for_improvement"', breakdown)
        before = prompt[: prompt.index('"question_by_question_breakdown"')]
        self.assertNotIn('"strengths"', before)
        self.assertNotIn('"areas_for_improvement"', before)
        # the rest of its rules stay
        self.assertIn("for_teacher must surface ALL flags", prompt)
        self.assertIn("did not attempt a question", prompt)


# ---------------------------------------------------------------------------
# The migration (3A)
# ---------------------------------------------------------------------------


def module():
    return importlib.import_module(MIGRATION)


def migrate():
    module().move_feedback(django_apps, SimpleNamespace(connection=connection))


def unmigrate():
    module().unmove_feedback(django_apps, SimpleNamespace(connection=connection))


class TheMigrationTest(TestCase):
    def paper(self, formatted_grade=None, pending_result=None):
        _, submission = make_people_and_submission()
        StudentSubmission.objects.filter(pk=submission.pk).update(
            formatted_grade=formatted_grade, pending_result=pending_result
        )
        return submission.pk

    def stored(self, pk):
        return StudentSubmission.objects.get(pk=pk).formatted_grade

    def test_it_moves_each_line_to_its_question_and_keeps_the_rest(self):
        old = {**copy.deepcopy(OLD_SHAPE), "formatted_at": "STAMP"}
        old["question_by_question_breakdown"][0]["weaknesses"] = ["kept"]
        pk = self.paper(str(old))
        migrate()
        moved = read_formatted_grade(self.stored(pk))
        split = with_question_feedback(copy.deepcopy(old))
        for key in ("question_by_question_breakdown", GENERAL):
            self.assertEqual(moved[key], split[key])
        # the old lists, the stamp and the rest are untouched
        for key in ("strengths", "areas_for_improvement", "formatted_at"):
            self.assertEqual(moved[key], old[key])
        self.assertEqual(by_number(moved)["1"]["weaknesses"], ["kept"])
        self.assertEqual(by_number(moved)["2"]["question_number"], "2")

    def test_it_copies_each_questions_answer_and_never_guesses(self):
        pk = self.paper(str(OLD_SHAPE))
        StudentSubmission.objects.filter(pk=pk).update(
            feedback={
                "question_evaluations": [
                    {"question_number": 2, "student_answer": "x = 3"},
                    {"question_number": 7, "student_answer": "not on this paper"},
                ]
            },
            pending_result={
                "feedback": {
                    "question_evaluations": [
                        {"question_number": 1, "student_answer": "held answer"}
                    ]
                },
                "formatted_grade": str(OLD_SHAPE),
            },
        )
        migrate()
        row = StudentSubmission.objects.get(pk=pk)
        moved = by_number(read_formatted_grade(row.formatted_grade))
        self.assertNotIn("student_answer", moved["1"])
        self.assertEqual(moved["2"]["student_answer"], "x = 3")
        held = by_number(read_formatted_grade(held_of(row)["formatted_grade"]))
        self.assertEqual(held["1"]["student_answer"], "held answer")
        self.assertNotIn("student_answer", held["2"])
        unmigrate()
        row = StudentSubmission.objects.get(pk=pk)
        self.assertEqual(read_formatted_grade(row.formatted_grade), OLD_SHAPE)

    def test_a_held_result_is_moved_too(self):
        pk = self.paper(pending_result={"score": 3, "formatted_grade": str(OLD_SHAPE)})
        migrate()
        held = held_of(StudentSubmission.objects.get(pk=pk))
        self.assertEqual(held["score"], 3)
        moved = read_formatted_grade(held["formatted_grade"])
        self.assertEqual(by_number(moved)["1"]["strengths"], ["You named the cause."])

    def test_what_it_cannot_read_or_has_moved_already_is_left(self):
        unreadable = ["plain words", '{"json": null}', str([1, 2]), ""]
        pks = [self.paper(text) for text in unreadable]
        none = self.paper(None)
        done = with_question_feedback(copy.deepcopy(NEW_SHAPE))
        done_pk = self.paper(str(done))
        migrate()
        for pk, text in zip(pks, unreadable, strict=True):
            self.assertEqual(self.stored(pk), text)
        self.assertIsNone(self.stored(none))
        self.assertEqual(self.stored(done_pk), str(done))

    def test_it_runs_twice_and_reverses(self):
        pk = self.paper(str(OLD_SHAPE), {"formatted_grade": str(OLD_SHAPE)})
        migrate()
        once = self.stored(pk)
        migrate()
        self.assertEqual(self.stored(pk), once)
        unmigrate()
        row = StudentSubmission.objects.get(pk=pk)
        self.assertEqual(read_formatted_grade(row.formatted_grade), OLD_SHAPE)
        self.assertEqual(
            read_formatted_grade(held_of(row)["formatted_grade"]), OLD_SHAPE
        )
