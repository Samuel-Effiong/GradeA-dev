"""The refusal sentences of PATCH submissions/{id}/update-grade.

Owner-approved wording (question scores 2026-12-02; the total-only ones
predate it), word for word. Plain strings, no imports, so the reason-code
catalogue (AutoGrader/reason_codes.py) can use them. Owner 4B (2026-12-03):
each is the message of a coded refusal. {question} is the question number
as the teacher sent it.
"""

NOTHING_TO_UPDATE = "Send a 'score', a 'question_scores' value, or both."
EMPTY_QUESTION_SCORES = "Send at least one question in 'question_scores'."
DUPLICATE_QUESTION = "Question {question} appears more than once in 'question_scores'."
NOT_A_NUMBER = "The score for question {question} must be a number."
TOO_MANY_DECIMALS = (
    "The score for question {question} can have at most 2 decimal places."
)
UNKNOWN_QUESTION = "Question {question} is not part of this submission."
OUT_OF_RANGE = "The score for question {question} must be between 0 and {max}."
UNREADABLE_BREAKDOWN = (
    "This submission's question-by-question grade can't be edited. Re-grade "
    "the submission first."
)
TOTAL_OVER_MAXIMUM = (
    "The question scores add up to {total}, which is more than the {max} "
    "points this assignment is worth."
)
TOTAL_DISAGREES = (
    "The score you sent ({sent}) does not match the question scores, which "
    "add up to {total}."
)
SCORE_NOT_A_NUMBER = "Score must be a number."
SCORE_OUT_OF_RANGE = "Score must be between 0 and {max} for this assignment."
NO_RECORDED_MAXIMUM = (
    "This submission has no recorded maximum points, so a percentage cannot "
    "be calculated. Re-grade the submission first."
)
NOT_GRADED = "Submission has not been graded yet."
