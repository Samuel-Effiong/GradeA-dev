# Peak Usage chart v2: frontend note

Owner, 2026-12-17. The Peak Usage chart gets a range picker and two more
measures, and now covers **every teacher on the platform**, not only the
beta cohort.

## The route

`GET /api/v1/beta-chart/peak-usage?range=60d` (super admins only; no
trailing slash).

The old `GET /api/v1/beta-chart/peak-usage-hours` is **unchanged** (beta
cohort, all time, credits only). The super admin's AI prompt still reads it,
so it stays. Point the chart at the new route.

### `range`

Same values and dates as the acquisition-growth chart:

| value | window |
|---|---|
| `7d`, `30d`, `60d` (default), `90d` | that many UTC days ending today |
| `6m`, `12m` | from the day after the same date 6 or 12 calendar months ago, through today (on 17 Dec, `6m` is 18 Jun to 17 Dec) |

Any other value (including `range=`) is a 400:

```json
{
  "success": false,
  "message": "Range: must be one of 7d, 30d, 60d, 90d, 6m, 12m.",
  "error": {"field_errors": {"range": ["must be one of 7d, 30d, 60d, 90d, 6m, 12m."]}}
}
```

## The answer

```json
{
  "range": "7d",
  "start_date": "2026-12-11",
  "end_date": "2026-12-17",
  "days": 7,
  "hours": [
    {
      "hour_24h": 0,
      "total_credits": 0,
      "avg_credits_per_day": 0.0,
      "unique_active_users": 0,
      "avg_active_users_per_day": 0.0,
      "ai_jobs": 0,
      "avg_ai_jobs_per_day": 0.0
    },
    {
      "hour_24h": 14,
      "total_credits": 84,
      "avg_credits_per_day": 12.0,
      "unique_active_users": 9,
      "avg_active_users_per_day": 3.43,
      "ai_jobs": 21,
      "avg_ai_jobs_per_day": 3.0
    }
  ]
}
```

(Two of the 24 rows shown.)

- `hours` always has **24 rows**, `hour_24h` 0 to 23 in order. An hour with
  nothing is all zeros, not missing.
- **Hours are UTC.** Convert for display if the chart shows local time.
- `days` is the number of days in the window, today included. Every average
  is divided by it, so today's later hours count as days even though they
  haven't happened yet.

| field | meaning |
|---|---|
| `total_credits` | AI credits used in that hour over the window (refunded usage left out), whole credits |
| `avg_credits_per_day` | `total_credits` / `days`, 2 decimals |
| `unique_active_users` | distinct teachers who used the app in that hour on any day of the window |
| `avg_active_users_per_day` | each day's distinct teachers in that hour, added up, / `days`, 2 decimals (a teacher active at 14:00 on 3 days adds 3) |
| `ai_jobs` | AI jobs started in that hour: one per non-refunded AI charge (a charge spread over two credit buckets is one job) |
| `avg_ai_jobs_per_day` | `ai_jobs` / `days`, 2 decimals |

`unique_active_users` and `avg_active_users_per_day` measure different
things: a teacher active at 14:00 on many days is 1 in the first and adds
one per day to the second.

## Wording

The chart's subtitle change ("reveals when teachers are most active") is
the frontend's own text; the backend sends no subtitle.
