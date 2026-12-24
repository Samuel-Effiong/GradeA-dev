"""Swagger text for PATCH submissions/{id}/update-grade and the teacher's
submission detail (owner, 2026-12-02: the Swagger UI is fully documented).

Every example below is checked against the real route's reply by
students/tests_question_scores_docs.py, so a change to a reply or a refusal
text fails there until the example is updated. The refusal texts were
approved by the owner on 2026-12-02 (students/question_scores.py).
"""

from drf_spectacular.utils import OpenApiExample, OpenApiResponse
from rest_framework import serializers

from audit.enums import ReasonCode
from AutoGrader.reason_codes import NO_REMEDIATION, CodedError, coded_body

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

### A published submission: the change waits for Publish

On a **published** submission the change is saved as a change **waiting
for Publish**, as an AI re-grade of a published submission is. Until the
teacher publishes it, the student, averages, reports and summaries keep the
previous grade, and the student is sent nothing.

- The reply's `score`, `score_percentage`, `max_points` and
  `question_breakdown` are the **previous** (published) grade.
- `pending_result` is the **waiting** grade: its `score`,
  `score_percentage` and `feedback.question_evaluations` carry the new
  numbers, and `pending_result.result_source` is `"teacher_edit"`.
- If an AI re-grade was already waiting, the change is made to it, and it
  keeps waiting.
- A change that sets a waiting hand change back to exactly the published
  numbers clears it (`pending_result` becomes null).
- POST `submissions/{id}/publish/` (or publishing all the assignment's
  grades) releases it: the grade becomes the new one, the student is sent
  the update notice, and `result_source` is `"teacher_edit"`. POST
  `submissions/{id}/discard-held-result/` throws it away.

Everything below happens to the grade the change is made to: the grade
itself on an unpublished submission, the waiting grade on a published one.

### What happens afterwards

On success, in the same save:

- **no AI runs, and no credits are needed or spent**. The written feedback the student
  reads keeps the AI's words; the numbers in it (the score sentence and each
  question's score and maximum) are updated to the new grade. A submission
  with no written feedback stays without it;
- `feedback_out_of_date` in the reply becomes **true** when there is written
  feedback: its words may still be about the old score. To have the AI write
  it again, call POST `submissions/{id}/refresh-feedback/`;
- a pending review flag on the submission is cleared and recorded as
  resolved by this change;
- the teacher's AI summary of the student is **not** refreshed. It is shown
  as out of date instead (`summary_out_of_date`,
  `ai_student_summary_out_of_date`);
- the stored answer document is rebuilt with the new score;
- the student is sent a notice that the grade was updated only when a
  waiting change is published.

The reply is the teacher's submission detail. Students are never sent
`manual_override`, `feedback_out_of_date`, `ai_score_awarded`,
`overridden_by_teacher`, `overridden_by` or `overridden_at`; they read the new scores and the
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
        "field it concerns (`error`, `detail` or the field's name); a coded "
        "refusal also carries `reason_code`, `error_class`, `remediation`, "
        "`retryable`, `params` and `reference`."
    )


#: Refusals the route does not give itself, so not coded: the serializer's
#: field error and the JSON parser's.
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


#: Stands for the request's own reference in the examples.
EXAMPLE_REFERENCE = "7e1c0a52-0000-4000-8000-0000000000aa"


def coded_example(error):
    """The whole body the coded refusal `error` renders as (owner 4B: the
    route's own refusals are coded)."""
    remediation = (
        NO_REMEDIATION if error._remediation == NO_REMEDIATION else error.remediation
    )
    body = coded_body(error.reason_code, error.params, str(error), remediation)
    body["reference"] = EXAMPLE_REFERENCE
    return {"success": False, "message": str(error), "error": {"field_errors": body}}


# name -> (the request that gives it, the coded refusal). Checked by the docs
# test, which makes each request on a fixture built for it.
_CODED = {
    "Nothing sent": ({}, qs.refused()),
    "Empty question_scores": (
        {"question_scores": {}},
        qs.refused("empty_question_scores"),
    ),
    "Unknown question": (
        {"question_scores": {"9": 1}},
        qs.refused("unknown_question", question="9"),
    ),
    "Score above the question's maximum": (
        {"question_scores": {"3": 6}},
        qs.refused("question_out_of_range", question="3", max=5),
    ),
    "Not a number": (
        {"question_scores": {"3": "8"}},
        qs.refused("question_not_a_number", question="3"),
    ),
    "More than 2 decimal places": (
        {"question_scores": {"3": 4.125}},
        qs.refused("too_many_decimals", question="3"),
    ),
    "The same question twice": (
        {"question_scores": {"3": 4, "03": 5}},
        qs.refused("duplicate_question", question="03"),
    ),
    "Score does not match the questions": (
        {"score": 20, "question_scores": {"3": 4}},
        qs.refused("total_disagrees", sent=20, total=14),
    ),
    "Total above the assignment's maximum": (
        {"question_scores": {"1": 10, "2": 10, "3": 5}},
        qs.refused("total_over_maximum", total=25, max=20),
    ),
    "Question grade cannot be edited (old submission)": (
        {"question_scores": {"3": 4}},
        qs.unreadable(),
    ),
    "Total only, outside 0 to the maximum": (
        {"score": 26},
        qs.refused("score_out_of_range", max=25),
    ),
    "Not graded yet": (
        {"score": 20},
        CodedError(
            ReasonCode.SUBMISSION_NOT_GRADED,
            variant="update_grade",
            remediation=NO_REMEDIATION,
        ),
    ),
}


def refusal_body(name):
    """The whole body of the refusal example `name`."""
    if name in _OTHER_BODIES:
        return _OTHER_BODIES[name]
    return coded_example(_CODED[name][1])


# name -> (the request that gives it, the refusal text), in the examples'
# order.
REFUSALS = {
    **{
        name: (request, str(error))
        for name, (request, error) in _CODED.items()
        if name != "Not graded yet"
    },
    "Total with more than 2 decimal places": (
        {"score": 20.125},
        "Score: Ensure that there are no more than 2 decimal places.",
    ),
    "Not graded yet": (_CODED["Not graded yet"][0], str(_CODED["Not graded yet"][1])),
}

#: What the route answers for the errors that are not its own.
UNAUTHENTICATED = "Please sign in to continue."
NOT_A_TEACHER = "You must be a teacher to access this endpoint."
NOT_FOUND = "We couldn't find that submission. It may have been deleted."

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
        "result_source": "teacher_edit",
        "grade_status": "GRADED",
        "is_published": True,
        "submission_date": "2026-12-02T10:35:28.660795Z",
        "raw_input": "(the answer document, rebuilt with the new score)",
        "formatted_grade": "(the written feedback: the AI's words, the new numbers)",
        "answers": [
            {"answer_html": "An answer.", "question_number": 1, "review_flag": None}
        ],
        "grading_state": "IDLE",
        "needs_review": False,
        "review_reasons": [
            {
                "type": "ai_reply_corrected",
                "repeated_questions": [2],
                "repeated_dropped": 1,
                "unmatched_dropped": 0,
                "message": (
                    "The AI's marking had an error that we corrected. "
                    "Please check this grade."
                ),
                "level": "assignment",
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
        "feedback_out_of_date": True,
        "feedback_edited": False,
        "scheduled_grading_at": None,
        "grading_task_name": None,
        "is_grading_scheduled": False,
        "upload_mismatch": None,
        "flagged_for_review": False,
        "pending_result": None,
        "pending_graded_at": None,
        "excused": False,
        "excused_at": None,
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
            "route gives.",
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
- `feedback_out_of_date`: true when the grade was changed by hand after the
  AI last wrote the feedback (`formatted_grade`): its numbers are up to date,
  its words may be about the old score. POST `refresh-feedback` writes it
  again, and the flag is false once the new feedback is saved. False when
  nobody changed the grade by hand or there is no written feedback.

Students are never sent `manual_override`, `feedback_out_of_date` or any of the per-question
override fields.
"""


# --- POST submissions/{id}/refresh-feedback/ (owner, 2026-12-02) ---

# Both refusals answer in the house coded envelope (SM review 2026-12-03).
# The 409's texts are the spec of REGRADE_AWAITING_APPROVAL (owner-approved
# D1); the 400 is SUBMISSION_NOT_GRADED's "refresh_feedback" variant.
REFRESH_FEEDBACK_NOT_GRADED_NEXT = "Grade it first, then refresh the feedback."


def coded_refusal_example(code, variant=None, remediation=None):
    """The whole body a coded refusal of this route renders as."""
    return coded_example(CodedError(code, variant=variant, remediation=remediation))


REFRESH_FEEDBACK_STARTED = "Refreshing the feedback"

REFRESH_FEEDBACK_SUMMARY = "Write a submission's feedback again with AI"

REFRESH_FEEDBACK_DESCRIPTION = """\
Asks the AI to write the feedback (`formatted_grade`) of a graded submission
again, from the grade as it is now. Use it after changing a grade by hand,
when `feedback_out_of_date` is true. The scores do not change.

- For the course's teacher only. It **spends AI credits**, so it needs a
  credit balance.
- The request body is optional. The reply is 202 with a `task_id`; follow
  the task as any other background task.
- New feedback replaces the teacher's edits of the feedback (Epic E3): they
  are deleted when the new feedback is saved. While the submission has
  edits, send `{"replace_edits": true}` after warning the teacher; without
  it the request is refused (409 FEEDBACK_HAS_EDITS) and nothing starts.
- The current feedback stays in place until the new one is saved. If the task
  fails, the current feedback stays.
- If the grade changes again while the AI is writing, the new feedback is not
  saved and `feedback_out_of_date` stays true. Ask again.
- A submission with a re-grade waiting for your approval is refused (409).
- Each `question_by_question_breakdown` entry holds that question's
  `strengths`, `areas_for_improvement` and, when the grading has it,
  `student_answer`. `general_feedback` holds what repeats across two or more
  questions, each line naming them: `strengths` and `areas_for_improvement`,
  at most 3 each, often empty.
  The top-level `strengths` and `areas_for_improvement` ("Question N: ...")
  are still sent, built from the per-question lists.
"""


def refresh_feedback_responses(task_serializer):
    """The responses of refresh-feedback."""

    def refused(description, name, body):
        return OpenApiResponse(
            response=ErrorBodySerializer,
            description=description,
            examples=[OpenApiExample(name, value=body, response_only=True)],
        )

    def detail(text):
        return {
            "success": False,
            "message": text,
            "error": {"field_errors": {"detail": text}},
        }

    return {
        202: OpenApiResponse(
            response=task_serializer,
            description="The AI is writing the feedback again.",
            examples=[
                OpenApiExample(
                    "Started",
                    value={
                        "success": True,
                        "message": REFRESH_FEEDBACK_STARTED,
                        "data": {
                            "submission_id": "0b9f3e0e-2c0a-4a55-9c7e-7e8c1d6d1a11",
                            "task_id": "5d0c2f7a-0000-4000-8000-00000000c001",
                            "message": REFRESH_FEEDBACK_STARTED,
                        },
                    },
                    response_only=True,
                )
            ],
        ),
        400: refused(
            "Not graded yet.",
            "Not graded yet",
            coded_refusal_example(
                ReasonCode.SUBMISSION_NOT_GRADED,
                variant="refresh_feedback",
                remediation=REFRESH_FEEDBACK_NOT_GRADED_NEXT,
            ),
        ),
        401: refused("Not signed in.", "Not signed in", detail(UNAUTHENTICATED)),
        402: OpenApiResponse(
            response=ErrorBodySerializer,
            description="The teacher has no AI credits left.",
        ),
        403: refused("Not a teacher.", "Not a teacher", detail(NOT_A_TEACHER)),
        404: refused(
            "No such submission, or it is not one of this teacher's.",
            "Not found",
            detail(NOT_FOUND),
        ),
        409: OpenApiResponse(
            response=ErrorBodySerializer,
            description="A re-grade of this submission is waiting for the "
            "teacher's approval, or the feedback has the teacher's edits and "
            "the request did not confirm replacing them. Nothing was started.",
            examples=[
                OpenApiExample(
                    "Re-grade waiting for approval",
                    value=coded_refusal_example(ReasonCode.REGRADE_AWAITING_APPROVAL),
                    response_only=True,
                ),
                OpenApiExample(
                    "Edited feedback, not confirmed",
                    value=coded_refusal_example(ReasonCode.FEEDBACK_HAS_EDITS),
                    response_only=True,
                ),
            ],
        ),
    }
