# Timing & Load page: frontend note (queue pressure chart and headline cards)

New chart for the super admin analytics page. Owner decisions: 2026-12-17.
It shows how many AI tasks are running and waiting right now. For each hour
or day, it also shows the most that were running and waiting at the same
moment.

## Endpoint

`GET /api/v1/beta-chart/queue-pressure/?window=24h&feature=grading` (super admin only)

Both parameters are optional.

`window`:
- `24h` (the default): 24 hourly points, ending with the current UTC hour.
- `7d`: 168 hourly points, ending with the current UTC hour.
- `30d`: 30 daily points, ending today (UTC).
- `60d`: 60 daily points, ending today (UTC).

`feature`: one of the `key` values in `features` (below). With it, only that
feature's tasks are counted. Leave it out to count every AI task.

Any other value, an empty one included, is a 400:

```json
{
  "success": false,
  "message": "Window: must be one of 24h, 7d, 30d, 60d.",
  "error": {"field_errors": {"window": ["must be one of 24h, 7d, 30d, 60d."]}}
}
```

```json
{
  "success": false,
  "message": "Feature: must be one of grading, assignment_uploads, answer_uploads, feedback, student_summaries, lesson_creation.",
  "error": {"field_errors": {"feature": ["must be one of grading, assignment_uploads, answer_uploads, feedback, student_summaries, lesson_creation."]}}
}
```

## Response

```json
{
  "window": "24h",
  "bucket": "hour",
  "start": "2026-12-16T13:00:00Z",
  "end": "2026-12-17T13:00:00Z",
  "as_of": "2026-12-17T12:30:00Z",
  "filters": {"feature": null},
  "currently_processing": 3,
  "currently_queued": 12,
  "series": [
    {"start": "2026-12-16T13:00:00Z", "peak_queued": 4, "peak_processing": 2},
    {"start": "2026-12-16T14:00:00Z", "peak_queued": 0, "peak_processing": 0}
  ],
  "features": [
    {"key": "grading", "label": "Grading"},
    {"key": "assignment_uploads", "label": "Assignment uploads"},
    {"key": "answer_uploads", "label": "Answer sheet uploads"},
    {"key": "feedback", "label": "Feedback"},
    {"key": "student_summaries", "label": "Student summaries"},
    {"key": "lesson_creation", "label": "Lesson creation"}
  ]
}
```

- `currently_processing` and `currently_queued`: the header numbers, the
  tasks running and waiting at `as_of`.
- `series`: one point per bucket (`bucket` is `"hour"` or `"day"`), oldest
  first. Every bucket is there, and a bucket with nothing is `0`.
  - `start` is the bucket's start in UTC. Turn it into the viewer's local
    time for the axis.
  - The last bucket is the current hour or day, so it is still filling.
- `peak_queued` and `peak_processing`: the **most** tasks waiting, or
  running, at the same moment in that bucket. A peak is not a total, so
  don't add buckets together. The two lines are separate peaks and may come
  from different moments.
- `start` and `end` (top level): the whole window. `end` is the end of the
  last bucket.
- `filters.feature`: the feature asked for, or `null`.
- `features`: the dropdown's options, in order. Show `label` and send `key`.

## What counts

- A task waits from when it was made until it starts. If it ends without
  starting (for example, it was cancelled), it waits until it ends.
- A task the teacher retried waits from the retry. Once it has started, that
  wait no longer shows. Its run does.
- A task runs from its start until it ends.
- A task waiting more than 24 hours, or running more than 2 hours, is stuck.
  It stops counting at that point, in the chart and in the header numbers.
- Files waiting for credits are not in the queue. They are failed items the
  teacher can retry, so they never count as waiting.

# Timing & Load headline cards

The page makes two calls with the same `window` and `feature`: the cards
below for the top of the page, and the chart above.

## Endpoint

`GET /api/v1/beta-chart/timing-cards/?window=60d&feature=grading` (super admin only)

`window` and `feature` take the chart's values and give the same 400s. Here
`window` defaults to `60d` (the chart's default stays `24h`). The cards cover
the window's whole span (`start` to `end`).

## Response

```json
{
  "window": "60d",
  "start": "2026-10-19T00:00:00Z",
  "end": "2026-12-18T00:00:00Z",
  "as_of": "2026-12-17T12:30:00Z",
  "filters": {"feature": null},
  "cards": {
    "grading_turnaround": {"p50_seconds": 42.0, "p95_seconds": 310.5, "count": 128},
    "queue_wait": {"p50_seconds": 1.2, "p95_seconds": 48.0, "count": 402},
    "success_rate": {"percent": 97.25, "success_count": 389, "failure_count": 11},
    "api_response_time": {
      "p50_ms": 84.6,
      "p95_ms": 412.5,
      "count": 18342,
      "measured_since": "2026-12-17T09:12:44Z"
    }
  }
}
```

- `grading_turnaround`: grading jobs that succeeded in the window, from the
  teacher's request to the result. **Always grading**: `feature` doesn't
  change this card.
- `queue_wait`: AI jobs that started in the window, from the request to the
  start. It follows `feature`.
- `success_rate`: AI jobs that ended in the window and succeeded or failed.
  It follows `feature`.
  - Each job counts once, by how it ended.
  - Cancelled jobs and files refused for credits are left out.
  - `percent` has 2 decimals.
- `api_response_time`: API requests timed in the window, filled from
  `measured_since` on (when timing began). Every field is `null` when no
  request was timed. See docs/evidence/api-response-time/FRONTEND_NOTE.md
  for its fields and how to show it.
- Times are seconds with 1 decimal.
  - `p50_seconds` is the median job.
  - `p95_seconds` is a real job's time: 95% of the jobs took that long or
    less.
- **A card with no jobs** has `count: 0` and `null` numbers. Show "no data",
  not 0. The same goes for `success_rate` with both counts 0.
- A job the teacher retried is left out of both times, because once it has
  run, its wait isn't known. Its result still counts in `success_rate`.
