# Epic I-2 plan: grade history, then strictness

**Status:** revision 2, approved by the owner on 2026-12-23 (answers in
§9); push 1 built on `task/i2-history`.
- The owner gave the go to PLAN on 2026-12-23. Nothing is built until the
  owner gives a separate go.
- Revision 2 folds in the Fixer's challenge of revision 1 (`42c70f6a2`).
  - The SM accepted the core design.
  - I checked every finding against the code; all 11 stand. §8 lists what
    changed and the one naming correction.

**Branch:** `plan/i2`, from beta `4461f313e`. Code facts are from that
commit.

**Scope (tracker card I-2):** BE-I-01, BE-I-02, BE-I-03, BE-I-05,
BE-I-06, BE-I-08, FR-I-09. BE-I-04 and BE-I-07 are already built (§1).

**Sources read:**
- the Phase 2 Part 1 Backend Requirements PDF, in full;
- 01a (FR-I-01…09, NFR-REL-06, NFR-MNT-06, NFR-TST-01);
- 03a §2.12 and §4.4;
- roadmap 05 §2.1, §2.2 and §3.8;
- 07, the I-1 plan (superseded 2026-10-06);
- the grade write paths in `students/`, `assignments/` and `ai_processor/`.

---

## 0. Summary

Two pushes.

- **Push 1: grade history.**
  - Before a result is replaced, a full copy of it goes into a new table.
    This covers both flows, AI grading and the teacher's update-grade, plus
    the admin screen.
  - A clear change-source field is added to the paper.
  - A held re-grade can now be **discarded**: the teacher keeps the current
    result.
  - Today's flows otherwise stay as they are:
    - an AI re-grade of a released paper is held until approval (H-279);
    - update-grade applies at once.
- **Push 2: strictness.**
  - Three levels, each kept as a versioned text in code.
  - Levels can be set for one request, an assignment, a course, or as the
    teacher's default.
  - The level becomes its own part of the saved-answer key.
  - A teacher can re-grade at another level.
  - A low-confidence review reason is added.
  - Every history entry records the level used.

**Design, accepted by the SM after the challenge:**
- The current result stays on `StudentSubmission`, which every reader
  already reads.
- `GradeHistoryEntry` holds the results that were replaced. It is not one
  row per grading run.
- What is authoritative:
  - the current row is the authoritative result;
  - a held re-grade is pending, and the teacher approves it or discards it;
  - history entries are never authoritative unless the teacher restores one
    (Q2).
- This departs from two earlier designs, and owner question Q1 asks about
  both:
  - 03a §2.12's `SubmissionGrading` table of runs;
  - the founder's 2026-10-06 condition written into
    `students/grading_label.py` `FIRST_FORM_NOTE`: "a table of grading
    runs … filled from these fields".

---

## 1. Requirement map

- **BE-I-01**, a bounded, discrete scale with no free text: push 2, §4.1.
  - `Assignment.custom_ai_prompt`, the teacher's extra guidance, stays.
  - It is not strictness, and the prompt frames it as never overriding the
    rules (`ai_processor/services.py` `_custom_instructions_block`).
- **BE-I-02**, a versioned, stored configuration per level: push 2, §4.2.
  - Each level's text lives in code, and its version is a hash of that
    text. This is the X-1 reading (01a; roadmap 05 §3.8).
- **BE-I-03**, scopes with a documented order of precedence: push 2, §4.3.
- **BE-I-04**: **already built.**
  - The six label columns are written by the grading UPDATE
    (`students/services.py` `_populate_and_save_grade`).
  - `grading_strictness` reads `not_yet_set` until push 2.
  - Push 1 copies the labels into every entry. Today a re-grade overwrites
    them.
- **BE-I-05**, re-grade without destroying the prior result, retain both,
  mark which is authoritative.
  - Push 1 provides retention, plus "discard the held re-grade" (§2.4).
  - Push 2 adds re-grading at another level.
  - Q2 settles the unreleased case.
- **BE-I-06**, configuration changes go through the code gate: push 2, §4.2.
  There is no database or admin write path (NFR-MNT-06).
- **BE-I-07**: **already built** (`_wrap_student_answers_as_untrusted`).
  The strictness text goes into the system prompt, never next to the
  answers.
- **BE-I-08**, confidence routed to review: push 2, §4.5.
  - Today `grading_confidence` is stored and shown, and the dashboard
    counts it against `AI_CONFIDENCE_THRESHOLD = 80`.
  - It is not a review reason.
- **FR-I-09**, no AI grade is final without a teacher action: **already
  true.**
  - Only the publish routes set `is_published`.
  - H-279 holds released re-grades.
  - Push 1 adds a test that no recorder path publishes.
- **NFR-REL-06**: each entry is a copy of one consistent row. Push 1 does
  not change how totals are computed.
- **NFR-CMP-04**: §2.8.

---

## 2. Push 1: one grade history per submission

### 2.1 Where a result is replaced today

Each site below says whether it runs under the row lock.

1. **AI grading of an already graded paper, not held.**
   - Where: `_populate_and_save_grade`, the non-held branch. Under the lock
     (`_hold_if_released` takes `select_for_update`).
   - It is reached from all three routes:
     - `grade` (`students/views.py`);
     - `grade-async` and `schedule-grade-async` (`assignments/tasks.py`
       `grade_engine_async`);
     - grade-all (`grade_all_submissions`).
   - Released E3 edits are dropped in the same transaction.
2. **Held save over an earlier held result.**
   - Where: `_hold_if_released` overwrites `pending_result`. Under the lock.
   - Today the earlier held result and its held edits are lost.
3. **Promotion.**
   - Where: `promote_pending`, from publish and publish-all. Under the lock.
4. **Teacher update-grade.**
   - Where: `students/views.py` `update_grade`. Under the lock.
5. **Update-grade on a row holding a re-grade.**
   - The held result is approved and edited in one save. Under the lock.
   - Today the unedited held AI result is lost, except `ai_score`.
6. **Words rewritten, released result.**
   - Where: `formatted_grade_async`'s non-superseded branch
     (`assignments/tasks.py`, around line 1575). Under the lock.
7. **Words rewritten, held result.**
   - Where: `formatted_grade_async`'s `for_held` branch, which rewrites
     `pending_result["formatted_grade"]` (around lines 1556-1567). Under the
     lock.
8. **Words written by `format_grade`.**
   - Where: `assignments/tasks.py` around lines 1157-1165.
   - **No row lock.** It saves `update_fields=["formatted_grade"]` on a row
     it read before a slow AI call.
   - It normally writes over the empty words a grading leaves, so it
     usually replaces nothing. A race can still replace words.
   - The build adds a `select_for_update` re-read before this save. That
     makes the recorder's copy consistent and does not change what it
     writes.
9. **Django admin.**
   - Where: `StudentSubmissionAdmin` (`students/admin.py`). A full-row save
     with no lock.
   - Only the label and reading columns are read-only today. Score,
     feedback and the rest can be edited.

Sites 6-8 record only if the owner says yes to Q4. Sites 1-5 and 9 always
record.

**Deliberately no entry:**
- `apply_extraction_flags`: it writes the reading's flags, not a result.
- `_refuse_unreadable_answers`: it writes review fields only and refuses
  before grading.
- mark-reviewed: it changes review state only; the audit log already has
  it.
- Data migrations, such as `0053_per_question_feedback`: they are frozen
  code that runs once, and they record nothing. Any future data migration
  that rewrites results must say so in its plan.

**Pre-existing finding, not fixed in I-2:** `_refuse_unreadable_answers`
reads and saves a row without a lock. On a **released** paper it replaces
the review fields, `needs_review` and `review_reasons`, under a grade a
student can read. A grading that saves at the same moment can lose that
write, or have its own write lost. This is reported for the SM to route.

**What the audit log keeps today:** numbers only. The `GRADE_CHANGE`
registry (`audit/history.py`) covers `score`, `score_percentage`,
`max_points`, `graded_at`, `is_published` and `needs_review`. AI grading
puts its before/after on `GRADING_COMPLETED`. No text, by design (FR-A-04).

### 2.2 The model: `students.GradeHistoryEntry`

A new table, created by an additive migration. Each row is a **full copy of
one replaced result**. Its columns:

- `id`: a UUID.
- `submission`: FK, `on_delete=CASCADE`, `related_name="grade_history"`.
- `source`: what produced the replaced result. One of:
  - `ai_grading`, `ai_regrade_approved`, `teacher_edit`, `admin_edit`;
  - `restored` (only if Q2 is B);
  - `unrecorded` (made before go-live).
- `held_outcome`:
  - null: never held;
  - `approved`;
  - `replaced_while_held`;
  - `discarded`: the teacher kept the current result (§2.4);
  - `words_rewritten_while_held`: site 7.
- `replaced_by`: what replaced it. One of:
  - `ai_grading`, `ai_regrade_held`, `ai_regrade_approved`;
  - `teacher_edit`, `admin_edit`, `feedback_rewrite`;
  - `discarded`;
  - `restored` (only if Q2 is B).
- `replaced_at`.
- `replaced_by_user`: FK, `SET_NULL`. Null for a scheduled or system run.
- The copied result:
  - `score`, `ai_score`, `score_percentage`, `max_points`;
  - `feedback`, whole: per-question scores (`individual_scores`),
    `grading_summary`, `manual_override`, and each question's text;
  - `formatted_grade`, `grading_confidence`;
  - `graded_at`, `ai_graded_at`;
  - `needs_review`, `review_reasons`, `review_severity`, `review_tier`;
  - `was_regraded`, `regraded_at`;
  - `was_released`: whether a student could read this result when it was
    replaced. Always false for a held result.
- The label, copied from the BE-I-04 columns:
  - `grading_prompt_version`, `grading_config_version`,
    `grading_strictness`, `grading_model`, `grading_fallback_used`,
    `grading_release`;
  - push 2 adds `grading_strictness_source` and
    `grading_strictness_version`.

  These are columns, so QA can query them (QA-ACC-12).
- `feedback_edits`: a JSON copy of the E3 edits on these words at the
  moment they were replaced. This depends on Q3.
  - Each item holds `wording`, `section`, `original`, `edited` and
    `edited_at`.
  - **Not `edited_by`.** The entry's `replaced_by_user` and the audit log
    already say who acted.

**Left out:**
- `raw_input`: it is rebuilt from the answers and the score, and it is
  large;
- `answers`;
- `pending_result`.

**Index:** `(submission, -replaced_at)`.

**One new column on `StudentSubmission`: `result_source`.**
- Its values are the same as `source`.
- It is NOT NULL with `db_default="unrecorded"` (rule 11, H-56).
- `was_regraded` and `regraded_at` are unchanged.
- **It is kept OUT of `GRADING_RESULT_FIELDS`**, so it is never part of a
  held payload. Each writer names it in its save list explicitly:
  - `_populate_and_save_grade`, non-held branch: `ai_grading`;
  - `promote_pending`: `ai_regrade_approved`. `PROMOTION_FIELDS` is also
    used by update-grade (`students/views.py` around line 1469), so it is
    added there explicitly;
  - `update_grade`: `teacher_edit`;
  - admin save: `admin_edit`;
  - restore (Q2 B): `restored`.

**Old held payloads (accepted finding 3).**
- `held_values` (`students/services.py` around line 491) runs
  `to_python(pending_result.get(name))`. A key that is missing becomes
  `None`.
- An explicit `NULL` defeats `db_default`, so a NOT NULL column raises
  IntegrityError.
- Example: publish-all with one held re-grade saved before the deploy
  returns a 500, and the rows after it are never promoted.
- The build changes `held_values` so that **any missing key falls back to
  the field's `db_default`**, or to its `default` when it has none. This
  covers every field, not only the new ones.
- Push 2's `grading_strictness_source` and `grading_strictness_version` are
  label columns, so they are in held payloads, and they rely on this
  fallback.
- One test per push: publish-all over an old-shape payload promotes every
  row.

### 2.3 The recorder

One module, `students/grade_history.py`, with one function:
`record_replaced(values, *, source, held_outcome, replaced_by, actor, edits)`.

Each site calls it in its own transaction, before the overwrite:
- **Sites 1-7** already hold the row lock and already have the stored row
  in memory, so the recorder adds no read.
  - Site 1: `_hold_if_released` returns the stored row it locked. If the
    row is not released but has `graded_at`, the row is copied. A first
    grading records nothing.
  - Site 5: makes two entries.
    - The released result, with `replaced_by=teacher_edit`.
    - The held result, taken right after `take_held_result`, with
      `held_outcome=approved` and `replaced_by=teacher_edit`.
    - Both are written after every refusal check, so a refused edit
      records nothing.
- **Site 8**: the build adds the lock (§2.1).
- **Site 9, admin**: `StudentSubmissionAdmin.save_model` is overridden.
  - It locks the row, records it if a copied field changed, then saves.
  - `source` comes from the row; `replaced_by` is `admin_edit`.
  - The other option, making the result fields read-only in the admin
    screen, removes an ability and needs the owner. It is not chosen here.

**Feedback edits** are read before `drop_feedback_edits` or
`hand_over_held_edits` runs.

**Guard (accepted finding 5).** A static scan, in the style of
`audit/tests_history_guard.py`. It fails on any production write that names
a field from `HELD_RESULT_FIELDS`, `result_source` or `pending_result`,
through any of these, unless the call site is on a reviewed allowlist of
recorder sites:
- `save(update_fields=...)`;
- a full-row `save()` on a `StudentSubmission` instance (any `.save()`
  without `update_fields` in a module that imports `StudentSubmission`);
- a queryset `.update(...)`;
- `bulk_update(...)`.

Migrations are excluded by path (§2.1). One planted writer proves that the
guard fails.

**Audit:** no new action. An entry is in the writing transaction, so a
rollback removes it.

### 2.4 Keeping the current result: discard a held re-grade (accepted finding 1)

**Today the teacher cannot keep the earlier result.**
- The only code that empties `pending_result` is `take_held_result`
  (`students/services.py` around line 560), and it promotes.
- So a held re-grade can only be approved, or replaced by another one.

**New route:** `POST submissions/{id}/discard-held-result/`.
- Course teacher only, with the same permission and scope as update-grade.
- No AI call and no credits.
- Under the row lock:
  - the held result is copied to history with `held_outcome=discarded`;
  - the held E3 edits are copied with it, then dropped;
  - `pending_result` and `pending_graded_at` are emptied.
- The released result, its edits and the student's view do not change.
- If nothing is held, a coded 409 is returned (reason code wording to the
  owner, per house rule).
- One audit event, `GRADE_CHANGE`, with `metadata.held_discarded=true`.
  Numbers only.

**What this does not cover:** a paper that was **not released**. Today an
AI re-grade of it overwrites at once (site 1), so the teacher cannot choose
between the two results. Q2 offers the two fixes.

**Owner answer Q2 B (2026-12-23):** a "restore this earlier grade" route,
`POST submissions/{id}/grade-history/{entry_id}/restore`. It applies at once
like update-grade, under the same refusals; the current result and its edits
go to the history first (Fixer LOW note B).

### 2.5 Read route

`GET submissions/{id}/grade-history/`:
- Paginated with the house paginator, newest first.
- **Course teacher and super admin only.** Students and school admins get
  404. This aligns with E3's owner ruling Q10 (course teacher only; school
  admins see neither) and is Q6.
- The labels are not returned. `tests_grading_label_not_exposed.py` is
  extended to cover this route.
- Swagger and a frontend note go in the same commit. Values are codes, and
  the frontend words them.

### 2.6 Older papers

History starts at go-live.
- The first time an old result is replaced, it is copied in with
  `source=unrecorded`.
- No backfill. The audit log has no text to backfill from.

### 2.7 Size and write cost (measured 2026-12-23)

**Entry size.** Measured over 288 recorded AI grading replies:
- median 8.8 KB, p90 14.7 KB, largest 27 KB;
- about 2.4 KB per question.

On a local scratch Postgres with real reply text, `feedback` was stored
about 2.4 times smaller than its raw text. Per entry, about:
- 9-10 KB for a 10-question paper;
- 28 KB for a 30-question paper.

**Write cost.** The update, with and without one extra INSERT, committed
each time; 2,000 rows a run, two runs each:
- 10 questions: median 2.5 → 2.4-3.1 ms; p95 3.3 → 3.8-4.0 ms;
- 30 questions: median 3.6-3.7 → 4.6-6.1 ms; p95 6.0-6.6 → 7.3-8.5 ms.

So the worst extra cost is about 2.5 ms per replacing save. That is under
1% of an AI grading, and a few milliseconds on update-grade.

**Not measured:** real volume and re-grade rate. I did not touch the beta
or QA databases. These read-only queries measure them (run with
`PGOPTIONS='-c default_transaction_read_only=on'`; names checked against
`audit/models.py` and `students/models.py`):

```sql
SELECT count(*) FILTER (WHERE graded_at IS NOT NULL) AS graded,
       count(*) FILTER (WHERE was_regraded) AS hand_edited,
       count(*) FILTER (WHERE pending_graded_at IS NOT NULL) AS held_now
FROM students_studentsubmission;
SELECT avg(pg_column_size(feedback)) AS feedback_bytes,
       avg(pg_column_size(formatted_grade)) AS words_bytes
FROM students_studentsubmission WHERE graded_at IS NOT NULL;
SELECT avg(n), max(n) FROM (
  SELECT target_id, count(*) n FROM audit_auditevent
  WHERE action = 'GRADING_COMPLETED' AND occurred_at > now() - interval '90 days'
  GROUP BY target_id) t;
```

### 2.8 Student data (NFR-CMP-04)

**Erasure.** CASCADE from the submission, so both a full erasure and a
teacher's course-scoped erasure remove entries with no new code.
`replaced_by_user` is listed as `_staff` in `students/student_data_map.py`.

**Export (accepted finding 8).**
- `student_safe_feedback(entry.feedback)` on its own would fail E3's guard
  rule 4. It would also export AI words the student never saw when edits
  were laid over them.
- The build adds entry-aware versions of `shown_feedback` and
  `shown_formatted_grade` (`students/feedback_edits.py`). They lay the
  copied `feedback_edits` over the entry's words, under the same safety
  net as the live overlay, then pass the result through
  `student_safe_feedback` and `student_safe_formatted_grade`.
- Only entries with `was_released=true` are exported (Q5).

**Retention:** Q5.

### 2.9 Migration and rollback

Two additive migrations:
- the table;
- `result_source` with `db_default`.

Each starts with `SET LOCAL lock_timeout = '5s'`.
- `ADD COLUMN` with a constant default is metadata-only.
- `CREATE TABLE` takes no lock on the submissions table.

**Rollback:** code first. Old code ignores the table and the column, and
`db_default` keeps its inserts valid. Reverse the migrations only if
needed.

Pre-deploy `migrate`, while the old release serves: safe, because the old
code never reads the new objects.

**Held payloads across a rollback:**
- Payloads written by the new code carry nothing new, because
  `result_source` is outside `GRADING_RESULT_FIELDS`.
- Push 2's new label keys would be ignored by old code's `held_values`,
  which iterates only its own `HELD_RESULT_FIELDS`.

### 2.10 Tests for push 1 (targeted)

- One test per site, 1-9 (6-8 only if Q4 says yes): the entry equals the
  replaced result, including text, per-question scores, edits and label.
- A first grading makes no entry. A refused update-grade makes no entry. A
  rolled-back save makes no entry.
- Concurrent re-grades are serialized, one entry each.
- `format_grade` now locks: a test races it with a grading.
- The admin save records, and the admin save of an unchanged row does not.
- discard-held-result:
  - entry, edits copied, hold emptied, released result untouched;
  - 409 when nothing is held;
  - scope.
- Publish-all over an old-shape held payload promotes every row
  (finding 3).
- No recorder path publishes (FR-I-09).
- Read route: teacher and super admin allowed; school admin and student get
  404; pagination; no labels.
- Guard: a planted writer through each of `update_fields`, full `save()`,
  `.update()` and `bulk_update` fails. One plant file, four cases.
- Erasure removes entries.
- Export shows released entries with their edits laid over, passes E3 rule
  4, and leaves out `edited_by`.

**Run:** labels `students`, `assignments`, `audit` and `dashboard`; the 70
guards plus `departments.tests_guards`; migration safety;
`makemigrations --check`; pre-commit; import check. `billing` only if a
permission class changes.

---

## 3. Order and sizes

1. **Push 1:** about 5-6 days, up from 4-5, for discard, admin, the guard
   breadth and export.
2. **Owner checks the history on beta.**
3. **Push 2:** about 5-6 days, plus the live benchmark run (§4.6) after the
   owner approves its cost.

Two beta pushes, each one commit when the SM ports it, on the owner's OK.

---

## 4. Push 2: strictness

### 4.1 The scale (BE-I-01)

`TextChoices` with three values: `LENIENT`, `STANDARD` and `STRICT`. The
API refuses any other value with a coded 400.

### 4.2 Configuration in code, and its own cache key part (BE-I-02, BE-I-06; accepted finding 2)

**The text.** `ai_processor/strictness.py` holds, for each level:
- an instruction block for the system prompt, placed after the rules and
  before the teacher's custom instructions;
- a version: the level, a colon and a short hash of its text. No "@".

**The cache key.**
- `GradingConfig.read()` (`ai_processor/grading_config.py` around lines
  119-127) reads global settings once per run. A per-assignment level
  cannot live there.
- The level's version becomes **its own field in the key context**:
  `MatchContext` in `ai_processor/grading_cache.py`, which
  `build_cache_key` hashes. (The challenge called it `CacheContext`; the
  class is `MatchContext`, built in `MatchContext.for_run`.)
- `CACHE_VERSION` goes from `"v2"` to `"v3"`.
- The version is recorded on the label as `grading_strictness_version`,
  next to `grading_config_version`.
- Test: the same answer, the same assignment, two levels → a cache miss,
  and two AI calls in the mocked provider.

**Standard.**
- Standard adds no text to the prompt, so the prompt is byte-identical to
  today's and the golden recordings' prompts are unchanged.
- The cache key still changes once, because of the new key field and the
  version bump.
  - Every cached answer misses once after the deploy, as at I-1's key
    change.
  - The golden tests are re-keyed, not re-recorded.
- Lenient and Strict change only how partial credit and benefit of the
  doubt are judged. They never change:
  - `GRADING_DETERMINISTIC_OBJECTIVE`;
  - `GRADING_EVIDENCE_ENFORCEMENT`;
  - the arithmetic in `_finalize_grading_result`.

### 4.3 Scopes and precedence (BE-I-03; accepted finding 9)

**Four sources, most specific first:**
1. **request**: an optional `strictness` on a grade route, for that run
   only;
2. **assignment**: `Assignment.strictness`, nullable;
3. **course**: `Course.strictness`, nullable;
4. **teacher default**: `users.Settings.default_strictness`, nullable;

and then the **system default**, `STANDARD`.

**Whose Settings:** always the teacher of the assignment's course
(`assignment.course.teacher`), whoever starts the run. That covers:
- grade-all;
- scheduled runs;
- a school admin or super admin starting a run.

The run records:
- `grading_strictness`, the level;
- `grading_strictness_source`: `request`, `assignment`, `course`,
  `teacher_default` or `system_default`;
- `grading_strictness_version`.

All three are NOT NULL with a `db_default` (`not_yet_set`, `unrecorded`,
`unrecorded`), and all three are copied into every entry.

**When the level is resolved:**
- At the start of the run, once, like `GradingRun`'s settings reading.
- **schedule-grade-async:**
  - a request level is stored with the schedule, in the queued task's
    arguments and the processing task's `meta`;
  - every other level is resolved **at run time**, so a level the teacher
    changes before the run applies.

**Copies:** an assignment copy, and a Shared Library copy in or out, carry
`strictness`.

The grade routes and the teacher detail serializer return the level and its
source (FR-I-03).

### 4.4 Re-grading at another level (BE-I-05)

- A request level on any grade route.
- On a released paper the result is held: the teacher approves or discards
  it (§2.4).
- On an unreleased paper, what happens depends on Q2.
- Changing a level never re-grades anything by itself.

### 4.5 Confidence (BE-I-08; accepted finding 4)

- `_coerce_confidence` (`students/services.py` around lines 696-703) turns
  a missing or unreadable value into `0`. Deciding on the stored number
  would therefore flag every reply that carries no confidence.
- **Measured:** 211 of the 288 recorded grading replies carry no
  `grading_confidence` at all.
- The review reason is therefore decided on the **raw value in the reply**:
  - **Missing, not a number, or out of range: unknown.** No reason is
    added.
  - **A float from 0 to 1.0 written with a decimal point**, for example
    `0.85`: read as a fraction and multiplied by 100. Integers `0` and `1`
    stay on the 0-100 scale.
  - **Below 80** (`AI_CONFIDENCE_THRESHOLD`): `low_confidence`, moderate
    tier, numbers only. It goes through `review_state` and is cleared by
    update-grade and mark-reviewed.
- The stored `grading_confidence` column is not changed.
- Before building, the build checks the deterministic path (`100`) and the
  chunk merge, to see which value reaches the saved result.

### 4.6 The strictness benchmark (accepted finding 10)

- `ai_processor/benchmark/analysis.py` says replay runs "re-read fixed
  recorded responses", so a replay cannot show a level's effect.
- The check (mean score Lenient ≥ Standard ≥ Strict, QA-ACC-07) needs a
  **live (record-mode) run** at each level.
- The last full run (2026-08-21) graded 21 papers and 168 questions. Three
  levels means about 63 paper gradings of real AI spend.
- The cost will be quoted from one live run at one level, and **the owner
  approves the run and its cost** before anything is spent.

### 4.7 Tests for push 2 (targeted)

- Precedence: every order, including request and nulls.
- Whose Settings for grade-all, scheduled and admin-started runs.
- A scheduled request level is kept; a level changed before a scheduled run
  applies.
- The label and the entry carry the level, its source and its version.
- A level change partway through a run does not change the label.
- The same answer at two levels misses the cache.
- Standard's prompt is byte-identical to today's.
- A non-level value gets a 400.
- Copies carry the level.
- Confidence: missing is unknown, `0.85` reads as 85, `79` adds the reason,
  and update-grade and mark-reviewed clear it.
- An old-shape held payload without the new label keys promotes.
- The golden tests are re-keyed.

**Run:** push 1's set plus `ai_processor`, `classrooms`, `tags` and
`users`; the 70 guards.

---

## 5. Risks

- **Write cost:** one extra INSERT per replacing save, at most about
  2.5 ms, under a lock the paths already hold.
- **`format_grade` gains a lock.** It runs after its AI call, so the lock
  is held for milliseconds. A test covers the race.
- **Old held payloads:** fixed generally in `held_values`, with a test per
  push.
- **A missed writer:** the guard covers four write forms. Migrations are
  excluded and stated as such.
- **Table growth:** depends on the re-grade rate, which is not measured
  (§2.7). About 1 GB per 100,000 replacements of 10-question papers.
- **Cache key bump:** a one-time miss on every cached answer at push 2.
  Paid calls rise briefly.
- **Students can read `grading_confidence` today**
  (`students/feedback_projection.py`). Not changed. Changing it would
  remove a feature.
- **The founder's first-form note** (`students/grading_label.py`) promised
  a table of runs. Q1 asks about it. If the owner chooses A, the build
  updates the note and `students/tests_grading_label_fields.py`.

---

## 6. Questions for the owner

Each question gives its meaning in one sentence, then the options and my
recommendation.

**Q1. Should the history keep the grades that were replaced, or every
grading run?**
- *Meaning:* in October you asked for "a table of grading runs" later on.
  This plan keeps each grade at the moment it is replaced, which also
  covers teacher edits, but it does not store a grade that was never
  replaced as a separate run.
- *Options:*
  - A. Replaced grades only: the current grade stays where it is today.
  - B. Every run, in its own table, with every screen moved to read from
    it. That is a much larger change.
- *Recommendation:* A.

**Q2. When the AI re-grades a paper the student has not seen yet, should
the teacher be able to keep the earlier grade?**
- *Meaning:* for a paper the student has already seen, a re-grade waits for
  the teacher, who will now be able to accept it or throw it away. For a
  paper the student has not seen, a re-grade replaces the grade at once.
- *Options:*
  - A. Make those re-grades wait for the teacher too, but only when they
    use a different strictness level.
  - B. Keep today's flow, and add a "restore this earlier grade" button to
    the history.
- *Recommendation:* B. It leaves today's flows alone and works for any
  earlier grade, including teacher edits.

**Q3. Should a replaced grade keep the teacher's wording edits that were on
it?**
- *Meaning:* in E3 you chose that wording edits keep no history. Copying
  them into the replaced grade would keep the last edited words, which is
  what the student actually read.
- *Options:*
  - A. Copy them in.
  - B. Don't.
- *Recommendation:* A.

**Q4. When only the feedback wording is rewritten (refresh feedback),
should the old wording be kept?**
- *Meaning:* the score stays the same, but the words the student may have
  read are replaced.
- *Options:*
  - A. Keep the old wording in the history.
  - B. Only keep grades whose score changed.
- *Recommendation:* A.

**Q5. How long is the history kept, and what goes into a student's data
export?**
- *Meaning:* this sets how long old grades are kept, and what a student
  receives when they ask for their data.
- *Retention options:*
  - A. As long as the paper itself. Deleted with it, including when a
    student is erased.
  - B. Cut to numbers only after 3 years.
- *Export options:*
  - X. Only grades the student was shown, as they were shown.
  - Y. Everything.
- *Recommendation:* A and X.

**Q6. Who can see a paper's grade history?**
- *Meaning:* who can open the list of earlier grades.
- *Options:*
  - A. The course's teacher, plus the super admin. This matches your E3
    ruling that school admins do not see feedback edits.
  - B. A plus the school admin.
  - C. A plus the student, for grades they were shown.
- *Recommendation:* A.

**Q7. How many strictness levels, which one wins, and how does a teacher
re-grade at a level?**
- *Meaning:* the scale, the order when several are set, and the re-grade
  button.
- *Options:*
  - A. Three levels: Lenient, Standard, Strict. The most specific setting
    wins: this one grading, then the assignment, then the course, then the
    teacher's default, then Standard. A teacher can pick a level for one
    re-grade, or change the saved setting.
  - B. Five levels, otherwise as A.
- *Recommendation:* A.

**Q8. Should a grade the AI is unsure about go to the review list?**
- *Meaning:* when the AI says it is less than 80% sure, the paper joins the
  teacher's review list. When the AI says nothing, the paper is left alone.
- *Options:*
  - A. Yes, below 80%.
  - B. Yes, at another number.
  - C. No, just show the number.
- *Recommendation:* A.

### Decided unless you say otherwise

- **Full copy** of each replaced grade, as you asked: about 9-10 KB for a
  10-question paper and about 28 KB for 30 questions.
- **Older papers:** history starts at go-live, and an old grade is copied
  in the first time it is replaced.
- **Change-source names** are AI grading, approved AI re-grade, teacher
  edit, admin edit, and before history. The existing "was regraded" flag
  stays as it is.
- **Strictness settings live in the code** and change only through a
  reviewed release (BE-I-06).
- **Changing a level never re-grades anything by itself.**
- **The price is the same at every level.**
- **Standard is exactly today's grading.** The saved-answer store is
  emptied once at push 2.
- **Release check cost:** proving Lenient ≥ Standard ≥ Strict needs a paid
  live run of the test set at all three levels, about 63 paper gradings.
  You approve the cost before it runs.
- **Admin screen:** edits there are recorded in the history. The fields
  are not made read-only, because that would remove an ability.

---

## 7. Web sources

- Canvas grade history access:
  https://developerdocs.instructure.com/services/canvas/permissions/details/file.permissions_view_grade_changes
  and https://community.canvaslms.com/docs/DOC-13024
- Model-specific leniency in LLM rubric grading:
  https://arxiv.org/pdf/2612.13946
- Rubric calibration and leniency: https://arxiv.org/html/2603.23714

---

## 8. Changes from revision 1 (Fixer challenge, SM-accepted)

1. **Discard a held re-grade.** New route (§2.4), `held_outcome=discarded`,
   and Q2 for unreleased papers. Checked: `take_held_result` is the only
   code that empties `pending_result`.
2. **The level is its own cache-key field** in `MatchContext`, with
   `CACHE_VERSION` v2 → v3, `grading_strictness_version`, a two-level miss
   test, and corrected Standard wording (§4.2). Checked: `GradingConfig`
   is global. Name corrected: `MatchContext`, not `CacheContext`.
3. **`result_source` is outside `GRADING_RESULT_FIELDS`**, named
   explicitly, including in `PROMOTION_FIELDS`' use at update-grade.
   `held_values` falls back to `db_default` for any missing key, with one
   test per push (§2.2). Checked: `to_python(None)` with an explicit NULL.
4. **Confidence is decided on the raw reply value**; missing means unknown;
   0-1 floats are scaled (§4.5). Checked: `_coerce_confidence` gives 0.
   Added: 211 of 288 recorded replies carry no value.
5. **Writers added:** admin (recorded; read-only noted as the other
   option), held-words rewrite, and `format_grade` (no lock; a lock is
   added). Data migrations are stated as not recording. The guard covers
   four write forms (§2.1, §2.3).
6. **The founder's first-form note** is now Q1, with the note and its test
   updated if A.
7. **History visible to the course teacher and super admin**, aligned with
   E3 Q10 (§2.5, Q6).
8. **Entry-aware export overlay** under E3 rule 4; `edited_by` left out of
   the copy (§2.8).
9. **Precedence** adds `request`; Settings are always the course
   teacher's; scheduled runs store a request level and resolve the rest at
   run time (§4.3).
10. **The benchmark needs live mode**, with the cost and the owner as
    approver (§4.6).
11. **Stated no-entry writers**, plus the pre-existing
    `_refuse_unreadable_answers` finding (§2.1).

**Questions:** 16 cut to 8, in plain words. The rest moved to "Decided
unless you say otherwise".

---

## 9. Owner answers and build notes (push 1, 2026-12-23)

**Answers:**
- Q1 A, Q2 B, Q3 A, Q4 A ("feedback reworded"), Q5 A and X, Q6 A (Django
  admin registration of the history allowed), Q7 A and Q8 A (push 2).
- The "decided unless you say otherwise" list stands.

**Built as planned, with these notes:**
- Refusals (Fixer M1, after review): on all three routes anyone but the
  course's teacher (and, for reading, the super admin) gets **404**, as the
  plan said, and no denial is recorded. The first build answered 403 through
  `IsTeacher | IsSuperAdmin`, whose denial recorded a student as attempting
  an admin action.
- A super admin's read is an `ADMIN_ACTION` event (the `IsSuperAdmin`
  hook, asked only once the user is a super admin), as every super-admin
  route is.
- Ids that are not UUIDs are 404, not 500 (Fixer M2).
- The admin writes only the fields it changed, onto the locked row, and a
  change of the held result drops the held words' edits (Fixer L1).
- A restored grade keeps the entry's `max_points`; if the assignment's
  total changed since, it shows the old maximum (Fixer L2; frontend note).
- Restore while a re-grade is held is refused (409
  `REGRADE_AWAITING_APPROVAL`, a new remediation variant) rather than
  discarding the held one silently. Wording approved by the owner
  2026-12-23: "Publish it or discard it, then restore the earlier grade."
- Discard with nothing held: new code `NO_HELD_REGRADE` (409). Wording
  approved by the owner 2026-12-23: "This submission has no re-grade waiting
  for your approval."
- Restored edits come back without who made them (that is not copied) and
  without their training labels (question number, criterion); the overlay's
  safety net still applies to them.
- `format_grade` is queued by nothing today; it still gets the lock and the
  record, so it is safe if it is used again.
- The guard (`students/tests_grade_history_guard.py`) resolves named field
  lists from each module; a list it cannot read counts as a write in any
  module that names `StudentSubmission`, and a write that names a watched
  column counts everywhere. `record_bulk` calls are scanned by name.
- The export's `earlier_grades` and its README line ("Earlier grades a
  teacher replaced are listed under earlier_grades, as the student was shown
  them.") were approved by the owner 2026-12-23;
  `EARLIER_GRADES_EXPORT_APPROVED` is on.
