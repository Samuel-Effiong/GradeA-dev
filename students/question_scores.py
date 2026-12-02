"""A teacher changes individual question scores (owner, 2026-12-02).

`plan_question_scores` checks a request body against a saved grading result
and returns a plan, changing nothing. `QuestionScorePlan.apply` then writes
the plan into the result. The view calls them in that order under the
submission's row lock, so a refused request changes nothing.

Rules (the owner's decisions win over SPECIFICATION_V2.md section 1):

* Any score from 0 to the question's maximum, as sent. No snapping to a
  rubric level. At most 2 decimal places: the score columns hold 2, and the
  teacher's own numbers must not be silently rounded.
* The total is derived from ALL the questions, never sent: the stored scores
  are summed at full precision (Decimal) and the sum is rounded once, half
  up, to 2 decimals. That one number is the row's score, the summary's
  total, the verification note's manual_sum and manual_override.total_score.
  A stored score of an untouched question is left exactly as stored.
* Questions are matched with the grading pipeline's own key helper, so "3"
  and 3 are one question.
* On a changed question: score_awarded (and points_awarded where present)
  gets the new value; ai_score_awarded keeps the AI's value from the first
  change only; overridden_by_teacher, overridden_by and overridden_at say
  who and when. The AI's rationale and evidence are not touched.

No Django models here: it works on the feedback dictionary it is given.
"""

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ai_processor.services import AIProcessor

TWO_PLACES = Decimal("0.01")

# Owner-approved wording (2026-12-02): every refusal below, as written.
# {n} is the question number as the teacher sent it.
NOTHING_TO_UPDATE = "Send a 'score', a 'question_scores' value, or both."
EMPTY_QUESTION_SCORES = "Send at least one question in 'question_scores'."
DUPLICATE_QUESTION = "Question {n} appears more than once in 'question_scores'."
NOT_A_NUMBER = "The score for question {n} must be a number."
TOO_MANY_DECIMALS = "The score for question {n} can have at most 2 decimal places."
UNKNOWN_QUESTION = "Question {n} is not part of this submission."
OUT_OF_RANGE = "The score for question {n} must be between 0 and {max}."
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


class QuestionScoreError(Exception):
    """A refusal; its text is the 400's message."""


def number(value):
    """A JSON number for a Decimal: a whole value as an int."""
    value = Decimal(value)
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def _decimal(value):
    """A stored or sent number as a Decimal, or None when it is not a
    finite number (a boolean is not one)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return Decimal(str(value))


def round_total(total):
    return total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def percentage(total, max_total):
    return (total / max_total * 100).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _key(value):
    return AIProcessor._question_number_key(value)


@dataclass
class QuestionScorePlan:
    total: Decimal
    #: key -> (new Decimal score, the evaluation's index)
    changes: dict = field(default_factory=dict)

    def changed_scores(self, feedback):
        """(before, after) of the questions this plan really changes, keyed
        by the pipeline's question key as text, numbers only, for the
        audit's GRADE_CHANGE (owner 2026-12-02, Q4 = B). A question sent
        at the score it already holds is left out. Call before `apply`."""
        evaluations = feedback["question_evaluations"]
        before, after = {}, {}
        for key, (score, index) in self.changes.items():
            # Never None: the plan refused a breakdown with a non-number.
            old = _stored_score(evaluations[index])
            if old == score:
                continue
            before[str(key)] = number(old)
            after[str(key)] = number(score)
        return before, after

    def apply(self, feedback, *, by, at):
        """Write the plan into `feedback` (the result `plan_question_scores`
        was made from). `by` is the teacher's id, `at` the time as text."""
        evaluations = feedback["question_evaluations"]
        for _key_, (score, index) in self.changes.items():
            evaluation = evaluations[index]
            if "ai_score_awarded" not in evaluation:
                evaluation["ai_score_awarded"] = evaluation.get(
                    "score_awarded", evaluation.get("points_awarded")
                )
            evaluation["score_awarded"] = number(score)
            if "points_awarded" in evaluation:
                evaluation["points_awarded"] = number(score)
            evaluation["overridden_by_teacher"] = True
            evaluation["overridden_by"] = str(by)
            evaluation["overridden_at"] = at
        # The changed questions now hold the new numbers; an untouched one
        # shows exactly what is stored.
        listed = [_stored_raw(evaluation) for evaluation in evaluations]
        note = feedback.get("score_calculation_verification")
        note = dict(note) if isinstance(note, dict) else {}
        total = number(self.total)
        note["individual_scores"] = listed
        note["manual_sum"] = total
        note.setdefault("verification_status", "PASS")
        note["calculation_notes"] = (
            "Score arithmetic calculated by the system from the clamped "
            "per-question scores: "
            f"{' + '.join(str(s) for s in listed) or '0'} "
            f"= {total}. Model-reported totals are not used."
        )
        feedback["score_calculation_verification"] = note


def _stored_raw(evaluation):
    if "score_awarded" in evaluation:
        return evaluation["score_awarded"]
    return evaluation.get("points_awarded")


def _stored_score(evaluation):
    return _decimal(_stored_raw(evaluation))


def plan_question_scores(feedback, raw, *, max_total):
    """The plan for `raw` (the request's question_scores) against
    `feedback`, or a QuestionScoreError. Changes nothing. `max_total` is the
    assignment's maximum as a Decimal."""
    sent = _parse_sent(raw)

    evaluations = feedback.get("question_evaluations") if feedback else None
    if (
        not isinstance(evaluations, list)
        or not evaluations
        or not all(isinstance(e, dict) for e in evaluations)
    ):
        raise QuestionScoreError(UNREADABLE_BREAKDOWN)
    index_of = {}
    stored = []
    for index, evaluation in enumerate(evaluations):
        key = _key(evaluation.get("question_number"))
        score = _stored_score(evaluation)
        if (
            evaluation.get("question_number") is None
            or key in index_of
            or score is None
        ):
            raise QuestionScoreError(UNREADABLE_BREAKDOWN)
        index_of[key] = index
        stored.append(score)

    changes = {}
    for key, (label, value) in sent.items():
        if key not in index_of:
            raise QuestionScoreError(UNKNOWN_QUESTION.format(n=label))
        index = index_of[key]
        maximum = _decimal(evaluations[index].get("max_points"))
        if maximum is None or maximum < 0:
            raise QuestionScoreError(UNREADABLE_BREAKDOWN)
        if value < 0 or value > maximum:
            raise QuestionScoreError(
                OUT_OF_RANGE.format(n=label, max=f"{number(maximum):g}")
            )
        changes[key] = (value, index)
        stored[index] = value

    total = round_total(sum(stored, Decimal(0)))
    if total > max_total:
        raise QuestionScoreError(
            TOTAL_OVER_MAXIMUM.format(
                total=f"{number(total):g}", max=f"{number(max_total):g}"
            )
        )
    return QuestionScorePlan(total=total, changes=changes)


def _parse_sent(raw):
    """key -> (the key as sent, the score as a Decimal), in sent order."""
    if not isinstance(raw, dict) or not raw:
        raise QuestionScoreError(EMPTY_QUESTION_SCORES)
    sent = {}
    for label, value in raw.items():
        key = _key(label)
        if key in sent:
            raise QuestionScoreError(DUPLICATE_QUESTION.format(n=label))
        score = _decimal(value)
        if score is None:
            raise QuestionScoreError(NOT_A_NUMBER.format(n=label))
        try:
            whole_cents = score == score.quantize(TWO_PLACES)
        except InvalidOperation:
            whole_cents = False
        if not whole_cents:
            raise QuestionScoreError(TOO_MANY_DECIMALS.format(n=label))
        sent[key] = (label, score)
    return sent
