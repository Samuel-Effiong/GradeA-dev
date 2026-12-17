"""Timing & Load headline cards (owner 2026-12-17, 1A 2A 3A; ruling B: their
own endpoint, GET beta-chart/timing-cards/).

Over the same window as the queue-pressure chart, with the shared rules of
billing.task_timing:

- grading_turnaround: grading jobs (submission_grading,
  batch_submission_grading) that ended SUCCESS in the window, from created_at
  to finished_at. Always grading: a feature filter does not apply.
- queue_wait: every AI job that started in the window, from created_at to
  started_at.
- success_rate: jobs that ended in the window (finished_at, else updated_at:
  rule 1b) as SUCCESS or FAILURE, each by its final status. Left out:
  CANCELLED, and FAILURE for credits (a file parked for credits, or an item
  stopped mid-batch when credits ran out): neither is the AI failing.
- api_response_time: from api_response_time() below, the request timer's
  per-hour histograms (AutoGrader.response_times, owner 2026-12-17, 4A).

A retried row (retry_count > 0) has no known queue start once it has run
(rule 1a), so it is in neither time card; its outcome still counts.

Percentiles are percentile_disc: with small counts, a real job's time rather
than one between two jobs. Every number comes from one SQL statement; no
Python sorting.
"""

from django.db import connection
from django.utils import timezone

from audit.enums import ReasonCode
from AutoGrader import response_times
from students.models import BackgroundProcessingTask

from . import task_timing
from .task_timing import CARDS_DEFAULT_WINDOW, FEATURES

GRADING_TYPES = [str(value) for value in FEATURES["grading"].types]
#: FAILURE codes that are a refusal for credits, not the AI failing.
CREDIT_CODES = [
    ReasonCode.INSUFFICIENT_CREDITS.value,
    ReasonCode.INSUFFICIENT_CREDITS_MID_BATCH.value,
]

_SQL = """
SELECT
    percentile_disc(0.5) WITHIN GROUP (ORDER BY turnaround) FILTER (WHERE is_turnaround),
    percentile_disc(0.95) WITHIN GROUP (ORDER BY turnaround) FILTER (WHERE is_turnaround),
    COUNT(*) FILTER (WHERE is_turnaround),
    percentile_disc(0.5) WITHIN GROUP (ORDER BY wait) FILTER (WHERE is_wait),
    percentile_disc(0.95) WITHIN GROUP (ORDER BY wait) FILTER (WHERE is_wait),
    COUNT(*) FILTER (WHERE is_wait),
    COUNT(*) FILTER (WHERE is_success),
    COUNT(*) FILTER (WHERE is_failure)
FROM (
    SELECT
        EXTRACT(EPOCH FROM task.finished_at - task.created_at) AS turnaround,
        (
            task.task_type = ANY(%(grading)s)
            AND task.status = %(success)s
            AND task.retry_count = 0
            AND task.finished_at >= %(start)s AND task.finished_at < %(end)s
            AND task.finished_at >= task.created_at
        ) AS is_turnaround,
        EXTRACT(EPOCH FROM task.started_at - task.created_at) AS wait,
        (
            task.retry_count = 0
            AND task.started_at >= %(start)s AND task.started_at < %(end)s
            AND task.started_at >= task.created_at
            {types}
        ) AS is_wait,
        (
            task.status = %(success)s
            AND ended.at >= %(start)s AND ended.at < %(end)s
            {types}
        ) AS is_success,
        (
            task.status = %(failure)s
            AND task.reason_code <> ALL(%(credit_codes)s)
            AND ended.at >= %(start)s AND ended.at < %(end)s
            {types}
        ) AS is_failure
    FROM {table} task
    CROSS JOIN LATERAL (
        SELECT COALESCE(task.finished_at, task.updated_at) AS at
    ) ended
    WHERE (task.started_at >= %(start)s AND task.started_at < %(end)s)
       OR (
           COALESCE(task.finished_at, task.updated_at) >= %(start)s
           AND COALESCE(task.finished_at, task.updated_at) < %(end)s
       )
) jobs
"""


def api_response_time(start, end):
    """Card 4: the API's response times over the hours of [start, end), as
    {"p50_ms", "p95_ms", "count", "measured_since"}, or None when no request
    was timed (or Redis can't be read). The card shows every field null
    then."""
    return response_times.summary(start, end)


def _seconds(value):
    return None if value is None else round(float(value), 1)


def _times(p50, p95, count):
    return {"p50_seconds": _seconds(p50), "p95_seconds": _seconds(p95), "count": count}


def cards(window=CARDS_DEFAULT_WINDOW, feature=None, now=None):
    """The endpoint's body."""
    now = now or timezone.now()
    params = task_timing.params(window, now, feature)
    params.update(grading=GRADING_TYPES, credit_codes=CREDIT_CODES)
    sql = _SQL.format(
        table=BackgroundProcessingTask._meta.db_table,
        types=task_timing.feature_clause(feature),
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        (turn_50, turn_95, turns, wait_50, wait_95, waits, wins, losses) = (
            cursor.fetchone()
        )

    ended = wins + losses
    api = api_response_time(params["start"], params["end"])
    return {
        "window": window,
        "start": params["start"],
        "end": params["end"],
        "as_of": now,
        "filters": {"feature": feature or None},
        "cards": {
            "grading_turnaround": _times(turn_50, turn_95, turns),
            "queue_wait": _times(wait_50, wait_95, waits),
            "success_rate": {
                "percent": round(wins * 100 / ended, 2) if ended else None,
                "success_count": wins,
                "failure_count": losses,
            },
            "api_response_time": api
            or {"p50_ms": None, "p95_ms": None, "count": None, "measured_since": None},
        },
    }
