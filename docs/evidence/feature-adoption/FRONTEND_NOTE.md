# Feature adoption: frontend note

New endpoint for the super admin analytics page. Owner decisions:
2026-12-16. Plan: `PLAN.md` in this folder.

## Endpoint

`GET /api/v1/beta-chart/feature-adoption/` (super admin only)

All query parameters are optional:
- `start_date`, `end_date`: `YYYY-MM-DD`, UTC days, both included.
  - Default: the 60 days ending today.
  - One date alone sets the other 60 days away (never past today).
  - There is no length limit.
- `plan`: the teacher's current plan. One of `trial`, `standard`, `pro`,
  `power`, `custom` or `license`.

A bad value is a 400 with a field error under its name: an invalid date, a
start after the end, an end after today, or an unknown plan.

`feature-usage-mix` is unchanged: lifetime figures for beta-program teachers
only. The new page should read this endpoint instead. Removing the old one
is a later task.

## Response

```json
{
  "window": {"start_date": "2026-10-18", "end_date": "2026-12-16", "days": 60},
  "filters": {"plan": null},
  "basis": {
    "active": "sign_in_or_activity",
    "plan": "current",
    "activity_from": "2026-02-17",
    "sign_in_days_from": "2026-12-17"
  },
  "active_teachers": 10,
  "cards": {
    "ai_usage_rate": {"percent": 70.0, "teachers_using_ai": 7, "active_teachers": 10},
    "ai_actions": {"total": 1425},
    "top_feature": {"feature": "Grading Assignment", "label": "Grading", "teachers": 7, "tied_with": []},
    "avg_features_per_teacher": {"average": 4.29, "teachers_using_ai": 7}
  },
  "feature_mix": {
    "grading_percent": 61.2, "creation_percent": 9.1, "feedback_percent": 6.4, "other_percent": 23.3,
    "avg_credits_grading": 2.5, "avg_credits_creation": 3.1, "avg_credits_feedback": 0.4, "avg_credits_other": 1.2,
    "primary_driver": "GRADING"
  },
  "feature_adoption": [
    {"feature": "Grading Assignment", "label": "Grading", "plan_gated": false,
     "teachers_used": 7, "eligible_teachers": 10, "percent": 70.0, "actions": 398}
  ]
}
```

(The numbers are made up for the example.)

- **Card 1** is `cards.ai_usage_rate`: of the active teachers, the percent
  who used at least one AI feature.
- **Card 2** is `cards.ai_actions.total`: all AI actions in the window,
  including automatic ones.
- **Card 3** is `cards.top_feature`: the feature used by the most active
  teachers, with that count.
  - Show `label`.
  - `tied_with` lists any features with the same count.
  - `feature` and `label` are null when nothing was used.
- **Card 4** is `cards.avg_features_per_teacher.average`: distinct AI
  features per active teacher who used at least one. It is null when there
  are none.
- **Donut:** `feature_mix`, the same four groups as before, but for the
  window. The averages are now named `avg_credits_*`, not `avg_tokens_*`.
- **Feature Adoption chart:** `feature_adoption`.
  - There is one bar per AI feature, always all 9, sorted by percent
    (highest first).
  - Show `label`.
  - The bar is `percent`, which is `teachers_used` of `eligible_teachers`.
  - `percent` is null when no teacher is eligible: show "no data", not 0%.
- **`basis`:** say "Active = had access" when `basis.active` is
  `access_only` (the window is older than the activity records). If you want
  a note for past end dates, `basis.plan` is `rebuilt` or
  `rebuilt_before_history`.
- **Percents** are numbers from 0 to 100 with 2 decimals.

## The 9 feature labels (owner-approved, verbatim)

Show `label`; `feature` is the stable key.

- Grading Assignment: "Grading"
- Answer Extraction: "Reading student answers"
- Assignment Extraction: "Assignment upload"
- Assignment Generation: "AI assignment creation"
- Lesson Generation: "AI lesson creation"
- Formatted Grade: "Student feedback"
- Student Summary: "Student summaries"
- Teacher Custom AI Prompt: "Ask AI"
- Weekly Course Summary: "Weekly course summary"
