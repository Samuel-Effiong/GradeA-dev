# Remove course Topics: plan (no build until the owner signs off)

Branch `task/remove-topics`, based on d1f081bf1 (the unpushed feature-adoption
beat fix and acquisition chart, which already edit
`departments/tests_differential` route lists).

Owner, 2026-12-16: "remove the topics implementation". Units are Unit tags on
assignments (`tags.TagType.UNIT`). There is no Unit at the course level.

Rulings already given:

- **1B.** Existing topics are deleted, not converted. `backfill_topic_tags` is
  not run.
- **2A.** The three analytics that read topics switch to Unit tags.
- **3A.** The API goes in one release, with no transition period.

## 1. What the spec says, and where this departs from it

- **FR-C-09** (`docs/phase2/architecture/01a_requirements_specification.md:95`)
  says every `Assignment.topic` "becomes an `AssignmentTag` of type `UNIT`;
  the source model is left in place until a later contract step".
  `03a_data_model.md:219-222` and `:687` say the same, as does `05_epics_b_to_i_roadmap.md:80, :240`.
  - **Ruling 1B replaces the conversion half.** This plan is the "later
    contract step", without the backfill.
  - I'll record the ruling in the frontend note and in the commit message, so
    the spec gap has a source.
- **FR-C-07** (`01a:93`) makes Unit a first-class analytics dimension. Ruling 2A
  moves the three topic analytics onto that dimension, in line with it.
- **FR-C-08** (`01a:94`), tag-name normalization, is not touched. Unit tags
  already follow it.
- **The expand / migrate / contract process** (`docs/MIGRATIONS.md` §3) decides
  the two-step migration in §4.

## 2. What the data looks like

Counted on the beta DB, read-only, 2026-12-16:

| | count |
|---|---|
| Topic rows | 15, in 5 courses |
| Assignments with a topic | 0 |
| Pending assignments with a topic | 0 |
| `AssignmentTag` rows with source `TOPIC_BACKFILL` | 0 |
| Unit tags | 1 |
| Assignments with a Unit tag | 0 |
| Kept uploads / upload quotes whose relaunch holds a `topic_id` | 0 / 0 |

So on beta the delete loses 15 topic names and no filing.

I can't reach production. Production (main) still runs the topics feature. Its
counts need a read-only look before this reaches main (SM, §11 risk R1).

## 3. Migrations (two pushes, so a deploy never has old code reading a dropped column)

Next free numbers, the same on origin/beta, d1f081bf1 and every local task
branch:

- assignments **0047**
- classrooms **0022**
- tags **0011**

origin/main is behind (assignments 0040, classrooms 0016, no tags app). It
gets these through the normal beta-to-main merge.

### Push 1: the code and model state only. Additive, so the CI safety check passes without a marker.

**`assignments/0047_remove_topic_state`**: `SeparateDatabaseAndState`, with
`RemoveField` on `Assignment.topic` and `PendingAssignment.topic`, and
`database_operations=[]`.
- The `topic_id` columns stay in the database (nullable, no default), so a
  worker still on the old release can keep reading and writing them during the
  deploy.
- The new code no longer selects or inserts them.

**`classrooms/0022_delete_topic_state`**: `SeparateDatabaseAndState`, with
`DeleteModel("Topic")` and `database_operations=[]`.
- It depends on assignments 0047, so the foreign keys leave the model state
  first.

**`tags/0011_linksource_no_topic_backfill`**: `AlterField` on
`AssignmentTag.source`, dropping the `TOPIC_BACKFILL` choice.
- Choices only: no SQL.
- There are 0 such rows on beta.

**Rollback of push 1:**
- Code can be rolled back; to roll back the model state, migrate assignments
  back to 0046 and classrooms back to 0021 (state only).
- The table and columns are still there with their rows, so nothing is lost.
- The data is only deleted in push 2.

### Push 2 (the next beta push after push 1 is live): the drop. Marked `# expand-contract-step: contract`.

**`assignments/0048_drop_topic_columns`**: `RunSQL`:
- `ALTER TABLE assignments_assignment DROP COLUMN IF EXISTS topic_id`
- the same for `assignments_pendingassignment`
- The FK constraints and indexes go with the columns.
- `reverse_sql` adds the columns back empty, as nullable UUIDs with their FK
  and index, matching the push-1 state.

**`classrooms/0022_delete_topic`**: `DeleteModel` Topic, which drops
`classrooms_topic`. It depends on assignments 0048.
- The reverse recreates an empty table with its columns and the
  `unique_topic_name_per_course` constraint.
- This is where ruling 1B takes effect: the 15 beta topics are gone.

**Deploy window (short):** the migrations run before the new release takes over.
- Until it does, the old release can't delete a course: it still looks for
  `classrooms_topic`. The delete fails and rolls back; nothing is lost.
- Assignment saves work on both releases throughout.

**Locks** (measured on a local copy with 200,000 assignments, 110 MB):
- 0048 holds its exclusive locks for 8-14 ms (both assignment tables and
  `classrooms_topic`); 0022 holds one on `classrooms_course` for 7-13 ms.
- Both set `lock_timeout` to 5 s. Behind a long open transaction the migration
  gives up and the deploy stops with the old release still serving. Deploy again.

**Rollback of push 2: reverse the code and the migrations together.**
- Old code on the new schema can't delete a course.
- The push-1 release doesn't have these two migration files, so reverse them
  first, from the push-2 code: `migrate classrooms 0021`, then
  `migrate assignments 0047`. Then roll the code back.
- Don't run push-2 code against a push-1 database that has topic rows: it can't
  delete a course that owns any.
- Migrating back recreates the schema empty.
- The topic rows are lost. Ruling 1B accepts that.

**Production:**
- A single beta-to-main merge would bring both pushes in one deploy, which
  reopens the window the split closes on beta.
- So for main, the SM ships push 1's commits in one release and push 2's in a
  later one (§11 R2).

## 4. API removed in one go (3A)

Each removed item, with its route or field, is listed in the frontend note,
`docs/evidence/remove-topics/FRONTEND_NOTE.md`, written in the build.

**Routes removed** (they will be the house 404):
- `GET/POST /api/v1/topics/`
- `GET/PATCH/DELETE /api/v1/topics/{id}/`
- `POST /api/v1/course/{id}/topics`
- `POST /api/v1/assignments/{id}/associate-topic?topic_id=`

**Fields removed:**

| Where | Field |
|---|---|
| Course list, detail, `my_courses`, create/update answers | `topics` |
| Course create/update body | `topic_names` (write) |
| Assignment answers (`AssignmentSerializer`, `AssignmentListSerializer`, `AssignmentListStudentSerializer`, `AssignmentDetailSerializer`) | `topic` |
| Request bodies of create, create-async, PATCH, update-async, upload, upload-async (multipart), generated-draft save, text update | `topic` (write) |
| `POST /api/v1/submissions-credit-estimate` (assignment files) | `topic_id` |
| Task context `additional_ids` (task/notification answers in `users`) | `topic_id` |
| `GET teacher-admin/dashboard/courses/{id}` → `performance` | `average_assignment_grade_by_topic` (replaced, §6.1) |
| `GET teacher-admin/dashboard/assignments/{id}` | `unit` (replaced, §6.2) |

**Old callers:** a `topic`, `topic_names` or `topic_id` still sent in a body
is ignored, not refused. DRF drops unknown fields, and multipart readers stop
reading the key. An old frontend keeps working; its topic picker just does
nothing.

## 5. Files and symbols

### classrooms
- **`models.py`:**
  - class `Topic`.
  - The `COURSE_ACCESS_ENROLLMENT_STATUSES` comment: its "topics" bullet goes
    (four endpoints become three).
- **`serializers.py`:**
  - `TopicSerializer` (including its `validate_course`).
  - `CourseSerializer.topics`, `topic_names`, `Meta.fields`.
  - `create()` / `update()` topic handling.
  - The `Topic` import.
- **`views.py`:**
  - The `Topic` and `TopicSerializer` imports.
  - `"topics"` in the course `prefetch_related` (~L1371).
  - The `create_topics` action and its `extend_schema` (~L1911-1960).
  - `TopicViewSet` and its schema block (~L2615-2711).
  - The comments at ~L1406, L1742-1747 and L1774.
- **`urls.py`:** the `topics` router registration and the import.
- **`signals.py`:** `clear_topic_cache`, the `Topic` import, the docstring at L56-61.
- **`admin.py`:** `TopicAdmin`. It's dead: never registered.
- **`test_documentation.md`:** one line.

### assignments
- **`models.py`:** `Assignment.topic` (L76) and `PendingAssignment.topic` (L275;
  that's the second model).
- **`serializers.py`:**
  - The `Topic` import.
  - `topic` in the `Meta.fields` of `AssignmentSerializer` (L133),
    `AssignmentListSerializer` (L332), `AssignmentListStudentSerializer` (L399)
    and `AssignmentDetailSerializer` (L475).
  - `AssignmentSerializer.validate` topic check (L183-188).
  - `GeneratedAssignmentSerializer.topic` + validate (L737-763).
  - `AssignmentTextSerializer.topic` + validate + update (L792-877; the
    docstring at L822 names `TopicSerializer`).
- **`views.py`:**
  - The `Topic` / `TopicSerializer` imports.
  - The Swagger examples (L284, 312, 373, 398).
  - Topic handling in:
    - `create` (L594-603)
    - `create_async` (L688-697)
    - `partial_update` (L798-829)
    - `update_async` (L898-950)
    - the `associate_topic` action (L972-1011)
    - `upload_assignment` (L1020-1157, the schema plus the scoped lookup)
    - `upload_assignment_async` (L1224-1420, including the relaunch
      `{"topic_id": ...}` and the task kwargs)
    - `save_generated_assignment_draft` (L2011)
  - `_build_course_context`: the topics line (L1536-1556; wording in §7).
- **`services.py`:**
  - The `topic` parameter of `extract_assignment_data` (L1135) and its caller
    path (L1212-1226, L1247, L1284).
  - The comments at L378 and L382.
- **`tasks.py`:**
  - `update_assignment_background_task(topic_id=None)` and
    `upload_assignment_async(topic_id=None)`: the kwarg stays, ignored, in
    push 1, so a message queued by the old release still runs. Push 2 removes
    it.
  - The `Topic` import and lookups (L45, L406-417, L1659-1686).
  - `"topic"` in `send_new_assignment_posted_notification`'s `select_related`
    (L2480).
- **`pending.py`:**
  - `"topic"` in the re-read fields (L64-68).
  - `select_related` (L159, L183).
  - `topic_id` handling (L224-227).
- **`file_uploads.py`:** the `topic` parameter (L97, L146).
- **`copy.py`** and **`pdf_cache.py`:** comments only.
- **Migrations:** 0047 and 0048 (§3).

### students
- **`upload_quote_views.py`:**
  - The `Topic` import.
  - The `topic_id` field.
  - The schema (L243, L265).
  - The lookup and relaunch (L298-302): the relaunch becomes `{}`.
- **`upload_quote_confirm.py`** (L245) and **`item_retry.py`** (L416): stop
  passing `topic_id`. Old relaunch rows `{"topic_id": null}` read fine (`.get`).
- **`task_context.py`:** `additional["topic_id"]` (L128-129), comment L32.
- **`models.py`:** the relaunch comments (L765, L847).

### dashboard
- **`views.py`** L3462 and L3667: §6.1 and §6.2.
  - Cache key suffixes: `:wf1` → `:wf2` (course) and `:qd6` → `:qd7`
    (assignment), so no 15-minute entry in the old shape is served.
- **`serializers.py`:** `AssignmentGradeByTopicSerializer` →
  `AssignmentGradeByUnitSerializer`; `PerformanceStatsSerializer` field; the
  `TeacherAssignmentAnalyticsSerializer.unit` field (L430).
- **`services.py`:**
  - `"topic"` / `"assignment__topic"` in `select_related` (L58, L67, L267,
    L283).
  - `low_performance_topics` (L416-458).
  - `_build_commonalities` (L614-626): §6.3.

### tags
- **`management/commands/backfill_topic_tags.py`:** delete (recommendation
  below).
- **`models.py`:** the `LinkSource.TOPIC_BACKFILL` choice, and the
  `AssignmentTag.source` comment.
  - The `source` column stays: every row is `USER`, and dropping it is a
    contract step with no benefit.
- **`services.py`:** docstrings at L141 and L601 that name `--reverse`. The
  "a kept link keeps its source" code stays: harmless and covered.
- **Migration** 0011 (§3).

**Recommendation on the backfill:** delete `backfill_topic_tags` and
`tags/tests_backfill.py`. Under 1B nothing may run it, and once push 2 drops
`classrooms_topic` it can only fail. Keeping it would leave a command that
reads a table that doesn't exist.

### Other
- **`ai_processor/services.py`** L5620-5624, the system-message clause about
  existing topics: Q3.
- **`audit/serializers.py`:** `"TopicViewSet": "Topic"` stays, so audit rows
  written before the removal still show a readable resource name (audit is
  append-only). I'll add a comment saying why.
- **`templates/json_converter.py`:** a dev script; drop its `"topic": ""` key.
- **Living docs:**
  - `docs/backend/classrooms.md`, `assignments.md`, `data-model.md`,
    `BACKEND_REFERENCE.md`, `README.md`
  - `docs/decisions/ASSIGNMENT_LIST_SCHEMA_CONTRACT.md`
  - the two `docs/backend/*.html` references
  - Historical evidence and phase2 plans are left as written.

### Left alone, as instructed
- Lessons' free-text `topic` form field (`lessons/serializers.py`,
  `generation.py`, `wording.py` W23, `docs.py`).
- ai_processor "off topic" / "on topic" text (`extraction_flags.py`,
  `tests_h264_*`, `tests_h242_*`).
- The prompt `.txt` files: no prompt file changes.

## 6. The analytics, on Unit tags (2A)

**Who sees what:**
- Unit tags have no per-viewer hiding. `tags.services.visible_to` hides only
  department LESSON tags.
- Anyone who can open these dashboards can already see the same tags on the
  course's assignment list (`prefetch_tags`, every link).
- Teacher-owned and department-owned Unit tags both count, read from the
  assignment's links, so no name reaches someone who couldn't already read it.

**Flag:** while `TAGS_ENABLED` is off, assignment lists show no tags, so the
by-Unit figures show no tags either:
- the course list holds only the "not in a unit" row
- `unit_tags` is `[]`
- weekly summaries fall back to titles

**Staleness:** a tag change already bumps the course teacher's user scope
(`tags.services._refresh_assignment_lists` → `bump_assignment_course_scopes_bulk`),
which both dashboard keys carry.

### 6.1 Course dashboard: `performance.average_assignment_grade_by_unit` (replaces `..._by_topic`)

Rows: `{"unit_tag_id": uuid|null, "unit_tag_name": str|null, "avg_score": float}`.
Same `avg_score`, same place in the answer.

There are two queries, whatever the number of tags (no N+1). Both run over the
existing `graded_submissions` and `grade_service.mean_percentage()`, so it
stays points-weighted when categories are on.
1. `graded_submissions.filter(assignment__tag_links__tag__tag_type=UNIT)
   .values("assignment__tag_links__tag_id", "assignment__tag_links__tag__name")
   .annotate(avg_score=...)`, ordered by the tag's normalized name.
   - Filter and values share one join, so an assignment with several Unit tags
     puts each submission once into each tag's group, and never twice into
     one (`tags_assignmenttag_uniq`).
2. The untagged row: `graded_submissions.exclude(assignment__tag_links__tag__tag_type=UNIT).aggregate(...)`.
   - It's appended last as `{null, null, avg}`, only when it has rows. That
     matches today: an assignment with no topic already makes a
     `{"assignment__topic__name": null}` row. See Q1.

### 6.2 Assignment dashboard: `unit_tags` (replaces `unit`)

- Today `unit` is `str(topic)` (`"<course> - <topic>"`) or null.
- New: `"unit_tags": [{"id": uuid, "name": str}, ...]`, the assignment's Unit
  tags in tag-name order, `[]` when there are none.
- One query, through the assignment's `tag_links`, filtered to UNIT.
- The name is plural because an assignment can carry several. See Q1 for the
  names.

### 6.3 Weekly course summary (`WeeklyCourseSummaryService`)

**Data:**
- `course_submissions_qs` gets a nested
  `Prefetch("assignment__tag_links", AssignmentTag.objects.filter(tag__tag_type=UNIT).select_related("tag"), to_attr="unit_links")`.
  That's one extra query for the whole course, not per student.
- `_collect_low_performance_patterns` adds every Unit tag name of a
  low-scoring assignment. An assignment with no Unit tag still falls back to
  its title, as it does now with no topic.
- The internal key `low_performance_topics` becomes `low_performance_units`.
  It isn't in any output (`_serialize_student_for_output` leaves it out).
- Two tags with the same name, a teacher's own and a department's, count as
  one name, which is what the sentence is about.

**The commonalities line** is user-facing (email and dashboard). It is also AI
input: `generate_weekly_course_summary_narrative` JSON-dumps the summary into
the user prompt.

- Now: `Several at-risk students are struggling on work connected to the topic 'Fractions'.`
- Proposed: `Several at-risk students are struggling on work in the unit 'Fractions'.`

Q2 asks for approval.

**Golden recordings and prompt pins:**
- `WEEKLY_COURSE_SUMMARY_PROMPT.txt` doesn't change, so its version pin
  (`tests_ai_call_trace`) doesn't move.
- The golden recordings (`ai_processor/benchmark`, `tests_benchmark_golden`,
  `tests_extraction_benchmark_golden`) cover extraction and grading only. The
  weekly summary and assignment generation are not recorded, so no re-key and
  no re-record.
- No test pins the course-context text (`git grep "Existing topics"` finds
  only the code).

## 7. AI generation course context (`_build_course_context`)

- The line `Existing topics already created in this course: ...` goes. With no
  topics there's nothing to list.
- The system message that wraps the context says: "...ground any clarifying
  questions or topic suggestions you make (e.g. don't suggest a topic that
  duplicates an existing one below), but do not assume...". That's
  `ai_processor/services.py` L5620-5624. Without the list, "an existing one
  below" points at nothing. See Q3.

## 8. Tests (tests first, red, then the change)

### Delete

These test only the removed feature.

| File | What |
|---|---|
| `classrooms/tests_h297_topic_edit_keeps_assignments.py` | whole file |
| `tags/tests_backfill.py` | whole file |
| `assignments/tests_course_ownership_idor.py` | `ForeignTopicTest`, `GeneratedDraftSaveTopicTest` |
| `assignments/tests_security.py` | `ForeignTopicInjectionTest` and `test_teacher_cannot_move_their_assignment_onto_another_courses_topic` |
| `classrooms/tests_security_penetration.py` | the 10 topic tests |
| `classrooms/tests_tenancy_and_roster.py` | `TopicPermissionTest`, `CreateTopicsActionTest` |
| `assignments/tests_h263_list_error_shape.py` | `TopicBulkCreateErrorShapeTests` |
| `billing/tests/test_h38_part2_removed_teacher_routes.py` | the 6 topic route tests |
| `classrooms/tests_query_budget.py` | `test_topic_list_is_flat` |
| `AutoGrader/tests_cache_collateral_damage.py` | `test_saving_a_topic_spares_non_cache_keys` |
| `AutoGrader/tests_cache_generation_wiring.py` | `test_saving_a_topic_bumps_its_course` |
| `assignments/tests_extraction_service.py` | `test_topic_is_carried_over_and_can_be_cleared_deliberately` |
| `assignments/tests.py` | `test_course_context_caps_topic_list_at_fifteen` |
| `students/tests_upload_quotes_routes.py` | `test_a_topic_of_another_course_is_the_house_404` |

### Rewrite

The behavior stays; topics leave the fixtures and assertions.

| File | What |
|---|---|
| `assignments/tests_move_course_with_text.py` | the 2 tests, to category only |
| `assignments/tests_pending_create.py` | `test_a_topic_or_category_deleted_meanwhile_leaves_it_unfiled`, to category |
| `students/tests_kept_uploads.py` | the 2 tests: the relaunch holds no `topic_id` |
| `students/tests_kept_upload_retry.py` | the relaunch test |
| `students/tests_parked_files_kept.py` | the topic test |
| `students/tests_upload_quotes_confirm.py` | the topic test |
| `students/tests_upload_quotes_routes.py` | `test_assignment_files_create_with_a_topic` |
| `classrooms/test_serializers.py` | `test_course_serializer_contains_topics`: asserts the keys are gone |
| `dashboard/tests_regrade_average.py` | L189, L294: `by_topic` → `by_unit` with a Unit tag |
| `classrooms/tests_e1_snapshots.py`, `assignments/tests_c1_dark_snapshot.py` | snapshots without `topic`/`topics` |
| `departments/tests_matrix_fixture.py`, `tests_matrix_m.py`, `tests_df2_matrix.py`, `tests_differential.py` | drop topic fixtures and the `("topic-detail", "topic")` row (L425) |
| `assignments/tests_ai_output_allowlist.py`, `tests_e2_copy.py`, `tests_pdf_cache.py`, `tests_upload_pipeline.py`, `tests_c1_dark_snapshot.py` | fixtures |
| `classrooms/tests_course_payload_student_exposure.py`, `tests_fail_closed_ownership_validators.py`, `tests_teacher_access_sweep.py` | fixtures and route lists |
| `AutoGrader/tests_swagger_groups.py` (L311), `tests_student_classmates_guard.py` (L106), `tests_cache_invalidation_coverage.py` (L187), `tests_cache_bespoke_1114.py` (table text) | the route and model lists lose topics |
| `users/tests_h296_message_rewording.py` L511, `users/tests_activity_middleware.py` L213 | the "Choose a topic first." pin goes with `associate_topic`; the `topics:` prefix goes |
| `tags/tests_course_subject.py` L90, `billing/tests/test_b1b7_ai_job_id.py` | old-message kwargs / fixtures |

### Add

New module `classrooms/tests_remove_topics.py`, plus two in `dashboard`:

1. **The four removed routes** answer the house 404 for a teacher, a student and
   a school admin.
2. **Course payloads** (list, detail, `my_courses`) have no `topics`. A
   `topic_names` sent on create or update is ignored and the course saves.
3. **Assignment answers** (the four serializers) have no `topic`. A `topic`
   sent to create, create-async, PATCH, update-async, upload, upload-async and
   draft save is ignored: no 400, saved as usual.
4. **An upload quote's `topic_id`** is ignored, and its relaunch is `{}`. An
   old relaunch `{"topic_id": "<uuid>"}` and an old Celery message carrying
   `topic_id` both still run (push 1).
5. **The task context** has no `topic_id`.
6. **Course dashboard** (`dashboard/tests_unit_analytics.py`):
   - two Unit tags
   - an assignment with both, counted in each
   - an untagged row
   - a department Unit tag on department content
   - points-weighted when categories are on
   - flag off
   - the same query count with 1 or 5 tags
7. **Assignment dashboard:** `unit_tags` in name order; `[]` with none.
8. **Weekly summary:**
   - unit names for low scores, two tags on one assignment
   - title fallback
   - the new sentence (Q2)
   - a constant query count
9. **AI course context:** no topics line; the system message per Q3 (mocked;
   no AI call).
10. **Migrations:**
    - `makemigrations --check` clean.
    - Push 1 leaves `topic_id` and `classrooms_topic` in the database
      (`connection.introspection`).
    - The contract migrations drop them and reverse to the push-1 schema.

Plants (at most 3):
- counting an untagged submission in a tag group
- an N+1 per tag
- serving the old cache suffix

## 9. Runs

Targeted only, `--parallel 3` through `gap-test-slot`, flags blanked,
`--settings=settings_worktree`.

- **Apps:**
  - `assignments`, `classrooms`, `dashboard`, `tags`, `students`, `lessons`
  - `users` (house rule)
- **ai_processor:** `ai_processor.tests_prompt_fence`,
  `ai_processor.tests_ai_call_trace`, `ai_processor.tests_call_record_static`.
  The goldens aren't touched (§6.3).
- **Route and contract guards:**
  - `audit.tests_route_coverage`
  - `departments.tests_differential`, `departments.tests_df2_matrix`,
    `departments.tests_matrix_m`
  - `AutoGrader.tests_swagger_groups`
  - `AutoGrader.tests_student_classmates_guard`
  - `AutoGrader.tests_cache_*`
- **billing:**
  - `billing.tests.test_h38_part2_removed_teacher_routes`
  - `billing.tests.test_charge_on_cancel`
  - `billing.tests.test_b1b7_ai_job_id`
- **Guards:** the 69 guards in `~/Documents/Projects/GAP-kept-files/guards66.txt`,
  run serially.
- **Checks:**
  - `pre-commit run mypy --all-files`
  - `python scripts/check_migration_safety.py --base origin/beta` (push 1 clean;
    push 2 marked)
  - `makemigrations --check`

## 10. Commits

Lean, about 4 for push 1:
1. Tests first (red).
2. The removal and analytics.
3. Docs and the frontend note.

Push 2 is one commit (the contract migrations, plus removing the ignored
`topic_id` task kwarg), built after push 1 is live.

## 11. Risks

**R1. Production has live topics.**
- Main still has the full feature. Its row counts are unknown to me (no
  production DB access).
- The delete is ruled (1B), but a read-only count before the main release
  tells the owner what goes.

**R2. One main release carrying both pushes** would drop the columns while
old production workers still select them, giving errors for the length of the
deploy. Ship push 1 and push 2 to main in separate releases (§3).

**R3. Old frontend.**
- Still sends `topic`/`topic_names`/`topic_id`: ignored (§4).
- Still calls the four routes: 404.
- Still reads `average_assignment_grade_by_topic` / `unit`: the keys are
  missing, so the frontend must ship the note's changes with or after push 1.

**R4. Queued work.** Celery messages and kept-upload relaunches from before
push 1 carry `topic_id`. The task kwarg stays (ignored) until push 2.
Push 2 removes it: nothing has sent it since push 1, and a retry or a quote
confirm passes on `category_id` only.

**R5. Caches.**
- Dashboards: the new key suffixes.
- The course list/detail and `my_courses` 5-minute entries may serve an extra
  `topics` key for up to 5 minutes after deploy. Harmless; noted.

**R6. Audit history** keeps the `TopicViewSet` label (§5).

**R7. Shared migration numbers.** Another branch taking assignments 0047 or
classrooms 0022 before this lands means renumbering. I'll recheck at build
start.

## 12. Owner rulings (2026-12-16, relayed by the SM)

- **1A.** `performance.average_assignment_grade_by_unit`, rows
  `{unit_tag_id, unit_tag_name, avg_score}`, with one last null row for work
  in no unit; `unit_tags: [{id, name}]` on the assignment dashboard (§6.1,
  §6.2).
- **2A.** The commonalities sentence becomes: "Several at-risk students are
  struggling on work in the unit 'X'." (§6.3)
- **3A.** Drop only the clause "(e.g. don't suggest a topic that duplicates
  an existing one below)" from the generation system message; the rest stays
  (§7).

Build waits for the owner's explicit sign-off of this plan.

## 13. Owner questions (as asked; answered above)

1. **Names and the untagged row in the new analytics.**
   - **What it means:** the course dashboard's grade-by-topic list becomes a
     grade-by-Unit list; the assignment dashboard's `unit` becomes the
     assignment's Unit tags.
   - **Spec basis:** FR-C-07 makes Unit an analytics dimension. The spec is
     silent on field names and on untagged work.
   - **Options:**
     - **A.** `average_assignment_grade_by_unit` with rows
       `{unit_tag_id, unit_tag_name, avg_score}`, plus one last row with null
       id and name for work in no unit (today's shape keeps a null-topic row
       the same way); and `unit_tags: [{id, name}]` on the assignment
       dashboard.
     - **B.** The same names, but leave untagged work out of the list.
     - **C.** Keep the old key names (`average_assignment_grade_by_topic`,
       `unit`) with the new contents.
   - **Recommendation:** A. It keeps the frontend's current "no topic" row
     behavior, names say what they hold, and C would hide a shape change
     behind an old name.

2. **The weekly summary sentence** (email, dashboard and AI input).
   - **What it means:** the at-risk "common patterns" line names a unit
     instead of a topic.
   - **Spec basis:** silent on wording.
   - Now: "Several at-risk students are struggling on work connected to the
     topic 'Fractions'."
   - **Options:**
     - **A.** "Several at-risk students are struggling on work in the unit
       'Fractions'."
     - **B.** Other wording from the owner.
   - **Recommendation:** A. Smallest change, and it names the dimension the
     teacher tagged.

3. **The AI generation instruction about existing topics.**
   - **What it means:** the system message tells the model not to suggest "a
     topic that duplicates an existing one below". After the removal, nothing
     is listed below.
   - **Spec basis:** silent.
   - **Options:**
     - **A.** Remove just the example clause "(e.g. don't suggest a topic that
       duplicates an existing one below)". Rest unchanged.
     - **B.** Leave the text as it is.
     - **C.** List the course's Unit tags in its place (new AI input; a feature,
       not a removal).
   - **Recommendation:** A. It removes a pointer to nothing without adding
     anything; C can be a separate request.

No question on the backfill command, the `TOPIC_BACKFILL` choice, the
two-push split, the audit label or the ignored kwargs: those are
recommendations in §3-§5 that the SM can accept as house practice.
