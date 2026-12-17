# Daily AI credit usage chart: frontend note

Owner decision, 2026-12-17: one daily chart of AI credits replaces two charts
on the super admin's analytics page.

## What changes on the page

- **Remove** the Week over Week Usage chart and the Daily Credit Burn chart.
- **Add** one chart, fed by the new endpoint below.
- The two old feeds stay in the backend, unchanged:
  `GET beta-chart/weekly-credit-trends/` and
  `GET beta-chart/daily-credit-consumption/`. The page just stops calling
  them. (The custom AI prompt still reads the weekly one.)

## The endpoint

`GET /api/v1/beta-chart/credit-usage/?range=60d`

Super admin only (other users get 403).

`range` is optional. It takes the same values as the acquisition chart:

| value | period |
|---|---|
| `7d`, `30d`, `60d` (default), `90d` | that many UTC days ending today |
| `6m`, `12m` | from the day after the same date 6 or 12 months ago, through today (on 17 Dec, `6m` is 18 Jun to 17 Dec) |

Any other value (including an empty `range=`) is a 400:

```json
{
  "success": false,
  "message": "Range: must be one of 7d, 30d, 60d, 90d, 6m, 12m.",
  "error": {"field_errors": {"range": ["must be one of 7d, 30d, 60d, 90d, 6m, 12m."]}}
}
```

## The response

```json
{
  "range": "7d",
  "start_date": "2026-12-11",
  "end_date": "2026-12-17",
  "days": 7,
  "previous_start_date": "2026-12-04",
  "previous_end_date": "2026-12-10",
  "series": [
    {"date": "2026-12-11", "credits": 412},
    {"date": "2026-12-12", "credits": 96},
    {"date": "2026-12-13", "credits": 0},
    {"date": "2026-12-14", "credits": 538},
    {"date": "2026-12-15", "credits": 640},
    {"date": "2026-12-16", "credits": 377},
    {"date": "2026-12-17", "credits": 121}
  ],
  "totals": {"current": 2184, "previous": 1820, "percent_change": 20.0}
}
```

The figures above are made up for illustration.

- `series` has one entry for every UTC day of the period, oldest first. A
  day with no usage is `0`; no day is ever missing, so the frontend doesn't
  need to fill gaps.
- `credits` are AI credits (the same unit as the wallet), whole numbers.
- `totals.current` is the period's total; `totals.previous` is the total of
  the same number of days just before `start_date`
  (`previous_start_date` to `previous_end_date`).
- `totals.percent_change` is the change from `previous` to `current`, in
  percent with 2 decimals (`20.0` means up 20%, `-66.67` means down
  66.67%). It is `null` when `previous` is 0, so show "no comparison" or
  similar, not 0% or infinity. Usage records start on 26 Mar 2026, so a long
  range (for example `12m`) will usually have a `null` here.
- Each day and each total are rounded on their own, so `totals.current` can
  differ from the sum of the `series` values by a credit or so. Show the
  totals as given.

## Who is counted

All teachers on the platform, not only the beta cohort. Refunded charges
are left out. School admins' charges (for example the weekly school summary),
students' and super admins' are not included.
