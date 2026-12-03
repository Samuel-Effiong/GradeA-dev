"""The formatted grade after a teacher's hand edit (owner, 2026-12-02, 1B).

A hand edit keeps the AI's words and only brings their numbers up to date,
so the words may be about the old score. The teacher (never a student) is
told by `feedback_out_of_date`: the time of the hand edit against the time
the formatter last wrote the feedback, `formatted_at`, which it puts into
the formatted grade itself. The student's projection copies sections by
name, so the stamp never reaches a student."""

from datetime import datetime

from django.utils import timezone

from .feedback_projection import read_formatted_grade

FORMATTED_AT = "formatted_at"


def stamp_formatted_at(formatted):
    """`formatted`, a formatter's result, saying when it was written."""
    if isinstance(formatted, dict):
        formatted[FORMATTED_AT] = timezone.now().isoformat()
    return formatted


def _moment(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if timezone.is_aware(moment) else None


def feedback_out_of_date(submission) -> bool:
    """True when the grade was changed by hand after the feedback was last
    worded. Feedback with no readable stamp counts as worded before the
    edit; with no feedback, or no hand edit, nothing is out of date."""
    feedback = submission.feedback if isinstance(submission.feedback, dict) else {}
    marker = feedback.get("manual_override")
    edited_at = _moment(marker.get("at")) if isinstance(marker, dict) else None
    if edited_at is None or not submission.formatted_grade:
        return False
    formatted = read_formatted_grade(submission.formatted_grade) or {}
    worded_at = _moment(formatted.get(FORMATTED_AT))
    return worded_at is None or worded_at < edited_at
