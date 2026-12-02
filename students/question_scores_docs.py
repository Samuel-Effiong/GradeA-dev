"""Swagger text for PATCH submissions/{id}/update-grade and the teacher's
submission detail (owner, 2026-12-02: the Swagger UI is fully documented).

Every example below is checked against the real route's reply by
students/tests_question_scores_docs.py, so a change to a reply or a refusal
text fails there until the example is updated. The refusal texts are DRAFT
until the owner approves them (students/question_scores.py).
"""

from drf_spectacular.utils import OpenApiExample, OpenApiResponse
from rest_framework import serializers

from . import question_scores as qs

UPDATE_GRADE_SUMMARY = (
    "Change a submission's grade: its total, individual question scores, or both"
)

UPDATE_GRADE_DESCRIPTION = """\
A teacher changes the grade of a graded submission by hand. Send `score`
(the total), `question_scores` (new scores for individual questions), or
both. **At least one is required.**

### Question scores

`question_scores` is an object keyed by **question number as text**
(`{"3": 8, "5": 4.5}`; `"3"` and `3` are the same question). Each value is
any score from **0 up to that question's maximum points**, with **at most 2
decimal places**. It is kept exactly as sent: it is NOT rounded to a rubric
level. Only the questions you name change; every other question keeps its
score.

The **total and the percentage are recalculated automatically from ALL the
questions** (the ones you changed and the ones you did not), in the same
save. The total is rounded once, to 2 decimal places (half up), and that one
number is the submission's score everywhere. Do not send the total yourself
unless you want to check it: if `score` is sent together with
`question_scores`, it must equal the recalculated total within 0.01, or the
request is refused.

On each changed question `score_awarded` (and `points_awarded`, where the
question has it) becomes your value. `ai_score_awarded` keeps the AI's
original score (from the first change only), and `overridden_by_teacher`,
`overridden_by` and `overridden_at` say who changed it and when. The AI's
rationale and evidence are not touched.

### Total only

Sending only `score` still works as before: the questions are **not**
changed, and the response's `manual_override.reconciled` is **false**, which
means the total may no longer equal the sum of the questions shown. A later
change to question scores recalculates the total from the questions and sets
`reconciled` to true.

### All or nothing

If anything in the request is refused (an unknown question, a score outside
0 to the question's maximum, a value that is not a number, more than 2
decimals, an empty `question_scores`, the same question twice, a `score` that
does not match, a total above the assignment's maximum, or a submission whose
question-by-question grade cannot be edited), the response is 400 and
**nothing is changed**: no score, no notice, no background work.

### What happens afterwards

On success, in the same save:

- the written feedback the student reads is cleared and **one** background
  task is queued to write it again from the new grade (until it finishes the
  student reads the scores and no written feedback);
- a pending review flag on the submission is cleared and recorded as
  resolved by this change;
- a re-grade held for the teacher's approval is released, and your change is
  applied on top of it;
- the teacher's AI summary is refreshed once;
- the stored answer document is rebuilt with the new score;
- if the grade is already published, the student is sent a notice that it
  was updated.

The reply is the teacher's submission detail. Students are never sent
`manual_override`, `ai_score_awarded`, `overridden_by_teacher`,
`overridden_by` or `overridden_at`; they read the new scores and the
recalculated arithmetic note (`individual_scores`, `manual_sum`).

Each refusal's text is in `error` of the standard error body; the examples
list every refusal this route gives.
"""


class ErrorBodySerializer(serializers.Serializer):
    """The standard body of every error reply (schema only)."""

    success = serializers.BooleanField(help_text="Always false for an error.")
    message = serializers.CharField(help_text="The text to show the teacher.")
    error = serializers.DictField(
        help_text="Details: `field_errors` holds the same text under the "
        "field it concerns (`error`, `detail` or the field's name); a credit "
        "refusal also carries `reason_code`, `error_class`, `remediation`, "
        "`retryable`, `params` and `reference`."
    )


def _refusal(text):
    """The standard error body for a 400 whose message is `text`."""
    return {
        "success": False,
        "message": text,
        "error": {"field_errors": {"error": text}},
    }


#: Refusals whose body is not the route's own {"error": text} shape: the
#: serializer's field error and the JSON parser's.
_OTHER_BODIES = {
    "Total with more than 2 decimal places": {
        "success": False,
        "message": "Score: Ensure that there are no more than 2 decimal places.",
        "error": {
            "field_errors": {
                "score": ["Ensure that there are no more than 2 decimal places."]
            }
        },
    },
    "Not graded yet": {
        "success": False,
        "message": "Submission has not be graded yet",
        "error": {},
    },
    "Not a number (NaN or Infinity)": {
        "success": False,
        "message": "JSON parse error - Out of range float values are not JSON "
        "compliant: 'NaN'",
        "error": {
            "field_errors": {
                "detail": "JSON parse error - Out of range float values are not "
                "JSON compliant: 'NaN'"
            }
        },
    },
}


def refusal_body(name):
    """The whole body of the refusal example `name`."""
    if name in _OTHER_BODIES:
        return _OTHER_BODIES[name]
    return _refusal(REFUSALS[name][1])


# name -> (the request that gives it, the refusal text). Checked by the docs
# test, which makes each request on a fixture built for it.
REFUSALS = {
    "Nothing sent": ({}, qs.NOTHING_TO_UPDATE),
    "Empty question_scores": (
        {"question_scores": {}},
        qs.EMPTY_QUESTION_SCORES,
    ),
    "Unknown question": (
        {"question_scores": {"9": 1}},
        qs.UNKNOWN_QUESTION.format(n="9"),
    ),
    "Score above the question's maximum": (
        {"question_scores": {"3": 6}},
        qs.OUT_OF_RANGE.format(n="3", max="5"),
    ),
    "Not a number": (
        {"question_scores": {"3": "8"}},
        qs.NOT_A_NUMBER.format(n="3"),
    ),
    "More than 2 decimal places": (
        {"question_scores": {"3": 4.125}},
        qs.TOO_MANY_DECIMALS.format(n="3"),
    ),
    "The same question twice": (
        {"question_scores": {"3": 4, "03": 5}},
        qs.DUPLICATE_QUESTION.format(n="03"),
    ),
    "Score does not match the questions": (
        {"score": 20, "question_scores": {"3": 4}},
        qs.TOTAL_DISAGREES.format(sent="20", total="14"),
    ),
    "Total above the assignment's maximum": (
        {"question_scores": {"1": 10, "2": 10, "3": 5}},
        qs.TOTAL_OVER_MAXIMUM.format(total="25", max="20"),
    ),
    "Question grade cannot be edited (old submission)": (
        {"question_scores": {"3": 4}},
        qs.UNREADABLE_BREAKDOWN,
    ),
    "Total only, outside 0 to the maximum": (
        {"score": 26},
        "Score must be between 0 and 25 for this assignment.",
    ),
    "Total with more than 2 decimal places": (
        {"score": 20.125},
        "Score: Ensure that there are no more than 2 decimal places.",
    ),
    "Not graded yet": (
        {"score": 20},
        "Submission has not be graded yet",
    ),
}

#: What the route answers for the errors that are not its own.
UNAUTHENTICATED = "Please sign in to continue."
NOT_A_TEACHER = "You must be a teacher to access this endpoint."
NOT_FOUND = "We couldn't find that submission. It may have been deleted."
NO_CREDITS = (
    "There aren't enough AI credits to do this. Top up your credits, then try again."
)

REQUEST_EXAMPLES = [
    OpenApiExample(
        "Question scores only",
        summary="Change two questions; the total follows",
        description="Questions 1 and 3 change. The total is recalculated from "
        "all questions.",
        value={"question_scores": {"1": 9, "3": 4.5}},
        request_only=True,
    ),
    OpenApiExample(
        "Total only",
        summary="Set the total; the questions are not changed",
        description="The questions keep their scores and the reply's "
        "manual_override.reconciled is false.",
        value={"score": 20},
        request_only=True,
    ),
    OpenApiExample(
        "Both",
        summary="Change a question and state the total you expect",
        description="`score` must equal the recalculated total (within 0.01), "
        "else the request is refused.",
        value={"score": 14, "question_scores": {"3": 4}},
        request_only=True,
    ),
]

#: The reply to the first request example, with the long or private values
#: shortened. The docs test makes that request and compares.
REPLY_EXAMPLE = {
    "success": True,
    "message": "Request Successful",
    "data": {
        "id": "0b9f3e0e-2c0a-4a55-9c7e-7e8c1d6d1a11",
        "assignment": "6a7f0d3c-5c1b-4d0e-9d62-1f0f0f0f0001",
        "student": "c1d2e3f4-0000-4000-8000-00000000a001",
        "full_name": "",
        "first_name": "",
        "last_name": "",
        "email": "student@example.com",
        "submission_status": "SUBMITTED",
        "score": 17.5,
        "remaining_attempts": 0,
        "max_points": 25,
        "score_percentage": 70.0,
        "was_regraded": True,
        "regraded_at": "2026-12-02T10:35:28.955123Z",
        "grade_status": "GRADED",
        "is_published": True,
        "submission_date": "2026-12-02T10:35:28.660795Z",
        "raw_input": "(the answer document, rebuilt with the new score)",
        "formatted_grade": None,
        "answers": [
            {"answer_html": "An answer.", "question_number": 1, "review_flag": None}
        ],
        "grading_state": "IDLE",
        "needs_review": False,
        "review_reasons": [
            {"type": "disagreement", "question_numbers": [2]},
            {
                "resolved": "overridden",
                "by": "3f2a9b1c-0000-4000-8000-00000000b001",
                "at": "2026-12-02T10:35:28.955132+00:00",
            },
        ],
        "review_severity": None,
        "review_tier": None,
        "manual_override": {
            "total_score": 17.5,
            "by": "3f2a9b1c-0000-4000-8000-00000000b001",
            "at": "2026-12-02T10:35:28.954857+00:00",
            "reconciled": True,
        },
        "scheduled_grading_at": None,
        "grading_task_name": None,
        "is_grading_scheduled": False,
        "upload_mismatch": None,
        "flagged_for_review": False,
        "pending_result": None,
        "pending_graded_at": None,
        "question_breakdown": [
            {
                "question_number": 1,
                "question_text": "Q1?",
                "question_type": "ESSAY",
                "max_points": 10,
                "student_answer": "One.",
                "evidence_quotes": ["One."],
                "evaluation_rationale": "RATIONALE ONE",
                "level_achieved": "fair",
                "score_awarded": 9,
                "points_awarded": 9,
                "ai_score_awarded": 6,
                "overridden_by_teacher": True,
                "overridden_by": "3f2a9b1c-0000-4000-8000-00000000b001",
                "overridden_at": "2026-12-02T10:35:28.954857+00:00",
            },
            {
                "question_number": "2",
                "question_text": "Q2?",
                "question_type": "ESSAY",
                "max_points": 10,
                "student_answer": "Two.",
                "evidence_quotes": ["Two."],
                "evaluation_rationale": "RATIONALE TWO",
                "level_achieved": "fair",
                "score_awarded": 4,
            },
            {
                "question_number": 3,
                "question_text": "Q3?",
                "question_type": "SHORT-ANSWER",
                "max_points": 5,
                "student_answer": "Three.",
                "evidence_quotes": ["Three."],
                "evaluation_rationale": "RATIONALE THREE",
                "level_achieved": "good",
                "score_awarded": 4.5,
                "ai_score_awarded": 3,
                "overridden_by_teacher": True,
                "overridden_by": "3f2a9b1c-0000-4000-8000-00000000b001",
                "overridden_at": "2026-12-02T10:35:28.954857+00:00",
            },
        ],
    },
}


def update_grade_responses(detail_serializer):
    """The responses of update-grade: 200 with its example and every refusal."""
    refusals = [
        OpenApiExample(name, value=refusal_body(name), response_only=True)
        for name in [*REFUSALS, "Not a number (NaN or Infinity)"]
    ]
    return {
        200: OpenApiResponse(
            response=detail_serializer,
            description="The grade was saved. The teacher's submission detail: "
            "`score`, `score_percentage` and `max_points` are the new ones; "
            "`manual_override` says who changed the grade, when, and whether "
            "the total still equals its questions; each changed question in "
            "`question_breakdown` carries `ai_score_awarded`, "
            "`overridden_by_teacher`, `overridden_by` and `overridden_at`.",
            examples=[
                OpenApiExample(
                    "Question scores changed (the first request example)",
                    value=REPLY_EXAMPLE,
                    response_only=True,
                )
            ],
        ),
        400: OpenApiResponse(
            response=ErrorBodySerializer,
            description="Refused; nothing was changed. `error` of the standard "
            "error body carries the text. The examples are every refusal this "
            "route gives (the texts are DRAFT until the owner approves them).",
            examples=refusals,
        ),
        401: OpenApiResponse(
            response=ErrorBodySerializer,
            description="Not signed in.",
            examples=[
                OpenApiExample(
                    "Not signed in",
                    value={
                        "success": False,
                        "message": UNAUTHENTICATED,
                        "error": {"field_errors": {"detail": UNAUTHENTICATED}},
                    },
                    response_only=True,
                )
            ],
        ),
        402: OpenApiResponse(
            response=ErrorBodySerializer,
            description="The teacher has no AI credits left (this route needs "
            "a balance even though changing a grade by hand spends nothing).",
        ),
        403: OpenApiResponse(
            response=ErrorBodySerializer,
            description="Not a teacher.",
            examples=[
                OpenApiExample(
                    "Not a teacher",
                    value={
                        "success": False,
                        "message": NOT_A_TEACHER,
                        "error": {"field_errors": {"detail": NOT_A_TEACHER}},
                    },
                    response_only=True,
                )
            ],
        ),
        404: OpenApiResponse(
            response=ErrorBodySerializer,
            description="No such submission, or it is not one of this " "teacher's.",
            examples=[
                OpenApiExample(
                    "Not found",
                    value={
                        "success": False,
                        "message": NOT_FOUND,
                        "error": {"field_errors": {"detail": NOT_FOUND}},
                    },
                    response_only=True,
                )
            ],
        ),
    }


RETRIEVE_DESCRIPTION = """\
The teacher's page of one submission: the grade, the review state and the
whole question-by-question breakdown.

- `question_breakdown`: one entry per question with the AI's rationale and
  evidence and `score_awarded`. After a teacher has changed a question's
  score (PATCH update-grade) that entry also carries `ai_score_awarded` (the
  AI's own score), `overridden_by_teacher`, `overridden_by` and
  `overridden_at`; an unchanged question has none of them.
- `manual_override`: `null` until somebody changes the grade by hand;
  afterwards who did (`by`), when (`at`), the total they left
  (`total_score`) and `reconciled`: true when that total was worked out from
  the question scores, false when only a total was set, so the questions may
  not add up to it.

Students are never sent `manual_override` or any of the per-question
override fields.
"""
