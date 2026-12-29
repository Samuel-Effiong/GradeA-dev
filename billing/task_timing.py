"""The timing rules of AI tasks (students.BackgroundProcessingTask rows), shared
by the Timing & Load page's chart (billing.queue_pressure) and its headline
cards (billing.timing_cards), so both read a row the same way (SM 2026-12-17,
rules 1a-1e; owner rulings 5A, 6, B).

Intervals are half-open [start, end).

- 1a Queued from created_at. A retried row (retry_count > 0) still PENDING is
  queued from updated_at, its reset; a retried row that started or ended has
  no known queue start, so its wait is not counted (its run is).
- 1b Queued until started_at, else finished_at; with neither, still open
  while PENDING, otherwise until updated_at (an ended row with no times ends
  when it was last written).
- 1c Processing only with a started_at: until finished_at; without one, open
  while STARTED, otherwise until updated_at.
- 1d An open interval runs to now.
- 1e Nobody counts as queued past QUEUED_CAP after their queue start, or as
  processing past PROCESSING_CAP after started_at: such a row is stale.
"""

from dataclasses import dataclass
from datetime import UTC, timedelta

from students.models import BackgroundTaskStatus, BackgroundTaskType

#: Past these a row is stale and no longer counts (more than twice the
#: longest Celery time limit, 50 minutes, for processing).
QUEUED_CAP = timedelta(hours=24)
PROCESSING_CAP = timedelta(hours=2)


@dataclass(frozen=True)
class Window:
    bucket: str
    step: timedelta
    buckets: int


#: Ruling 5A; 60d added by the owner 2026-12-17.
WINDOWS = {
    "24h": Window("hour", timedelta(hours=1), 24),
    "7d": Window("hour", timedelta(hours=1), 168),
    "30d": Window("day", timedelta(days=1), 30),
    "60d": Window("day", timedelta(days=1), 60),
}
#: The chart's default; the cards' is CARDS_DEFAULT_WINDOW (owner 2026-12-17).
DEFAULT_WINDOW = "24h"
CARDS_DEFAULT_WINDOW = "60d"


@dataclass(frozen=True)
class Feature:
    label: str
    types: tuple[str, ...]


T = BackgroundTaskType
#: Ruling 6: the feature filter's groups, in dropdown order (labels approved
#: by the owner 2026-12-17; re-approved in title case 2026-12-29).
FEATURES = {
    "grading": Feature("Grading", (T.SUBMISSION_GRADING, T.BATCH_SUBMISSION_GRADING)),
    "assignment_uploads": Feature(
        "Assignment Uploads",
        (T.ASSIGNMENT_EXTRACTION, T.ASSIGNMENT_REEXTRACTION, T.BATCH_ASSIGNMENT_UPLOAD),
    ),
    "answer_uploads": Feature(
        "Student Submissions", (T.ANSWER_EXTRACTION, T.BATCH_ANSWER_UPLOAD)
    ),
    "feedback": Feature("Feedback", (T.FORMATTED_GRADE,)),
    "student_summaries": Feature("Student Summaries", (T.STUDENT_SUMMARY,)),
    "lesson_creation": Feature("Lesson Creation", (T.LESSON_GENERATION,)),
}


def bounds(window, now):
    """[start, end) of the window: whole buckets, the last one the current
    UTC hour or day."""
    spec = WINDOWS[window]
    now = now.astimezone(UTC)
    if spec.bucket == "hour":
        last = now.replace(minute=0, second=0, microsecond=0)
    else:
        last = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = last - spec.step * (spec.buckets - 1)
    return start, last + spec.step


# Rules 1a-1c as SQL over a row aliased `task`, with the parameters of
# params() below.
Q_START = """CASE
            WHEN task.retry_count = 0 THEN task.created_at
            WHEN task.status = %(pending)s THEN task.updated_at
        END"""
Q_END = """COALESCE(
            task.started_at,
            task.finished_at,
            CASE WHEN task.status <> %(pending)s THEN task.updated_at END
        )"""
P_END = """COALESCE(
            task.finished_at,
            CASE WHEN task.status <> %(started)s THEN task.updated_at END
        )"""


def params(window, now, feature=None):
    """The SQL parameters every statement here shares."""
    start, end = bounds(window, now)
    values = {
        "pending": BackgroundTaskStatus.PENDING.value,
        "started": BackgroundTaskStatus.STARTED.value,
        "success": BackgroundTaskStatus.SUCCESS.value,
        "failure": BackgroundTaskStatus.FAILURE.value,
        "now": now,
        "start": start,
        "end": end,
        "queued_cap": QUEUED_CAP,
        "processing_cap": PROCESSING_CAP,
    }
    if feature:
        values["types"] = [str(value) for value in FEATURES[feature].types]
    return values


def feature_clause(feature):
    """`AND <the row's type is in the feature>`, or nothing; its values are
    the `types` parameter."""
    return "AND task.task_type = ANY(%(types)s)" if feature else ""
