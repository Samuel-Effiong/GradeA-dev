"""AI Processing Load & Queue Pressure (owner GO 2026-12-17; rulings 4A 5A 6).

How many AI tasks (students.BackgroundProcessingTask rows) are processing and
queued right now, and per UTC hour or day of a window the PEAK number at once
of each (ruling 4A), worked out in one SQL statement.

Time rules (SM 2026-12-17, 1a-1e). Intervals are half-open [start, end).

- Queued from created_at. A retried row (retry_count > 0) still PENDING is
  queued from updated_at, its reset; a retried row that started or ended has
  no known queue start, so its wait is not counted (its run is).
- Queued until started_at, else finished_at; with neither, still open while
  PENDING, otherwise until updated_at (an ended row with no times ends when
  it was last written).
- Processing only with a started_at: until finished_at; without one, open
  while STARTED, otherwise until updated_at.
- An open interval runs to now. Nobody counts as queued past QUEUED_CAP after
  its queue start, or as processing past PROCESSING_CAP after started_at:
  such a row is stale. Empty or backwards intervals are dropped.

The peak of a bucket is the larger of the level at its start and the highest
level reached inside it, from a running sum over the start (+1) and end (-1)
events of the window's intervals.
"""

from dataclasses import dataclass
from datetime import UTC, timedelta

from django.db import connection
from django.utils import timezone

from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
)

#: Past these a row is stale and no longer counts (more than twice the
#: longest Celery time limit, 50 minutes, for processing).
QUEUED_CAP = timedelta(hours=24)
PROCESSING_CAP = timedelta(hours=2)


@dataclass(frozen=True)
class Window:
    bucket: str
    step: timedelta
    buckets: int


WINDOWS = {
    "24h": Window("hour", timedelta(hours=1), 24),
    "7d": Window("hour", timedelta(hours=1), 168),
    "30d": Window("day", timedelta(days=1), 30),
}
DEFAULT_WINDOW = "24h"


@dataclass(frozen=True)
class Feature:
    label: str
    types: tuple[str, ...]


T = BackgroundTaskType
#: Ruling 6: the feature filter's groups, in dropdown order.
FEATURES = {
    "grading": Feature("Grading", (T.SUBMISSION_GRADING, T.BATCH_SUBMISSION_GRADING)),
    "assignment_uploads": Feature(
        "Assignment uploads",
        (T.ASSIGNMENT_EXTRACTION, T.ASSIGNMENT_REEXTRACTION, T.BATCH_ASSIGNMENT_UPLOAD),
    ),
    "answer_uploads": Feature(
        "Answer sheet uploads", (T.ANSWER_EXTRACTION, T.BATCH_ANSWER_UPLOAD)
    ),
    "feedback": Feature("Feedback", (T.FORMATTED_GRADE,)),
    "student_summaries": Feature("Student summaries", (T.STUDENT_SUMMARY,)),
    "lesson_creation": Feature("Lesson creation", (T.LESSON_GENERATION,)),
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


# Every value comes in as a parameter; only the optional task type clause and
# the table name are put in the text, both from our own constants.
_SQL = """
WITH tasks AS (
    SELECT
        CASE
            WHEN retry_count = 0 THEN created_at
            WHEN status = %(pending)s THEN updated_at
        END AS q_start,
        COALESCE(
            started_at,
            finished_at,
            CASE WHEN status <> %(pending)s THEN updated_at END
        ) AS q_end,
        started_at AS p_start,
        COALESCE(
            finished_at, CASE WHEN status <> %(started)s THEN updated_at END
        ) AS p_end
    FROM {table}
    WHERE created_at < %(end)s
      AND (
        created_at > %(queued_from)s
        OR updated_at > %(queued_from)s
        OR started_at > %(processing_from)s
      )
      {types}
),
intervals AS (
    SELECT 'q' AS kind, q_start AS s, q_end AS raw_end,
           q_start + %(queued_cap)s AS stale_at
    FROM tasks WHERE q_start IS NOT NULL
    UNION ALL
    SELECT 'p', p_start, p_end, p_start + %(processing_cap)s
    FROM tasks WHERE p_start IS NOT NULL
),
ended AS (
    SELECT kind, s, LEAST(COALESCE(raw_end, %(now)s), stale_at) AS e
    FROM intervals
),
clipped AS (
    SELECT kind, GREATEST(s, %(start)s) AS s, LEAST(e, %(end)s) AS e
    FROM ended
    WHERE s < %(end)s AND e > %(start)s AND e > s
),
events AS (
    SELECT kind, t, SUM(d) AS d
    FROM (
        SELECT kind, s AS t, 1 AS d FROM clipped
        UNION ALL
        SELECT kind, e, -1 FROM clipped
    ) moves
    GROUP BY kind, t
),
levels AS (
    SELECT kind, d,
           SUM(d) OVER (PARTITION BY kind ORDER BY t) AS level,
           EXTRACT(EPOCH FROM t - %(start)s) / %(step)s AS x
    FROM events
),
at_bounds AS (
    -- Events at or before a bucket's start make its starting level.
    SELECT kind, CEIL(x)::int AS k, SUM(d) AS d FROM levels GROUP BY 1, 2
),
inside AS (
    SELECT kind, FLOOR(x)::int AS k, MAX(level) AS level
    FROM levels WHERE x <> FLOOR(x) GROUP BY 1, 2
),
grid AS (
    SELECT kind, k
    FROM (VALUES ('q'), ('p')) kinds (kind)
    CROSS JOIN generate_series(0, %(buckets)s - 1) k
),
starts AS (
    SELECT grid.kind, grid.k,
           SUM(COALESCE(at_bounds.d, 0))
               OVER (PARTITION BY grid.kind ORDER BY grid.k) AS level
    FROM grid LEFT JOIN at_bounds USING (kind, k)
)
SELECT starts.kind, starts.k, GREATEST(starts.level, COALESCE(inside.level, 0))
FROM starts LEFT JOIN inside USING (kind, k)
UNION ALL
SELECT kind, -1, COUNT(*)
FROM intervals
WHERE raw_end IS NULL AND s <= %(now)s AND stale_at > %(now)s
GROUP BY kind
"""


def pressure(window=DEFAULT_WINDOW, feature=None, now=None):
    """The chart's body: header numbers, peaks per bucket, the feature list."""
    now = now or timezone.now()
    spec = WINDOWS[window]
    start, end = bounds(window, now)
    params = {
        "pending": BackgroundTaskStatus.PENDING.value,
        "started": BackgroundTaskStatus.STARTED.value,
        "now": now,
        "start": start,
        "end": end,
        "queued_from": start - QUEUED_CAP,
        "processing_from": start - PROCESSING_CAP,
        "queued_cap": QUEUED_CAP,
        "processing_cap": PROCESSING_CAP,
        "step": int(spec.step.total_seconds()),
        "buckets": spec.buckets,
    }
    types = ""
    if feature:
        types = "AND task_type = ANY(%(types)s)"
        params["types"] = [str(value) for value in FEATURES[feature].types]
    sql = _SQL.format(table=BackgroundProcessingTask._meta.db_table, types=types)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    peaks = {("q", k): 0 for k in range(spec.buckets)}
    peaks.update({("p", k): 0 for k in range(spec.buckets)})
    current = {"q": 0, "p": 0}
    for kind, k, value in rows:
        if k < 0:
            current[kind] = int(value)
        else:
            peaks[(kind, k)] = int(value)

    return {
        "window": window,
        "bucket": spec.bucket,
        "start": start,
        "end": end,
        "as_of": now,
        "filters": {"feature": feature or None},
        "currently_processing": current["p"],
        "currently_queued": current["q"],
        "series": [
            {
                "start": start + spec.step * k,
                "peak_queued": peaks[("q", k)],
                "peak_processing": peaks[("p", k)],
            }
            for k in range(spec.buckets)
        ],
        "features": [{"key": key, "label": f.label} for key, f in FEATURES.items()],
    }
