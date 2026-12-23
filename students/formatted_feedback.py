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
#: Epic E3 (PLAN §3): the version of the formatter's prompt that wrote the
#: words, beside the stamp, so a teacher's edit can be labelled with it.
#: Words written before it was stamped have none ("unknown").
FORMATTER_PROMPT_VERSION = "formatter_prompt_version"


def stamp_formatted_at(formatted, *, prompt_version=None):
    """`formatted`, a formatter's result, saying when it was written and,
    given one, by which version of the formatter's prompt."""
    if isinstance(formatted, dict):
        formatted[FORMATTED_AT] = timezone.now().isoformat()
        if prompt_version:
            formatted[FORMATTER_PROMPT_VERSION] = prompt_version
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
