# Feature adoption analytics: plan

Super admin analytics: four new summary cards, the feature donut over a
date window, and a Feature Adoption chart. Plan only; nothing is built until
the owner signs off.

- Base: origin/beta 37f22eda2. Branch: task/feature-adoption.
- Owner rulings used here (2026-12-16): 1A, 2C, 3A, 4B, 5A and 6A, plus
  "Card 2 is simply the total number of AI actions in the window".
- Owner answers to the plan's questions (2026-12-16) are in section 13 and
  folded into the sections below. The owner has not yet signed off the
  plan: nothing is built.
- Beta numbers below come from a read-only count on the beta database on
  2026-12-16. Only numbers were printed.

## 1. What exists today

- `GET /api/v1/beta-chart/feature-usage-mix/` (`BetaAnaylicChartViewSet.feature_usage_mix`,
  billing/views.py ~L2114, route name `beta-chart-feature-usage-mix`).
  - Four shares of credits: grading, creation, feedback and other. Also the
    average credits per action in each group, analytics views, and
    `primary_driver`.
  - Lifetime figures, beta-cohort teachers only (`get_teacher_beta_profiles`).
  - The shares come from the BetaProfile counters (`credits_used_*`). The
    action counts come from the cohort's non-refunded CreditUsageLog rows.
  - The donut draws the same data.
- Two other readers call `feature_usage_mix(request)` directly:
  - The beta user detail embeds its own per-profile `feature_mix` (~L2780).
    It is separate code, so this plan doesn't touch it.
  - `analytics/beta/custom-ai-prompt` (~L2905) puts the result into the
    super admin AI prompt's context.

  Changing what feature-usage-mix returns by default would therefore change
  three things at once: the current frontend, the AI prompt's context, and
  its tests (billing/tests/test_analytics_credit_units.py).

## 2. What beta holds (read-only count, 2026-12-16)

- Teachers: 150 in total, 73 of them with `is_active`. By current plan:
  79 with no plan, 44 Individual Standard, 21 on a school license (Pro),
  4 Individual Power, 2 Individual Pro. No active trials today.
- AI charges in the last 60 days: 1,520 usage rows, 1,430 of them not
  refunded. All were billed to teachers. Rows all time: 7,765; the oldest is
  from 2026-03-26.
- Rows (not refunded) by `feature`, all time and last 60 days, with the
  number of teachers in the last 60 days:
  - Grading Assignment: 4,301, 398, 7 teachers
  - Answer Extraction: 1,473, 310, 6
  - Weekly Course Summary: 853, 510, 3
  - Formatted Grade: 371, 54, 5
  - Student Summary: 361, 60, 6
  - Assignment Extraction: 231, 76, 6
  - Assignment Generation: 49, 9, 4
  - Teacher Custom AI Prompt: 18, 8, 2
  - Lesson Generation: 1, 1, 1
  - `manual_drain`: 4, 4, 1. This is not an AI feature: it is a QA
    credit drain, and no application code writes it.
  - Schooladmin Custom AI Prompt: 4, 0, 0. This is a school admin's, not a
    teacher's.
- Sign-ins and activity:
  - 10 teachers have `last_login` in the last 60 days. `last_login` has been
    stamped on password and Google sign-ins only since 2026-09-29
    (`users.services.stamp_last_login`), and 133 teachers have none.
  - 9 teachers have UserActivity rows in the last 60 days. The middleware
    writes at most one row per user per 5 minutes on authenticated requests.
    Its rows go back to 2026-02-17 (177,204 rows), and nothing deletes them.
- **2 teachers were charged for AI in the last 60 days with no sign-in and
  no activity at all.** Their charges are automatic: the weekly course
  summary (a Celery beat job, `dashboard.tasks.send_weekly_course_summaries`)
  and the daily student-summary refresh (`classrooms/summary_refresh.py`).
  Owner ruling 2B (section 13).
- One charge can write more than one usage row: a charge that drains two
  credit buckets writes one row per bucket (`CreditWallet.consume_credits`).
  In the last 60 days, the 1,430 rows are 1,425 charges. The plan counts
  charges (section 5).
- Size: this is tiny. Section 7 gives the cost.

## 3. Recommendation: a new endpoint

**`GET /api/v1/beta-chart/feature-adoption/`**: a new action on
`BetaAnaylicChartViewSet`, route name `beta-chart-feature-adoption`,
super admin only (the viewset's `IsSuperAdmin`).

- It returns all four cards, the windowed donut and the adoption bars in
  one response, so a date or plan change is one request.
- `feature-usage-mix` stays exactly as it is, and so do the AI prompt's
  context and the current page. Once the frontend has switched, removing or
  narrowing the old endpoint is a later task, like the old top-level lists
  in per-question feedback.
- Why not extend feature-usage-mix with query parameters: the owner's
  default (last 60 days, all teachers) differs from today's default
  (lifetime, beta cohort). Reaching the new numbers would then need a
  parameter that switches the meaning of every field, and the AI prompt
  context would still read the old meaning. One endpoint per meaning is
  easier to document and test.

## 4. Query parameters and validation

All optional. A bad value is a 400 in the house error shape, with one field
error per parameter (a DRF query serializer, `FeatureAdoptionQuerySerializer`).
These are super admin filter errors, not a teacher-facing recoverable error,
so no new BE-A-06 reason code is needed.

- `start_date`, `end_date`: ISO dates (`YYYY-MM-DD`), UTC days, both
  inclusive.
  - Default: `end_date` is today (UTC) and `start_date` is 59 days before
    it, so the window is 60 days.
  - If only one is given, the other is set 60 days away from it. A
    `start_date` alone that would put the end after today ends today.
  - Refused (400):
    - a date that isn't a real date;
    - `start_date` after `end_date`;
    - `end_date` after today.

    There is no cap on the window's length (6B).
- `plan`: the teacher's CURRENT plan (6A). One of:
  - `trial`: an active individual subscription that is a trial (`is_trial`,
    or plan tier TRIAL);
  - `standard`, `pro`, `power`, `custom`: an active individual paid plan of
    that tier, not a trial;
  - `license`: an active school-license teacher allocation.

  The current plan comes from the user list's own lookup
  (`users.user_list` `current_plan_id`, `plan_tier`, `plan_category`). Its
  precedence (license > individual) is billing's own
  (`access_control._resolve_access_context`), so this matches the user list
  and its filters. Any other value is refused (400). There is no `beta`
  value: a BETA-tier plan is not access (5B).

## 5. Definitions (what each number counts)

- **Teachers (1A).** Users with `user_type = TEACHER`. School admins, super
  admins and students are left out, and so are rows billed to them.
- **AI features (3A).** A fixed allowlist of the teacher-billed AI `feature`
  values, in billing code next to `FEATURE_TO_ANALYTICS_FIELD`:
  - Grading Assignment
  - Answer Extraction
  - Assignment Extraction
  - Assignment Generation
  - Lesson Generation
  - Formatted Grade
  - Student Summary
  - Teacher Custom AI Prompt
  - Weekly Course Summary

  Anything else (`manual_drain`, test strings, admin features) is not an
  AI action. A new AI feature must be added to the list, and a test fails if
  a `feature=` string in application code is not in the list or in a named
  "not AI" list.
- **AI action (Card 2).** One non-refunded charge of an AI feature in the
  window: usage rows grouped by (wallet, feature, task_id, created_at to the
  second). Rows with no task_id count one each. On beta, this is 1,425
  instead of 1,430 rows over 60 days.
- **Has access and plan at the end of the window (2C, 4B, 5B).** A plan of
  tier BETA is never access.
  - Window ending today: the current state, which is exact. Either an active
    school-license teacher allocation, or an active individual subscription
    that is paid or is a trial whose `trial_end` is not before today.
  - Window ending in the past: the plan is rebuilt at the end date.
    - Individual paid plans: the subscription whose `paid_since` is on or
      before the end date and whose `ended_at` is empty or after it.
    - Trials: the trial subscription whose trial ran over the end date
      (started on or before it; `trial_end` not before it).
    - School licenses have no stored end time, so they fall back to the
      current allocation (4B).

    `paid_since` / `ended_at` are exact only from
    `BillingSettings.subscription_history_from`. An end date before that is
    rebuilt anyway and labeled as such (`basis.plan`, section 6).
  - The plan filter still goes by the CURRENT plan (6A). Eligibility goes by
    the plan at the end of the window (5A).
- **Active (2C, 3B).** Has access AND, during the window, either signed in
  or used the app.
  - "Signed in": `last_login` in the window (exact when the window ends
    today), or a sign-in day in the window (section 8).
  - "Used the app": a UserActivity row in the window. The middleware writes
    at most one row per user per 5 minutes on authenticated requests, so a
    teacher who stays signed in by token refresh counts.
  - Records: UserActivity goes back to its first row (2026-02-17 on beta)
    and sign-in days start when 0044 runs. A window that starts before the
    first UserActivity row falls back to "has access" alone, as the owner
    ruled.

  The response names the basis used (`basis.active`, section 6).
- **Eligible for a feature (5A).** Active, and the feature is open to the
  teacher's plan at the end of the window.
  - Only `AI_FEATURE_GATING_MAP` features are plan-gated today: Assignment
    Generation and Weekly Course Summary. For those, the plan must include
    the gate, by `_plan_includes_gating_feature`'s rule, read in one query
    (section 7).
  - Every other AI feature is open to anyone with access.
- **Used a feature.** At least one AI action of that feature in the window.

## 6. Response shape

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
    "top_feature": {
      "feature": "Grading Assignment",
      "label": "Grading",
      "teachers": 7,
      "tied_with": []
    },
    "avg_features_per_teacher": {"average": 4.29, "teachers_using_ai": 7}
  },
  "feature_mix": {
    "grading_percent": 61.2,
    "creation_percent": 9.1,
    "feedback_percent": 6.4,
    "other_percent": 23.3,
    "avg_credits_grading": 2.5,
    "avg_credits_creation": 3.1,
    "avg_credits_feedback": 0.4,
    "avg_credits_other": 1.2,
    "primary_driver": "GRADING"
  },
  "feature_adoption": [
    {
      "feature": "Grading Assignment",
      "label": "Grading",
      "plan_gated": false,
      "teachers_used": 7,
      "eligible_teachers": 10,
      "percent": 70.0,
      "actions": 398
    }
  ]
}
```

(The numbers are made up for the example.)

- `basis.active`:
  - `sign_in_or_activity`: the window starts on or after the first
    UserActivity row (`activity_from`);
  - `access_only`: the fallback for windows that start earlier.
- `basis.plan`:
  - `current`: the window ends today;
  - `rebuilt`: a past end date. Individual plans and trials are rebuilt from
    history; school licenses use the current allocation (4B);
  - `rebuilt_before_history`: as `rebuilt`, but the end date is before
    `subscription_history_from`, so `paid_since` / `ended_at` may not be
    exact.
- `activity_from` and `sign_in_days_from` are the first recorded days of
  each record.
- `percent` is null when its denominator is 0, never 0. It is rounded to 2
  places, the same rounding as the conversion page's `conversion_numbers.percent`.
  That helper returns 0.0 for a denominator of 0, so a small wrapper returns
  null instead: "no active teachers" is not "0% adoption".
- `top_feature`: the most unique teachers, ties broken by name.
  - `tied_with` lists the other features with the same count, so the card
    never hides a tie.
  - The feature is null when nobody used any AI feature in the window.
- `feature_mix`:
  - It keeps today's four groups (grading, creation, feedback, other) so the
    donut doesn't change meaning. "Other" is every allowlisted feature in no
    group: Answer Extraction, Teacher Custom AI Prompt and Weekly Course
    Summary.
  - The shares are of credits (the `amount` sum) in the window, not of
    lifetime counters. The averages are in AI credits (`display_credits`,
    as today), per AI action.
  - Field names: `avg_credits_*`, not `avg_tokens_*` (Q8, SM decided A).
  - The analytics-view fields are not here: they are lifetime BetaProfile
    counters that can't follow a window. They stay on feature-usage-mix.
- `feature_adoption`:
  - It has one entry per allowlisted feature, every time, even at 0, so the
    chart always shows the same bars.
  - Order: highest percent first, then name.
  - `label` is the owner-approved display name (1A, verbatim):
    - Grading Assignment = "Grading"
    - Answer Extraction = "Reading student answers"
    - Assignment Extraction = "Assignment upload"
    - Assignment Generation = "AI assignment creation"
    - Lesson Generation = "AI lesson creation"
    - Formatted Grade = "Student feedback"
    - Student Summary = "Student summaries"
    - Teacher Custom AI Prompt = "Ask AI"
    - Weekly Course Summary = "Weekly course summary"

    `feature` stays the stable key. The labels are one constant next to the
    allowlist, and Card 3 uses the same labels.
- Which teachers each number counts (2B):
  - Card 1 is `teachers_using_ai / active_teachers`: of the active teachers,
    those who used at least one AI feature.
  - Card 3 is over active teachers only.
  - Card 4 is the average of distinct AI features per teacher, over the
    ACTIVE teachers who used at least one (4B).
  - The adoption bars are over active, eligible teachers.
  - Card 2 and the donut count every teacher's AI actions, automatic charges
    (weekly course summaries, summary refreshes) included.
- The plan filter narrows every number, Card 2 included, to teachers whose
  current plan matches.

## 7. Query approach and cost

There is no per-teacher Python loop and no N+1. Seven queries a
request (eight for a past end date), each one aggregate or one id list:

1. Teachers and their current plan id: `users.user_list.ensure(...,
   "current_plan_id", "plan_tier", "plan_category")` on the teachers. Then
   the plan filter. One query. These ids are the teacher set.
2. Access and plan at the end of the window, for the teacher set:
   - window ending today: the current plan from query 1, with the trial-end
     rule and BETA left out;
   - past end date: one more query over UserSubscription spans
     (`paid_since` / `ended_at`, trial dates), with licenses from query 1.
3. Active: the teacher set with access, narrowed by
   `last_login` in the window OR `EXISTS` a sign-in day in the window OR
   `EXISTS` a UserActivity row in the window. One query.
   - UserActivity has an index on `timestamp`; the `EXISTS` is per user and
     time range. There is no (`user`, `timestamp`) index: 177k rows on beta
     is fine, and the trigger below covers it.
   - The first UserActivity day comes from one indexed `Min` (one query).
4. Usage in the window, grouped by feature:
   - Filters: `CreditUsageLog` with `is_refunded=False`, `created_at` in the
     window, `feature` in the allowlist, and the billed user (`Coalesce(user_id,
     wallet__user_id)`; 65 old rows have no user_id) in the teacher set.
   - Per feature: charges (`Count` distinct over the charge key), unique
     teachers (`Count(user, distinct=True)`) and credits (`Sum(amount)`).
   - One query. It feeds Card 2, Card 3, the donut and each bar's `actions`.
5. Per-feature numerators for the bars: the same filter, restricted to the
   active set. Per feature: `Count(user, distinct=True)`, split by eligible
   (plan-gated features need the plan to include the gate). One query.
6. Card 4: per teacher, `Count(feature, distinct=True)`, then `Avg` over a
   subquery, over active teachers. One query.
7. Plans that include each gated feature: `PlanFeatureInclusion` with
   `included=True`, on a feature with `is_gating_feature=True`, for the two
   gated features. One query. It is the same rule as
   `_plan_includes_gating_feature`, read once for all teachers rather than
   once per teacher.

Cost on beta-size data:
- 1,520 usage rows in 60 days and 150 teachers, so each query reads a few
  thousand rows. That is milliseconds.
- The existing indexes are `feature` and (`user_id`, `-created_at`). There
  is no index on `created_at` alone. So a platform-wide window is a scan of
  the table's 7,765 rows today, which is fine.
- There is no cap on the window (6B). The longest possible window today is
  the whole table, 7,765 usage rows and 177k activity rows, which is still
  well under a second.
- I'm not adding an index now. Trigger to add (`created_at`, `feature`) on
  usage logs and (`user`, `timestamp`) on UserActivity: usage rows past
  about 1 million, activity rows past about 5 million, or this endpoint's
  p95 over 300 ms. This is the same pattern as the estimate query note.

Caching: none to start, since each request is fresh and cheap.

## 8. Sign-in days (2C): new table

- **Model.** `users.SignInDay`:
  - `user` (FK to the user, CASCADE), `day` (DateField, UTC);
  - `unique(user, day)`, and an index on `day`.
  - Teachers only, per 1A and data minimisation (requirements §5.1).
    Students and admins are not recorded.
- **Migration.** `users/0044_signinday`.
  - Next free number: origin/beta and origin/staging are at users 0043,
    origin/main at users 0040. No branch on origin or local has a users
    0044 or later.
  - Billing is untouched (beta 0096, main 0073).
- **Written by** one helper, `users.services.record_sign_in_day(user)`:
  - `get_or_create`-style insert, `ON CONFLICT DO NOTHING`
    (`bulk_create(ignore_conflicts=True)`), so two sign-ins on one day are
    one row and a race can't fail the sign-in.
  - Inside a try. A failure is logged, never blocks the sign-in (the
    `track_activity` rule).
- **Called from** both sign-in roads, next to the existing
  `stamp_last_login` calls:
  - password: users/serializers.py ~L600;
  - Google: users/views.py ~L1756.

  Simplest: call it from inside `stamp_last_login`, so a future sign-in road
  that stamps `last_login` records the day too. `stamp_last_login` already
  runs on exactly these two roads. Token refresh is not a sign-in and is not
  recorded here; UserActivity covers a teacher who stays signed in (3B).
- **Recording start.** No backfill: we only have the last sign-in.
  `sign_in_days_from` is the day the migration runs. It is stored as a
  `BillingSettings` field set by the data step of the migration, like
  `subscription_history_from`, so it survives a deploy without depending on
  the first row.
- **Student data map.** `users.SignInDay.user` must get a role in
  `students/student_data_map.py`, or `students.tests_student_data_map`
  fails. It is sign-in data, so: deleted and not exported (owner 2026-11-06).
- **Retention (7A).** 13 months.
  - A monthly Celery beat job, `users.tasks.delete_old_sign_in_days`,
    deletes rows whose `day` is more than 13 months before today, in one
    queryset delete.
  - It is added to `CELERY_BEAT_SCHEDULE` and to the beat-health list if
    that list names each job.

## 9. Swagger

- `extend_schema` on the new action:
  - tag "Beta Analytics Charts";
  - the three query parameters with their defaults and limits;
  - a response serializer for the whole shape (`FeatureAdoptionResponseSerializer`
    and nested ones), so the schema is exact;
  - one full example;
  - the 400 with an example field error.
- The description states:
  - the definitions in section 5 in plain words;
  - that `basis` says how "active" was measured;
  - that `feature-usage-mix` is unchanged and lifetime.
- `feature-usage-mix` gets one line pointing at the new endpoint for
  windowed numbers. Its shape is unchanged.

## 10. Tests first (one red commit, then the build)

At most 3 plants, on the risky logic: the charge count, the eligibility
gate and the active basis.

1. Validation:
   - the defaults (60 days ending today, frozen clock);
   - only one date given;
   - each refusal (bad date, start after end, end in the future, unknown
     plan, `beta`) is a 400 with its field error;
   - a window of several years is accepted (no cap, 6B).
2. The teacher set:
   - school admins', students' and super admins' charges are left out;
   - refunded rows are left out;
   - `manual_drain` and test features are left out;
   - a row with no user_id is counted through its wallet.
3. Card 2: a charge split over two buckets is one action; two charges are
   two.
4. Card 1:
   - an active teacher with no AI use is in the denominator only;
   - a teacher with no access, or neither signed in nor active, is in
     neither;
   - an expired trial is not access;
   - a BETA-tier plan is not access (5B).
5. Active basis (3B):
   - a teacher with only a UserActivity row in the window is active (stays
     signed in by refresh);
   - a teacher with only `last_login` in the window, and one with only a
     sign-in day, are each active;
   - a window starting before the first UserActivity row uses
     `access_only`;
   - `basis.active` says which, every time.
5b. Plan at the end of the window (4B):
   - a teacher who was paid Standard at the end date and is Pro now is
     eligible by Standard;
   - a teacher whose paid plan ended before the end date has no access then;
   - a trial running over the end date is access;
   - a license teacher uses the current allocation;
   - `basis.plan` is `current`, `rebuilt` or `rebuilt_before_history`.
6. Card 3: the top feature is by unique ACTIVE teachers, not by actions; a
   tie is listed in `tied_with`; nothing used gives null; the label is the
   approved one.
7. Card 4: the average of distinct features over active teachers who used
   at least one; null with none. A teacher charged only automatically (not
   active) is in Card 2 and the donut but not in Cards 3 and 4 (2B).
8. Adoption:
   - a gated feature counts only teachers whose plan includes it;
   - an open feature counts every active teacher;
   - every allowlisted feature appears at 0;
   - percent is null with no eligible teachers.
9. The plan filter narrows every number. `license` beats an individual plan
   (same precedence as the user list).
10. The donut:
    - credits shares in the window match hand sums;
    - groups match today's;
    - a charge outside the window is not counted.
11. Sign-in days:
    - a password sign-in and a Google sign-in each write today's row once;
    - a second sign-in the same day writes nothing new;
    - a student's or admin's sign-in writes none;
    - a write failure doesn't fail the sign-in;
    - migration 0044 sets `sign_in_days_from`;
    - the monthly job deletes rows older than 13 months and keeps the rest.
12. Guards and other checks:
    - the allowlist covers every `feature=` string in application code;
    - the student data map lists `SignInDay.user`;
    - the route is super admin only (403 for a teacher and a school admin);
    - `feature-usage-mix`'s existing tests stay green untouched;
    - a query-count test proves a fixed number of queries whatever the
      number of teachers.

## 11. Runs

Run through `gap-test-slot`, `--parallel 3`, with a timeout cap and a stall
watch, the feature flags blank, and one after another:
- `billing`, `users`, `dashboard`;
- `audit.tests_route_coverage`;
- `departments.tests_differential` (a new route name; add
  `beta-chart-feature-adoption` to its list);
- `students.tests_student_data_map`;
- the rest of the standing 66 guard labels.

Plus `pre-commit run mypy --all-files` and `makemigrations --check`. No real
AI or Stripe calls. Under 10 commits: tests, build, docs, plus fixes.

## 12. Requirements cited

The Phase 2 Part 1 backend requirements have no BE-* line for super admin
product analytics. The spec is silent on this feature; these apply:

- §4 roles: "Super Admin: Internal. System analytics". The endpoint is
  super admin only.
- §5.1 data minimisation: the endpoint returns counts only, no teacher or
  student identifiers. The new table records teachers only.
- BE-A-06: no new reason code. Validation errors are a super admin's filter
  errors, in the house 400 shape (section 4).
- BE-A-07 / assumption A6 (retention): sign-in days are kept 13 months
  (owner 7A).
- BE-H-03 (deterministic aggregation): every number is SQL. If the super
  admin AI prompt later reads this endpoint, it narrates these numbers, never
  computes them.
- docs/phase2/architecture: nothing covers super admin analytics. The
  service boundary stays as today: billing owns credit analytics, users
  owns sign-in records.

## 13. Owner rulings on the plan's questions (2026-12-16)

The owner has answered the eight questions; these are folded into the
sections above. The plan itself is not yet signed off: no build.

1. Bar labels: A, the proposed labels approved verbatim (section 6).
2. Automatic charges: B. Card 2 and the donut count every AI charge,
   automatic ones included. Cards 1, 3 and 4 and the bars count only active
   teachers.
3. "Active": B. A sign-in OR any use of the app (UserActivity) in the
   window. The SignInDay table is kept.
4. Plan at a past end date: B. Rebuilt from `paid_since` / `ended_at` and
   trial dates; school licenses fall back to the current allocation; the
   response says which (`basis.plan`).
5. BETA tier: B. Not access, and no `beta` plan filter value.
6. Window length: B. No cap. Bad dates, start after end and a future end
   are still 400.
7. Sign-in day retention: A. 13 months, deleted by a monthly job.
8. Donut field names: A (decided by the SM). `avg_credits_*` in the new
   endpoint; `feature-usage-mix` is untouched.
