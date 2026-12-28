"""
A paper whose total score doesn't match the sum of its question scores
(owner, 2026-12-13).

Always worked out from the row's own numbers, so it can't go stale: a stored
entry only puts the paper in the teacher's review queue, and is never sent.

Owner, 2026-12-15: the flag and the queue, whoever made the numbers differ,
the teacher's own total-only edit included. Numbers that match clear it, and
so does "Mark reviewed", until a save changes a score again and the numbers
still differ. A student is told nothing. (Until then a teacher's own edit was
flagged and kept out of the queue: `needs_queue`, which 0051 still uses.)

No model imports: the migrations that flag older papers (0051, 0052) import
this.
`row` is a submission, or anything with its score, ai_score, feedback,
was_regraded and graded_at.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

SCORE_MISMATCH = "score_mismatch"

#: A total is rounded once, to 2 decimals, so it may differ by this much.
TOLERANCE = Decimal("0.01")
#: Beyond any score (the column holds 6 digits): damaged data, not a number.
LARGEST = Decimal(10) ** 9


def _decimal(value):
    """A column's number as a Decimal (a held result has it as text), or
    None when it is not a number a score can be."""
    if value is None or isinstance(value, bool):
        return None
    try:
        found = Decimal(str(value))
    except InvalidOperation:
        return None
    return found if found.is_finite() and abs(found) < LARGEST else None


def _questions_total(feedback):
    """The sum of the question scores, or None when there is no breakdown or
    a question has no numeric score."""
    evaluations = (
        feedback.get("question_evaluations") if isinstance(feedback, dict) else None
    )
    if not isinstance(evaluations, list) or not evaluations:
        return None
    total = Decimal(0)
    for evaluation in evaluations:
        if not isinstance(evaluation, dict):
            return None
        score = evaluation.get("score_awarded", evaluation.get("points_awarded"))
        score = _decimal(score) if isinstance(score, (int, float)) else None
        if score is None:
            return None
        total += score
    return total


def _differ(one, other):
    return abs(one - other) > TOLERANCE


def _mismatch(row):
    """(the total, the questions' sum) when they don't match, else None."""
    if row.graded_at is None:
        return None
    score, questions = _decimal(row.score), _questions_total(row.feedback)
    if score is None or questions is None or not _differ(score, questions):
        return None
    return score, questions


def _number(value):
    """A JSON number with at most 2 decimals, a whole one as an int. Two
    numbers further apart than the tolerance stay different."""
    value = value.quantize(TOLERANCE, rounding=ROUND_HALF_UP)
    return int(value) if value == value.to_integral_value() else float(value)


def numbers(row):
    """(the total, the questions' sum) as they are, each None when it is not
    a number: what a save compares to tell whether it changed a score."""
    return _decimal(row.score), _questions_total(row.feedback)


def adjusted_numbers(feedback):
    """(total, maximum, questions' sum) as text, from a grading result's own
    summary, when its total doesn't match its question scores; else None
    (a number missing or not a number included). For the plain words about
    a teacher's overall-only edit (students/feedback_projection.py)."""
    summary = feedback.get("grading_summary") if isinstance(feedback, dict) else None
    if not isinstance(summary, dict):
        return None
    total, maximum = (
        _decimal(value) if isinstance(value, (int, float, str)) else None
        for value in (summary.get("total_score"), summary.get("max_total_points"))
    )
    questions = _questions_total(feedback)
    if None in (total, maximum, questions) or not _differ(total, questions):
        return None
    return tuple(str(_number(value)) for value in (total, maximum, questions))


def reason_for(row):
    """The review reason of a row whose numbers don't match, else None."""
    found = _mismatch(row)
    if found is None:
        return None
    score, questions = found
    return {
        "type": SCORE_MISMATCH,
        "total_score": _number(score),
        "questions_total": _number(questions),
    }


def needs_queue(row):
    """The rule of 2026-12-13, kept for migration 0051 only: True when the
    numbers don't match and no teacher made them differ."""
    found = _mismatch(row)
    if found is None:
        return False
    marker = row.feedback.get("manual_override")
    if isinstance(marker, dict):
        return marker.get("reconciled") is not False
    # An edit made before the marker existed (2026-12-02): the AI's own
    # total is the questions' sum, and the teacher's is not.
    ai_score = _decimal(row.ai_score)
    by_hand = row.was_regraded and ai_score is not None
    return not (by_hand and not _differ(ai_score, found[1]))


def message(reason):
    """The sentence of one reason, or None when it holds no numbers."""
    numbers = [
        _decimal(reason.get(name)) for name in ("total_score", "questions_total")
    ]
    if None in numbers:
        return None
    total, questions = (str(_number(value)) for value in numbers)
    return (
        f"The total score ({total}) doesn't match the sum of the question "
        f"scores ({questions})."
    )
