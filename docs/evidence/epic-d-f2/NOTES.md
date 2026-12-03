# Epic D/F2 build notes

## Known limits

- **Word export: numbered lists can continue each other's numbering** (S5,
  `lessons/export.py`, accepted by the SM on 2026-11-30 as a known limit).
  Every numbered list uses Word's built-in "List Number" style, and
  python-docx cannot start a new numbering instance. Two separate numbered
  lists in one lesson may therefore number as 1, 2, 3 then 4, 5 instead of
  restarting at 1. All text and structure are kept. The PDF export is not
  affected: it uses HTML `<ol>`, which restarts each list.
- **A department delete's "move" can take the target past the lesson limit**
  (S6, SM ruling 2026-11-30). Moving a deleted department's lessons to
  another department of the school does not check `LESSONS_PER_OWNER_LIMIT`
  (default 2,000), the same as the tags kind: it is an admin reorganizing,
  not a teacher creating. Creating, uploading or copying into that
  department is refused (W15) until it is back under the limit.

## Decisions

- **Lesson export audit event: DATA_EXPORT, not a new LESSON_EXPORT** (S5,
  `lessons/export_views.py`, SM ruling 2026-11-30). Each PDF or Word
  download records the existing DATA_EXPORT event ("Data export") with
  target_type "Lesson" and counts only (`file_count`, `file_size_bytes`),
  exactly as assignment PDF downloads do. The plan (STEP0_PLAN §12 item 8
  and the S7 line) names an export event; DATA_EXPORT is that event, so no
  new enum value, label or metadata allow-list entry was added.
- **The upload route sits before the lesson router** (`lessons/urls.py`):
  the router's `lessons/{pk}` accepts any segment and would otherwise catch
  `lessons/upload`. Pinned by
  `lessons.tests_upload_export_views.UploadTests.test_upload_is_not_caught_by_the_lesson_detail_route`.
- **The library is its own app** (`library/`, S7). Entries are copies:
  copy-in snapshots the teacher's own assignment (only one they can reach,
  `assignments.copy.reachable_source`), copy-out makes a new assignment in
  the teacher's course. Both take up to `BULK_LIMIT` (50) ids and answer
  per item. The copied fields are `assignments.copy.CONTENT_FIELDS`, shared
  with the E2 copy, so the two cannot drift.
- **Copy-out is for teachers only** (S7): a school admin has no course to
  copy into.
- **Add and save take no tag ids** (S7): an entry's tags are set through the
  department tag routes (`tag_services.register_link`), as for lessons.
- **The admin's save is always refused** (S7, Q12 A, LB4): the schema
  documents only 403 and 404 for it, and `departments.tests_swagger` lists
  it in `ALWAYS_REFUSED` rather than inventing a success response.
- **A title clash on save reuses DRF's unique-set message** (S7): no new
  wording was needed.
- **The library is dark until `DEPARTMENTS_ENABLED`** (S7): all six routes
  answer 404 while it is off, and are listed in the route-coverage guard.
- **LB1's time comes from `lessons.service.edit_time_display`** (S6/S7),
  so the lesson and library conflict messages read the same.
- **Library search is the lesson search on the entry's own fields**
  (FR-F-13, plan §7.2): `q`, `tag_ids` (the department's own tags only),
  `edited_from` and `edited_to` on the two library lists. The vector is built
  per query, not stored: a department's library is limited (Q18), so no
  migration. It covers the title, instructions, source text and question
  texts (the first 50,000 characters of each).
- **Version history is append-only except the 10-minute draft replace**
  (S9, plan §4.3, Q5 A, SM conditions 2026-11-30). A version is kept on
  create and on a save that changes the title, content or status. A draft
  save by the same editor within 10 minutes of the start of their last
  draft version updates that row in place; a published version, the
  lesson's first version and a restore are never replaced. Every published
  version and the last 50 drafts are kept (pruned in the same transaction).
  The number is the lesson's version, taken under the lesson row lock. The
  editor is a foreign key set to null when the account goes; the name stays,
  as `last_edited_by_name` does. There is no teacher data export, so none
  includes versions. Restore goes through the normal save (If-Match, stays
  published) and records LESSON_UPDATE with `restored_from`; no new label.
  Versions are never searched, copied, put into the library or the copy-out.

## Changes from the plan

- **AI lesson creation bills through the task row's own job, not a
  LESSON_GENERATION job** (S4, SM ruling 2026-11-30). Plan §11 said
  `begin_single_call` with `AIJobType.LESSON_GENERATION`; that helper always
  makes a SINGLE_CALL job and has no task row to poll. The lesson is made by
  a Celery task (`BackgroundTaskType.LESSON_GENERATION`) whose one provider
  call runs inside `metered_unit(processing_task_id=row)`, the path grading
  already uses: one job (the unit's SINGLE_ITEM), one hold, charged only when
  the lesson is saved. `AIJobType.LESSON_GENERATION` stays: it has been in
  billing migration 0074's choices since B1a (03a §2.2), and removing it
  would add a billing migration that changes nothing in the data.
- **Every failure of an AI lesson shows W9** (S4). A bad reply, a provider
  error, a lesson that cannot be saved (the lesson limit, a membership ended
  mid-request) all show "We couldn't create the lesson. You weren't charged.
  Try again.", since none of them charged anything. Only a credit or plan
  refusal keeps its own existing sentence.
- **execute_graded_task takes an optional `max_tokens`** (S4, plan §11 c,
  SM ruling). Default None: every existing call is unchanged (a guard test
  checks no other caller passes it); the lesson call passes 4,000, and
  `CALL_HEADROOM["generate_lesson"]` was 6,000 until the real-model run.
- **Real-model run** (S4, SM go 2026-11-30; local separate DB, one call):
  x-ai/grok-4.3, prompt LESSON_GENERATION_PROMPT_1:a7ea3264, finish stop,
  1,347 in + 1,162 out (467 reasoning) = 2,509 total_tokens, 0.0045 USD,
  estimate 6,902; structure check passed (title, the ten W24 headings in
  order, grade 5, overview grade line). Headroom set to 4,500 (the 4,000
  cap plus the 445 input gap seen); the upload quote's headroom digest moves,
  its CALL_HEADROOM_SINCE does not (it filters by task type).
- **Lesson depth** (owner, 2026-12-02). The first lessons were sound outlines
  but too thin to teach from, so LESSON_GENERATION_PROMPT_2 asks for the
  content itself inside the same fields and headings. The output cap
  is 10,000 (was 4,000) and
  `CALL_HEADROOM["generate_lesson"]` is 10,500 (was 4,500: the cap plus the
  445 input gap). The headroom digest moves again; CALL_HEADROOM_SINCE does
  not, for the same reason. The user message carries a LENGTH TARGET worked
  out from the minutes (25 words a minute, at most 4,500), because a rate in
  the prompt alone was ignored. Real samples, 4 lessons: 2,391 to 4,764
  output tokens, finish stop, 35 to 62 s, so the 300 s provider read timeout
  needs no change. Step activities, homework and teacher notes keep
  their line breaks: one paragraph per line.
- **Lesson setting C (run b of the lesson depth runs)** (owner,
  2026-12-02). After four test settings
  (team report), lessons run on today's model with high reasoning
  (`REASONING = {"effort": "high"}`, sent as the request's
  `extra_body.reasoning`, by the lesson call only: a guard test). The
  output cap is 20,000 (run b's longest reply was 15,850, on the
  180-minute lesson) and `CALL_HEADROOM["generate_lesson"]` is 20,500 (the
  cap plus the 428 to 445 input gap), so a normal request shows 24 credits
  (14 before). Other AI features keep their model, reasoning and headroom.
  The headroom digest moves; CALL_HEADROOM_SINCE does not.
- **Lesson prompt 3** (owner, 2026-12-02). Samples on prompt 2 had no LaTeX
  in some math lessons (math in words), while assignment generation gets
  good LaTeX from the same model. LESSON_GENERATION_PROMPT_3 is prompt 2
  with section 3 of ASSIGNMENT_GENERATION_PROMPT_6 (the escaping law,
  inline and display math, the reference, the Unicode ban, forbidden
  patterns, every field, the checks, a worked example) adapted: no HTML
  (display math is $$...$$ on its own line), the lesson's field names,
  spoken lines and answer keys as examples, plain-text years and timing
  cues, and the money and no-quotes rules kept. About 3,300 tokens more,
  counted by the estimate: a normal request shows 27 credits at the
  20,000 cap (24 with prompt 2).
- **Lesson setting, final** (owner, 2026-12-03). Setting C for all lessons,
  prompt 3 kept, a normal request shows 27 credits. Advanced math may still
  come out in words: the prompt 3 calculus sample had 6 formulas, the
  equations sample 124. Prompts 1 and 2 moved to
  `ai_processor/prompts_archive/`.

- **Lesson math and node names** (owner, 2026-12-02, round 2). The generator
  wrote bulletList, listItem and bold; the converter and the export use
  bullet_list, list_item and strong, so PDF and Word lost bullets and bold.
  It now writes the house names, and the export reads both (`house_names`),
  so lessons already saved need no data migration.
  Math is LaTeX in $...$ or $$...$$; editor math nodes (attrs.latex) are kept
  in PDF, Word and the search text. A lesson saved before this with a math
  node gets it into the search text at its next save. Money stays text: a "$"
  opens math only when the text up to the next "$" can be a formula, and in
  the PDF page every other "$" sits in its own element, so the shared KaTeX
  renderer (unchanged) cannot pair it. The prompt writes money in words.
  Word equations: `latex2mathml` 3.81.1 (MIT, pure Python, no dependencies,
  77 KB, no advisories) reads the LaTeX, and `lessons/latex_math.py` writes
  the Office Math. The MathML-to-Office-Math packages were not used: all come
  from one 2019 library and its copies, with one release or one new author.
  A formula it cannot convert keeps its LaTeX text.
  The math and line rules are also said in the user message, after the
  teacher data (MATH_FORMAT, LINE_FORMAT in `lessons/generation.py`). Even so,
  grok-4.3 as set today often writes math in plain words: 2 of 7 trial runs
  had any LaTeX. That is the model, not the export.

- **No DEPARTMENT_LIBRARY_ENABLED flag** (S7). Plan §3 named two flags,
  `LESSONS_ENABLED` and `DEPARTMENT_LIBRARY_ENABLED`. Only the first was
  built: the shared library is gated by `DEPARTMENTS_ENABLED` (it is part of
  a department and dark with it), and department lessons need both
  `LESSONS_ENABLED` and `DEPARTMENTS_ENABLED` (a test checks they are dark
  with lessons off and departments on, lessons/tests_df2_gaps.py).

## Possible follow-ups

- **School admin download of a department lesson (PDF, Word)** (S6, SM
  2026-11-30: a possible follow-up, not a gap). The admin reads, saves and
  deletes department lessons on `school-admin/departments/{id}/lessons/{pk}`;
  the download route (`lessons/{pk}/download?file_type=pdf|docx`, one route
  since 2 Dec 2026) is for teachers, so members can download department
  lessons and the admin cannot yet. Adding it means one admin-prefix route
  reusing the export view.
