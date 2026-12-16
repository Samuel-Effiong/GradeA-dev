# Feature adoption analytics: plan

Super admin analytics: four new summary cards, the feature donut over a
date window, and a Feature Adoption chart. Plan only; nothing is built until
the owner signs off.

- Base: origin/beta 37f22eda2. Branch: task/feature-adoption.
- Owner rulings used here (2026-12-16): 1A, 2C, 3A, 4B, 5A and 6A, plus
  "Card 2 is simply the total number of AI actions in the window".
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
  See question 2.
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
    - `end_date` after today;
    - a window longer than 366 days (question 6).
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
  and its filters. Any other value is refused (400). A BETA-tier plan isn't
  in this list (question 5).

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
- **Has access (2C).** At the end of the window, either:
  - an active school-license teacher allocation; or
  - an active individual subscription that is paid, or is a trial whose
    `trial_end` is not before the end of the window.

  See question 4 for windows that end in the past.
- **Active (2C).** Has access AND signed in during the window. How "signed
  in" is known depends on the window:
  1. Window ends today: `last_login >= start` is exact, because the last
     sign-in is the latest one. The new sign-in days (section 8) also count.
  2. The whole window is on or after the day sign-in days began: exact from
     the sign-in-day table.
  3. Otherwise (a past window from before records exist): "has access"
     alone, as the owner ruled.

  The response names the basis used (`basis.active`, section 6).
- **Eligible for a feature (5A).** Active, and the feature is open to the
  teacher's plan.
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
    "active": "last_login",
    "plan": "current",
    "sign_in_days_from": "2026-12-17"
  },
  "active_teachers": 10,
  "cards": {
    "ai_usage_rate": {"percent": 70.0, "teachers_using_ai": 7, "active_teachers": 10},
    "ai_actions": {"total": 1425},
    "top_feature": {
      "feature": "Grading Assignment",
      "label": "Grading Assignment",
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
      "label": "Grading Assignment",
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
  - `last_login`: the window ends today;
  - `sign_in_days`: the window is after recording began;
  - `access_only`: the fallback.
- `basis.plan`: `current` (question 4). `sign_in_days_from` is the first
  recorded day.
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
  - Field names: `avg_credits_*`, not `avg_tokens_*` (question 8).
  - The analytics-view fields are not here: they are lifetime BetaProfile
    counters that can't follow a window. They stay on feature-usage-mix.
- `feature_adoption`:
  - It has one entry per allowlisted feature, every time, even at 0, so the
    chart always shows the same bars.
  - Order: highest percent first, then name.
  - `label` is the raw `feature` value until the owner approves display
    names (question 1).
- Card 1 is `teachers_using_ai / active_teachers`: of the active teachers,
  those who used at least one AI feature. Card 4 is the average of distinct
  AI features per teacher, over the teachers who used at least one (4B).
  Which teachers Cards 3 and 4 count is question 2.
- The plan filter narrows every number, Card 2 included, to teachers whose
  current plan matches.

## 7. Query approach and cost

There is no per-teacher Python loop and no N+1. Six queries a request, each
one aggregate or one id list:

1. Teachers with access and their current plan id: `users.user_list.ensure(...,
   "current_plan_id", "plan_tier", "plan_category")` on the teachers, with the
   trial-end rule. Then the plan filter. One query. These ids are the teacher
   set.
2. Active: the teacher set narrowed by the basis in section 5. Either
   `last_login >= start`, or `EXISTS` a sign-in day in the window, OR'd with
   the sign-in day for the window ending today. One query.
3. Usage in the window, grouped by feature:
   - Filters: `CreditUsageLog` with `is_refunded=False`, `created_at` in the
     window, `feature` in the allowlist, and the billed user (`Coalesce(user_id,
     wallet__user_id)`; 65 old rows have no user_id) in the teacher set.
   - Per feature: charges (`Count` distinct over the charge key), unique
     teachers (`Count(user, distinct=True)`) and credits (`Sum(amount)`).
   - One query. It feeds Card 2, Card 3, the donut and each bar's `actions`.
4. Per-feature numerators for the bars: the same filter, restricted to the
   active set. Per feature: `Count(user, distinct=True)`, split by eligible
   (plan-gated features need the plan to include the gate). One query.
5. Card 4: per teacher, `Count(feature, distinct=True)`, then `Avg` over a
   subquery. One query.
6. Plans that include each gated feature: `PlanFeatureInclusion` with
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
- I'm not adding an index now. Trigger to add (`created_at`, `feature`):
  usage rows past about 1 million, or this endpoint's p95 over 300 ms. This
  is the same pattern as the estimate query note.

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
  recorded (question 3).
- **Recording start.** No backfill: we only have the last sign-in.
  `sign_in_days_from` is the day the migration runs. It is stored as a
  `BillingSettings` field set by the data step of the migration, like
  `subscription_history_from`, so it survives a deploy without depending on
  the first row.
- **Student data map.** `users.SignInDay.user` must get a role in
  `students/student_data_map.py`, or `students.tests_student_data_map`
  fails. It is sign-in data, so: deleted and not exported (owner 2026-11-06).
- **Retention.** The spec is silent for sign-in data (A6 covers the audit
  log). See question 7.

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
   - each refusal (bad date, start after end, end in the future, too long,
     unknown plan) is a 400 with its field error.
2. The teacher set:
   - school admins', students' and super admins' charges are left out;
   - refunded rows are left out;
   - `manual_drain` and test features are left out;
   - a row with no user_id is counted through its wallet.
3. Card 2: a charge split over two buckets is one action; two charges are
   two.
4. Card 1:
   - an active teacher with no AI use is in the denominator only;
   - a teacher with no access, or not signed in, is in neither;
   - an expired trial is not access.
5. Active basis:
   - window ending today uses `last_login`;
   - a past window after recording uses sign-in days;
   - a past window before recording uses `access_only`;
   - `basis.active` says which, every time.
6. Card 3: the top feature is by unique teachers, not by actions; a tie is
   listed in `tied_with`; nothing used gives null.
7. Card 4: the average of distinct features over teachers who used at
   least one; null with none.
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
    - migration 0044 sets `sign_in_days_from`.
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
- BE-A-07 / assumption A6 (retention): sign-in days need a retention rule
  (question 7).
- BE-H-03 (deterministic aggregation): every number is SQL. If the super
  admin AI prompt later reads this endpoint, it narrates these numbers, never
  computes them.
- docs/phase2/architecture: nothing covers super admin analytics. The
  service boundary stays as today: billing owns credit analytics, users
  owns sign-in records.

## 13. Questions for the owner

1. **Display names for the Feature Adoption bars.**
   - Meaning: each bar is one AI feature. The stored names are internal
     ("Grading Assignment", "Formatted Grade"), and new user-facing words
     need your approval. The spec is silent.
   - Options:
     - A: approve these labels. Grading Assignment = "Grading"; Answer
       Extraction = "Reading student answers"; Assignment Extraction =
       "Assignment upload"; Assignment Generation = "AI assignment
       creation"; Lesson Generation = "AI lesson creation"; Formatted Grade
       = "Student feedback"; Student Summary = "Student summaries"; Teacher
       Custom AI Prompt = "Ask AI"; Weekly Course Summary = "Weekly course
       summary".
     - B: change any of them.
     - C: the backend sends the internal names only and the frontend
       labels them.
   - Recommendation: A, or your edits. The backend sends both `feature` (a
     stable key) and `label`.
2. **Charges with no teacher action.**
   - Meaning: weekly course summaries and the daily student-summary refresh
     are charged to a teacher automatically. On beta, 2 teachers were
     charged in the last 60 days without signing in. The spec is silent.
   - Options:
     - A: count every AI charge billed to the teacher everywhere. Card 1 and
       the bars still count only active teachers, so they stay at most
       100%. Cards 2, 3 and 4 and the donut include the automatic charges.
     - B: as A, but Cards 3 and 4 also count only active teachers.
     - C: leave automatic charges out everywhere. This needs a new marker
       on the charge, since today's rows can't tell a scheduled weekly
       summary from one a teacher asked for.
   - Recommendation: B. Every teacher-based number is then over the same
     active teachers, and Card 2 stays "all AI actions" as you confirmed.
3. **What "signed in" means for a teacher who stays signed in.**
   - Meaning: the app keeps a teacher signed in by refreshing the token, so
     a teacher can use it for weeks without signing in again. UserActivity
     already records each teacher's use (at most a row per 5 minutes) back
     to 2026-02-17. On beta, 9 teachers were active by UserActivity and 10
     by `last_login` in the last 60 days. Your ruling 2C says "signed in";
     the spec is silent.
   - Options:
     - A: as ruled, sign-ins only (`last_login` plus the new sign-in days).
     - B: a sign-in OR any use of the app (UserActivity) in the window.
       This is exact for past windows back to February, so the
       "has access only" fallback is almost never needed.
     - C: as B, and drop the new sign-in-day table: UserActivity already
       holds the days.
   - Recommendation: B. Keep the small table as well, since it records
     sign-ins and UserActivity has no retention promise. Choose C if you
     want no new table.
4. **Plan and access for a window that ended in the past.**
   - Meaning: 5A says eligibility goes by the plan at the end of the
     window. For a window ending today, that is the current plan, which is
     exact. For a past end date, only part of the history is stored:
     - individual paid plans: `paid_since` / `ended_at`;
     - trials: their dates;
     - school license allocations: a start time but no end time.

     The spec is silent.
   - Options:
     - A: use the current plan and access for every window, and say
       `basis.plan = "current"`.
     - B: rebuild the plan at the end date from the stored history where it
       exists (individual plans and trials), fall back to the current plan
       for licenses, and say which.
   - Recommendation: A. The default window ends today, 6A already filters
     by the current plan, and B adds a second code path for a case that is
     rarely used. B can be added later without changing the response shape.
5. **The BETA plan tier.**
   - Meaning: the plan model has a BETA tier, and no beta teacher is on it
     today. Your list (paid plan, trial or school license) doesn't name it.
   - Options:
     - A: BETA counts as access, and a `beta` plan filter value is added.
     - B: BETA is not access.
   - Recommendation: A, so a teacher with a beta plan isn't silently left
     out.
6. **The longest window.**
   - Meaning: a cap keeps the query bounded. Usage logs start 2026-03-26.
     The spec is silent.
   - Options:
     - A: 366 days.
     - B: no cap.
     - C: 90 days.
   - Recommendation: A. A year covers any yearly view and is cheap at this
     size.
7. **How long sign-in days are kept.**
   - Meaning: the new table grows by one row per teacher per sign-in day.
     A6 sets retention for the audit log only.
   - Options:
     - A: keep 13 months, then delete via a monthly job, so a yearly window
       always has data.
     - B: keep with no limit.
     - C: 12 months, like the audit log's general events.
   - Recommendation: A.
8. **Donut average field names.**
   - Meaning: feature-usage-mix calls its averages `avg_tokens_*`, but they
     are AI credits. The new endpoint is new, so it can use the right word.
   - Options:
     - A: `avg_credits_*` in the new endpoint, with the old endpoint
       unchanged.
     - B: keep `avg_tokens_*` so the frontend can reuse its donut code
       unchanged.
   - Recommendation: A. It's one rename in the frontend's mapping.
