"""AI Processing Load & Queue Pressure (owner GO 2026-12-17; rulings 4A 5A 6).

How many AI tasks (students.BackgroundProcessingTask rows) are processing and
queued right now, and per bucket of a window (a UTC hour, day, week from
Monday or calendar month) the PEAK number at once of each (ruling 4A), worked
out in two SQL statements (the peaks; the numbers now).

The time rules (1a-1e) are billing.task_timing's, shared with the timing
cards.

The peak of a bucket is the larger of the level at its start and the highest
level reached inside it, from a running sum over the start (+1) and end (-1)
events of the window's intervals.

Hours, days and weeks have one length, so date_bin places a moment and
generate_series lists the buckets. Calendar months do not (owner 2026-12-30,
the 12m window): there the bucket is the moment's UTC month and the list is
the window's own month starts (task_timing.edges), so month lengths and the
year boundary are the calendar's.
"""

from django.db import connection
from django.utils import timezone

from students.models import BackgroundProcessingTask

from . import task_timing
from .task_timing import (
    DEFAULT_WINDOW,
    FEATURES,
    P_END,
    PROCESSING_CAP,
    Q_END,
    Q_START,
    QUEUED_CAP,
    WINDOWS,
)

#: The two kinds of interval, as the SQL numbers them.
QUEUED, PROCESSING = 0, 1

#: A moment's bucket and the list of buckets: for one fixed length, and for
#: calendar months (their starts come as the `starts` parameter).
_STEP_BIN = "date_bin(%(step)s, t, %(start)s)"
_STEP_GRID = "generate_series(%(start)s, %(last)s, %(step)s)"
_MONTH_BIN = "date_trunc('month', t AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
_MONTH_GRID = "unnest(%(starts)s::timestamptz[])"


# One kind's intervals inside the window, capped (1e) and clipped to it. Rows
# that can't reach the window are left out first: no interval runs past its
# start plus its cap.
_SPAN = """
SELECT GREATEST(s, %(start)s) AS s, LEAST(e, %(end)s) AS e
FROM (
    SELECT {s} AS s, LEAST(COALESCE({e}, %(now)s), {s} + {cap}) AS e
    FROM {table} task
    WHERE task.created_at < %(end)s
      AND (
        task.created_at > %(queued_from)s
        OR task.updated_at > %(queued_from)s
        OR task.started_at > %(processing_from)s
      )
      {types}
) span
WHERE s < %(end)s AND e > %(start)s AND e > s
"""

# Each start is a +1 move and each end a -1. Four plain scans in a UNION ALL,
# which Postgres streams straight into the one sort (a per-row LATERAL or a
# CTE read twice measured several times slower).
_PEAKS_SQL = """
WITH levels AS (
    -- The level after each move. At the same moment ends come before starts
    -- (half-open intervals), so no level here is above a real one.
    SELECT kind, t, d,
           SUM(d) OVER (
               PARTITION BY kind ORDER BY t, d ROWS UNBOUNDED PRECEDING
           ) AS level,
           {bin} AS bin
    FROM (
        SELECT 0 AS kind, s AS t, 1 AS d FROM ({queued}) q1
        UNION ALL SELECT 0, e, -1 FROM ({queued}) q2
        UNION ALL SELECT 1, s, 1 FROM ({processing}) p1
        UNION ALL SELECT 1, e, -1 FROM ({processing}) p2
    ) moves
),
per_bin AS (
    SELECT kind, bin,
           SUM(d) AS moved,
           SUM(d) FILTER (WHERE t > bin) AS moved_inside,
           MAX(level) FILTER (WHERE t > bin) AS top_inside
    FROM levels
    GROUP BY kind, bin
),
grid AS (
    SELECT kind, bin
    FROM (VALUES (0), (1)) kinds (kind)
    CROSS JOIN {grid} bin
)
-- A bucket opens at the level after every move up to and including its
-- first instant; its peak is the higher of that and any level inside it.
SELECT grid.kind, grid.bin,
       GREATEST(
           SUM(COALESCE(per_bin.moved, 0))
               OVER (PARTITION BY grid.kind ORDER BY grid.bin)
               - COALESCE(per_bin.moved_inside, 0),
           COALESCE(per_bin.top_inside, 0)
       )
FROM grid LEFT JOIN per_bin USING (kind, bin)
"""

# Right now: the open, not yet stale rows. PENDING and STARTED rows only
# (status is indexed).
_NOW_SQL = """
SELECT
    COUNT(*) FILTER (
        WHERE {q_end} IS NULL
          AND {q_start} <= %(now)s
          AND {q_start} + %(queued_cap)s > %(now)s
    ),
    COUNT(*) FILTER (
        WHERE task.started_at IS NOT NULL
          AND {p_end} IS NULL
          AND task.started_at <= %(now)s
          AND task.started_at + %(processing_cap)s > %(now)s
    )
FROM {table} task
WHERE task.status IN (%(pending)s, %(started)s)
  {types}
"""


def _statements(types, months=False):
    """The two statements' text. Only our own constants go in: the table
    name, the bucket expressions and, with a feature, a fixed clause whose
    values are parameters."""
    table = BackgroundProcessingTask._meta.db_table

    def span(s, e, cap):
        return _SPAN.format(s=s, e=e, cap=cap, table=table, types=types)

    peaks = _PEAKS_SQL.format(
        queued=span(Q_START, Q_END, "%(queued_cap)s"),
        processing=span("task.started_at", P_END, "%(processing_cap)s"),
        bin=_MONTH_BIN if months else _STEP_BIN,
        grid=_MONTH_GRID if months else _STEP_GRID,
    )
    now = _NOW_SQL.format(
        q_start=Q_START, q_end=Q_END, p_end=P_END, table=table, types=types
    )
    return peaks, now


def pressure(window=DEFAULT_WINDOW, feature=None, now=None):
    """The chart's body: header numbers, peaks per bucket, the feature list."""
    now = now or timezone.now()
    spec = WINDOWS[window]
    params = task_timing.params(window, now, feature)
    start, end = params["start"], params["end"]
    starts = task_timing.edges(window, now)[:-1]
    months = spec.step is None
    params.update(
        queued_from=start - QUEUED_CAP,
        processing_from=start - PROCESSING_CAP,
    )
    if months:
        params.update(starts=starts)
    else:
        params.update(step=spec.step, last=starts[-1])
    peaks_sql, now_sql = _statements(task_timing.feature_clause(feature), months)
    with connection.cursor() as cursor:
        cursor.execute(peaks_sql, params)
        rows = cursor.fetchall()
        cursor.execute(now_sql, params)
        queued_now, processing_now = cursor.fetchone()

    peaks = {(kind, bin): int(value) for kind, bin, value in rows}

    return {
        "window": window,
        "bucket": spec.bucket,
        "start": start,
        "end": end,
        "as_of": now,
        "filters": {"feature": feature or None},
        "currently_processing": processing_now,
        "currently_queued": queued_now,
        "series": [
            {
                "start": bin,
                "peak_queued": peaks.get((QUEUED, bin), 0),
                "peak_processing": peaks.get((PROCESSING, bin), 0),
            }
            for bin in starts
        ],
        "features": [{"key": key, "label": f.label} for key, f in FEATURES.items()],
    }
