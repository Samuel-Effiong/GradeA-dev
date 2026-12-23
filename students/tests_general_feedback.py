"""The AI fills general_feedback (owner GO, 2026-12-21).

The formatter prompt (ai_processor/GRADE_FORMATTER_3.txt) asks for a
`general_feedback` block: strengths and areas for improvement that repeat
across two or more questions, each naming the questions it draws on, and
never a restatement of a question's own lines or of the performance
narrative. Each list holds at most 3 items; with_question_feedback keeps
the first 3 of whatever the model sends (SM, 2026-12-21).

Run with:
    python manage.py test students.tests_general_feedback
"""

import copy
from unittest.mock import patch

from django.test import SimpleTestCase

from ai_processor import services as ai_services
from students import question_feedback
from students import tests_per_question_feedback as per_question
from students.feedback_projection import (
    read_formatted_grade,
    student_safe_formatted_grade,
)
from students.question_feedback import GENERAL, with_question_feedback
from students.tests_manual_grade_formatted_grade import ManualGradeBase

STRENGTHS = [
    "In Questions 1 and 2 you showed every step of your working.",
    "In Questions 1 and 2 you used the key terms correctly.",
    "In Questions 1 and 2 you answered in full sentences.",
    "In Questions 1 and 2 you checked your answer.",
    "In Questions 1 and 2 you wrote neatly.",
]
AREAS = [
    "In Questions 1 and 2 you left out the units.",
    "In Questions 1 and 2 you skipped the last step.",
    "In Questions 1 and 2 you did not give an example.",
    "In Questions 1 and 2 you did not label the axes.",
]


def reply_with_general(strengths, areas):
    reply = copy.deepcopy(per_question.NEW_SHAPE)
    reply[GENERAL] = {
        "strengths": list(strengths),
        "areas_for_improvement": list(areas),
    }
    return reply


class ThePromptAsksForGeneralFeedbackTest(SimpleTestCase):
    def setUp(self):
        self.prompt = str(ai_services.GRADE_FORMATTER)

    def block(self):
        """The general_feedback entry of the output structure."""
        start = self.prompt.index('"general_feedback"')
        return self.prompt[start : self.prompt.index('"final_recommendations"')]

    def test_it_sits_between_the_breakdown_and_the_recommendations(self):
        breakdown = self.prompt.index('"question_by_question_breakdown"')
        general = self.prompt.index('"general_feedback"')
        recommendations = self.prompt.index('"final_recommendations"')
        self.assertLess(breakdown, general)
        self.assertLess(general, recommendations)

    def test_both_lists_ask_for_patterns_over_two_or_more_named_questions(self):
        block = self.block()
        for name in ('"strengths"', '"areas_for_improvement"'):
            self.assertIn(name, block)
        self.assertEqual(block.count("TWO OR MORE questions"), 2)
        self.assertEqual(block.count("names those questions"), 2)
        self.assertEqual(
            block.count(
                "Only include a habit you can see in the source report for each "
                "question you name."
            ),
            2,
        )

    def test_the_reminder_keeps_it_apart_from_the_rest(self):
        # Whitespace collapsed: the prompt wraps its lines anywhere.
        reminders = " ".join(
            self.prompt[self.prompt.index("CRITICAL REMINDERS") :].split()
        )
        self.assertIn(
            "general_feedback is only for patterns that repeat across two or more "
            "questions",
            reminders,
        )
        self.assertIn("Do not restate performance_narrative", reminders)
        self.assertIn(
            "Do not copy a line from a question's own strengths or "
            "areas_for_improvement",
            reminders,
        )
        self.assertIn("at most 3 items", reminders)

    def test_the_narrative_instruction_is_unchanged(self):
        self.assertIn(
            "Mention their strongest area(s) and most significant\n"
            "    gap(s) based on patterns in the source report.",
            self.prompt,
        )


class AtMostThreeItemsTest(SimpleTestCase):
    def test_the_cap_is_three(self):
        # By name, so this module imports before the cap exists.
        self.assertEqual(getattr(question_feedback, "MAX_GENERAL_ITEMS", None), 3)

    def test_the_first_three_of_each_list_are_kept_in_order(self):
        shaped = with_question_feedback(reply_with_general(STRENGTHS, AREAS))
        self.assertEqual(shaped[GENERAL]["strengths"], STRENGTHS[:3])
        self.assertEqual(shaped[GENERAL]["areas_for_improvement"], AREAS[:3])

    def test_the_old_top_level_lists_end_with_the_kept_lines_only(self):
        shaped = with_question_feedback(reply_with_general(STRENGTHS, AREAS))
        self.assertEqual(
            shaped["strengths"],
            ["Question 1: You named the cause.", *STRENGTHS[:3]],
        )
        self.assertEqual(
            shaped["areas_for_improvement"],
            ["Question 1: Add an example.", "Question 2: Label the axes.", *AREAS[:3]],
        )

    def test_short_and_empty_lists_are_kept_as_sent(self):
        shaped = with_question_feedback(reply_with_general(STRENGTHS[:2], []))
        self.assertEqual(
            shaped[GENERAL],
            {"strengths": STRENGTHS[:2], "areas_for_improvement": []},
        )

    def test_the_student_sees_the_kept_lines(self):
        stored = with_question_feedback(reply_with_general(STRENGTHS, AREAS))
        shown = read_formatted_grade(student_safe_formatted_grade(str(stored)))
        self.assertEqual(
            shown[GENERAL],
            {"strengths": STRENGTHS[:3], "areas_for_improvement": AREAS[:3]},
        )


class TheTaskSavesTheCappedBlockTest(ManualGradeBase):
    """Both formatting tasks save the block as with_question_feedback
    shaped it."""

    def run_task(self, reply, task="formatted_grade_async"):
        from assignments.tasks import format_grade, formatted_grade_async

        with (
            patch(per_question.FORMATTER, return_value=reply),
            patch.object(format_grade, "update_state"),
        ):
            if task == "format_grade":
                return format_grade(str(self.submission.pk), "a prompt")
            return formatted_grade_async(str(self.submission.pk), "a prompt")

    def saved(self):
        return read_formatted_grade(self.stored_formatted())

    def reply(self):
        reply = per_question.new_shape_reply()
        reply[GENERAL] = {"strengths": STRENGTHS, "areas_for_improvement": AREAS}
        return reply

    def test_formatted_grade_async_saves_it(self):
        self.run_task(self.reply())
        self.assertEqual(
            self.saved()[GENERAL],
            {"strengths": STRENGTHS[:3], "areas_for_improvement": AREAS[:3]},
        )

    def test_format_grade_saves_it(self):
        self.run_task(self.reply(), task="format_grade")
        self.assertEqual(self.saved()[GENERAL]["strengths"], STRENGTHS[:3])


class OnlyItemsOverTwoOrMoreQuestionsTest(SimpleTestCase):
    """An item that names fewer than two questions is dropped, in both
    lists, before the cap (SM ruling A, 2026-12-22). The live test's paper 2
    sent one item per single mistake where [] was expected."""

    PAPER_1 = {
        "strengths": [
            "In Questions 2 and 4 you gave complete and accurate answers.",
            "In Questions 1, 3, 4, and 5 you showed correct calculations.",
        ],
        "areas_for_improvement": [
            "In Questions 1, 3 and 5 you left out the required units.",
        ],
    }
    PAPER_2_AREAS = [
        "In Question 2 you named the wrong gas.",
        "In Question 4 your verification step did not substitute the value back.",
    ]

    def shaped(self, strengths, areas):
        return with_question_feedback(reply_with_general(strengths, areas))[GENERAL]

    def test_paper_1_items_are_kept(self):
        self.assertEqual(
            self.shaped(
                self.PAPER_1["strengths"], self.PAPER_1["areas_for_improvement"]
            ),
            self.PAPER_1,
        )

    def test_paper_2_single_question_items_are_dropped_to_an_empty_list(self):
        general = self.shaped(
            ["In Questions 1, 3 and 5 you showed the formula and units."],
            self.PAPER_2_AREAS,
        )
        self.assertEqual(
            general,
            {
                "strengths": [
                    "In Questions 1, 3 and 5 you showed the formula and units."
                ],
                "areas_for_improvement": [],
            },
        )

    def test_a_list_left_empty_is_there_as_an_empty_list(self):
        general = self.shaped(self.PAPER_2_AREAS, self.PAPER_2_AREAS)
        self.assertEqual(general, {"strengths": [], "areas_for_improvement": []})

    def test_the_q_and_oxford_comma_forms_count(self):
        kept = [
            "In Q2 and Q5 you explained your reasoning.",
            "In q1, q3 you set out the formula.",
            "In questions 1, 3, 4, and 5 you rounded correctly.",
            "In QUESTIONS 1 AND 3 you checked units.",
        ]
        dropped = [
            "In Q2 you explained your reasoning.",
            "In Question 3 and in question 3 again you lost a mark.",
        ]
        general = self.shaped(kept[:2] + dropped, kept[2:] + dropped)
        self.assertEqual(general["strengths"], kept[:2])
        self.assertEqual(general["areas_for_improvement"], kept[2:])

    def test_an_item_with_no_question_number_is_dropped(self):
        general = self.shaped(["You worked carefully throughout."], ["Show units."])
        self.assertEqual(general, {"strengths": [], "areas_for_improvement": []})

    def test_the_cap_applies_after_the_drop(self):
        general = self.shaped(
            ["In Question 1 you named the cause.", *STRENGTHS], self.PAPER_2_AREAS
        )
        self.assertEqual(general["strengths"], STRENGTHS[:3])
