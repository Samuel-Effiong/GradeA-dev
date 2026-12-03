"""Owner 4B (2026-12-03): every refusal PATCH submissions/{id}/update-grade
gives itself answers in the house coded envelope.

Each one keeps its status (400) and its existing sentence word for word as
the message. The sentences are pinned here as text, so a reworded refusal
fails. Nothing is changed by a refused request.
"""

import copy
from typing import Any
from unittest.mock import PropertyMock, patch

from students.serializers import StudentSubmissionGradeUpdateSerializer
from students.tests_question_scores import FEEDBACK, ScoresBase

INVALID = "GRADE_EDIT_INVALID"
NEEDS_REGRADE = "GRADE_EDIT_NEEDS_REGRADE"
NOT_GRADED = "SUBMISSION_NOT_GRADED"

#: name -> (the request, the sentence, the reason code, the params)
CASES: dict[str, tuple[dict, str, str, dict]] = {
    "Not graded yet": (
        {"score": 20},
        "Submission has not been graded yet.",
        NOT_GRADED,
        {},
    ),
    "Nothing sent": (
        {},
        "Send a 'score', a 'question_scores' value, or both.",
        INVALID,
        {},
    ),
    "Empty question_scores": (
        {"question_scores": {}},
        "Send at least one question in 'question_scores'.",
        INVALID,
        {},
    ),
    "Unknown question": (
        {"question_scores": {"9": 1}},
        "Question 9 is not part of this submission.",
        INVALID,
        {"question": "9"},
    ),
    "Score above the question's maximum": (
        {"question_scores": {"3": 6}},
        "The score for question 3 must be between 0 and 5.",
        INVALID,
        {"question": "3", "max": 5},
    ),
    "Score below zero for a question": (
        {"question_scores": {"3": -1}},
        "The score for question 3 must be between 0 and 5.",
        INVALID,
        {"question": "3", "max": 5},
    ),
    "Not a number": (
        {"question_scores": {"3": "8"}},
        "The score for question 3 must be a number.",
        INVALID,
        {"question": "3"},
    ),
    "More than 2 decimal places": (
        {"question_scores": {"3": 4.125}},
        "The score for question 3 can have at most 2 decimal places.",
        INVALID,
        {"question": "3"},
    ),
    "The same question twice": (
        {"question_scores": {"3": 4, "03": 5}},
        "Question 03 appears more than once in 'question_scores'.",
        INVALID,
        {"question": "03"},
    ),
    "Score does not match the questions": (
        {"score": 20, "question_scores": {"3": 4}},
        "The score you sent (20) does not match the question scores, which "
        "add up to 14.",
        INVALID,
        {"sent": 20, "total": 14},
    ),
    "Total above the assignment's maximum": (
        {"question_scores": {"1": 10, "2": 10, "3": 5}},
        "The question scores add up to 25, which is more than the 20 points "
        "this assignment is worth.",
        INVALID,
        {"total": 25, "max": 20},
    ),
    "Question grade cannot be edited (old submission)": (
        {"question_scores": {"3": 4}},
        "This submission's question-by-question grade can't be edited. "
        "Re-grade the submission first.",
        NEEDS_REGRADE,
        {},
    ),
    "Total only, above the maximum": (
        {"score": 26},
        "Score must be between 0 and 25 for this assignment.",
        INVALID,
        {"max": 25},
    ),
    "Total only, below zero": (
        {"score": -1},
        "Score must be between 0 and 25 for this assignment.",
        INVALID,
        {"max": 25},
    ),
    "No recorded maximum": (
        {"score": 5},
        "This submission has no recorded maximum points, so a percentage "
        "cannot be calculated. Re-grade the submission first.",
        NEEDS_REGRADE,
        {},
    ),
}

ENVELOPE = {
    "error",
    "reason_code",
    "error_class",
    "remediation",
    "retryable",
    "params",
    "reference",
}


class EveryUpdateGradeRefusalIsCoded(ScoresBase):
    def setup_for(self, name):
        feedback: Any = copy.deepcopy(FEEDBACK)
        max_points = 25
        if name == "Total above the assignment's maximum":
            feedback["grading_summary"]["max_total_points"] = 20
            max_points = 20
        elif name == "Question grade cannot be edited (old submission)":
            del feedback["question_evaluations"]
        elif name == "Not graded yet":
            feedback = None
        elif name == "No recorded maximum":
            feedback["grading_summary"]["max_total_points"] = 0
            max_points = 0
        self.set_grade(
            feedback=feedback,
            score=13,
            max_points=max_points,
            score_percentage=52.0,
        )

    def assert_coded(self, response, sentence, code, params):
        self.assertEqual(response.status_code, 400, response.content[:300])
        body = response.json()
        self.assertIs(body["success"], False)
        self.assertEqual(body["message"], sentence)
        fields = body["error"]["field_errors"]
        self.assertEqual(set(fields), ENVELOPE)
        self.assertTrue(fields["reference"])
        del fields["reference"]
        self.assertEqual(
            fields,
            {
                "error": sentence,
                "reason_code": code,
                "error_class": "USER",
                "remediation": None,
                "retryable": False,
                "params": params,
            },
        )

    def test_each_refusal_keeps_its_sentence_and_status_in_the_envelope(self):
        for name, (request, sentence, code, params) in CASES.items():
            with self.subTest(name):
                self.setup_for(name)
                before = self.row()
                response = self.patch_grade(request)
                self.assert_coded(response, sentence, code, params)
                after = self.row()
                self.assertEqual(after.feedback, before.feedback)
                self.assertEqual(after.score, before.score)
                self.assertEqual(after.score_percentage, before.score_percentage)
                self.task.delay.assert_not_called()
                self.notice.assert_not_called()

    def test_a_score_the_view_cannot_read_as_a_number(self):
        # The serializer's DecimalField refuses a non-number first, so this
        # is the view's own last line: still coded, still 400.
        with patch.object(
            StudentSubmissionGradeUpdateSerializer,
            "validated_data",
            new_callable=PropertyMock,
            return_value={"score": "not a number"},
        ):
            response = self.patch_grade({"score": 5})
        self.assert_coded(response, "Score must be a number.", INVALID, {})

    def test_a_fractional_score_reads_back_as_the_number_sent(self):
        response = self.patch_grade({"score": 20.5, "question_scores": {"3": 4}})
        self.assert_coded(
            response,
            "The score you sent (20.5) does not match the question scores, "
            "which add up to 14.",
            INVALID,
            {"sent": 20.5, "total": 14},
        )
