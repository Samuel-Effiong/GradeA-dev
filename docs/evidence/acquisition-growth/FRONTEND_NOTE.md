# User Acquisition & Paid Growth: frontend note

New chart for the super admin analytics page. Owner decisions: 2026-12-16.
It replaces Weekly Credit Trends **on the page**. `beta-chart/weekly-credit-trends/`
stays in the backend, because the custom AI prompt reads it. Don't call it
from the page any more.

## Endpoint

`GET /api/v1/beta-chart/acquisition-growth/?range=60d` (super admin only)

`range` is optional:
- `7d`, `30d`, `60d` (the default) or `90d`: that many UTC days ending today.
- `6m` or `12m`: from the day after the same date 6 or 12 calendar months
  ago, through today. For example, on 16 Dec `6m` is 17 Jun to 16 Dec.

Any other value, an empty one included, is a 400:

```json
{
  "success": false,
  "message": "Range: must be one of 7d, 30d, 60d, 90d, 6m, 12m.",
  "error": {"field_errors": {"range": ["must be one of 7d, 30d, 60d, 90d, 6m, 12m."]}}
}
```

## Response

```json
{
  "range": "7d",
  "start_date": "2026-12-10",
  "end_date": "2026-12-16",
  "days": 7,
  "previous_start_date": "2026-12-03",
  "previous_end_date": "2026-12-09",
  "paying_history_from": "2026-11-25T09:14:02Z",
  "series": [
    {"date": "2026-12-10", "new_registered_users": 3, "new_paying_users": 1},
    {"date": "2026-12-11", "new_registered_users": 0, "new_paying_users": 0}
  ],
  "totals": {
    "new_registered_users": {"current": 12, "previous": 8, "percent_change": 50.0},
    "new_paying_users": {"current": 3, "previous": 0, "percent_change": null}
  }
}
```

- `series`: one row per UTC day, oldest first. Every day of the period is
  there, and a day with nobody is `0`.
- `new_registered_users`: teachers who signed up themselves, counted on the
  day their email was verified. For a Google sign-up, that is the day the
  account activated.
  - Not counted: students, school admins and teachers invited by a school
    license. That holds even after an invited teacher verifies by resetting
    their password, or later buys their own plan.
  - Known miss: a sign-up whose free trial could not be started is not
    counted.
  - This line is complete for every day.
- `new_paying_users`: users who paid for the first time that day. This is
  the earliest start of a Stripe-billed individual plan, so each user counts
  once, ever.
  - **`null` means no data, not 0.** Days that begin before
    `paying_history_from` have no figure. Draw a gap or "no data" there, not
    a zero.
  - `paying_history_from` is `null` when every day has data.
- `totals.*`:
  - `current` is the period's total, and `previous` is the total for the
    same number of days just before `start_date`.
  - `percent_change` is (current − previous) / previous × 100, with 2
    decimals. It can be negative.
  - `percent_change` is `null` when `previous` is 0: show "no change data"
    or nothing, not "∞" or 0%.
  - A total that covers a no-data day is `null`, and so is its percent.
    This only happens on the paying line.
