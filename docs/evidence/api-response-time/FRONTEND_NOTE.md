# API Response Time (P95) card: frontend note

Owner decision, 2026-12-17 (4A): a card on the Timing & Load page showing how
long the API takes to answer.

## Where it comes from

`GET /api/v1/beta-chart/timing-cards/?window=60d` (super admin only; built
by the Fixer) has an `api_response_time` object. `window` is `60d`
(default), `24h`, `7d` or `30d`, with the same 400 as the other Timing & Load
endpoints.

```json
"api_response_time": {
  "p50_ms": 84.6,
  "p95_ms": 412.5,
  "count": 18342,
  "measured_since": "2026-12-18T09:12:44.913000+00:00"
}
```

The figures above are made up for illustration.

- `p95_ms`: 95% of API requests in the window were answered in this many
  milliseconds or less. This is the card's main number.
- `p50_ms`: the median, for a smaller second line if wanted.
- `count`: how many API requests the figures are based on.
- `measured_since`: when timing began (the first request timed after the
  deploy) or, when later, the oldest hour still kept. If it is after the start of the window, the figures cover only
  part of it; you may show a hint such as "measured since 18 Dec". It is
  null only if the read could not get it.
- The whole object is `null` when no request was timed in the window (for
  example, right after the deploy). Show "No data yet", not 0.

## What is measured

- Every request under `/api/`, from when Django receives it to when the
  response is ready, every status included (errors too). Time spent waiting
  in the web server's queue before Django sees the request is not included.
- Not measured: health checks, the API docs (schema and Swagger page),
  Stripe's webhooks, CORS preflight (OPTIONS) requests, and file or
  streaming downloads.
- The numbers are estimated from time buckets (5, 10, 20, 30, 50, 75, 100,
  150, 200, 300, 500, 750 ms, 1, 1.5, 2, 3, 5, 7.5, 10, 15, 30 s), so they
  are accurate to within the bucket they fall in. A P95 of 30 s or more is
  shown as 30000.
- Hourly figures are kept 366 days, which covers the 12m window (hours timed
  before the 366-day keep went live were kept 60 days). Until the whole window has been
  timed and kept, the card covers only the time since `measured_since`.
