# Epic D (Lessons) + F2 (Department Shared Library): Step 0 plan (plan only, draft 2, after cross-review with the Fixer's independent pass)

Draft 2 merges the lead's draft 1 (5883e47ee) with the Fixer's independent review (9cb040afc); the point-by-point comparison is in `CROSS_REVIEW.md`, the owner questions are now one list Q1-Q18 in `OWNER_SHEET.md`. Where §13 and older sections disagree, §13 and `CROSS_REVIEW.md` win. Lead planner: the Sonnet worker. Branch `task/epic-d-f2` from origin/staging 02e1a26e2 (F1 is on staging). No build before the owner approves this plan and its wording. Companion files: `OWNER_SHEET.md` (questions Q1 onward, wording W1 onward), `SPEC_CONFLICTS.md`.

Rule used when documents disagree: the Backend Requirements PDF binds (01a D-03). I read all 13 pages of it. Every decision below cites a BE-* id, or says "spec is silent".

## 0. Findings that change the plan (read these first)

1. **There is no lesson-upload path that is zero-credit today.** The assignment upload path accepts images and PDF only (`assignments/services.py:591` `prepare_ai_content`), and it reads an image by sending it to the vision model, which costs credits. BE-D-03 says "Lesson upload is zero-credit". So lesson upload reads text only by methods with no AI call (draft 2: the original file is not kept, finding 13): PyMuPDF `get_text()` for text PDFs (already a dependency), and a DOCX reader (no DOCX library exists in the repo). A scanned PDF or an image has no extractable text without an AI call, so draft 2 refuses them (Q2 A; Q2 C would keep them unsearchable). Sheet Q2.
2. **The "teacher's grade-level setting" (BE-D-03) does not exist in code.** I searched every model and settings file for grade level (any spelling) and found nothing. `Lesson.grade_level` in 03a §2.6 and "AI generation reads the teacher's setting" both point at something that is not there. Options in Q4.
3. **Optimistic concurrency does not exist anywhere in the code** (no `version` field, no `If-Match`, no ETag). NFR-REL-08 and FR-D-08 ("attribution correct under concurrent editing by two members") need a new mechanism. Plan §6.
4. **Search does not exist** (no `SearchVector`, no `pg_trgm`, no extension in any migration; only `icontains` on lists). Plan §7. I chose built-in Postgres full text search, which needs no extension.
5. **The tag app is not ready for lessons.** `tags/models.py` allows only SUBJECT and UNIT types and only TEACHER owners; there is no department owner and no lesson link table. Department lessons need department-scoped tags (A3, C2). So D/F2 must include a small tag widening ("C2-lite", plan §5). The `LESSON` tag type that points at a lesson (BE-C-03) belongs to C3 and is not needed by D; D only makes sure it can be added (§5.3).
6. **`Assignment.course` is NOT NULL** (`assignments/models.py:70-72`). A shared-library entry has no course. This is the open Q6/Q17 of the roadmap. My recommendation differs from the spec's working default (§8); it is Q6 on the sheet.
7. **PDF export is already built for assignments, and it is Chromium (Playwright), not WeasyPrint.** `assignments/pdf_renderer.py` has `render_html_to_pdf(full_html, ...)`, a warm shared browser with concurrency and queue limits, and KaTeX. The research agent recommended WeasyPrint, but we already run a hardened Chromium renderer, so lessons reuse it. DOCX does not exist: no `python-docx`, no export code. DOCX needs a new dependency (Q3).
8. **F1 left the extension points for exactly this work.** `departments/access.py` (`member_department_ids`, `can_member_edit(user, dept, surface, lock=)`), `departments/registry.py` (`ContentKind(key, count, move, delete)`; nothing registered yet) and `departments/tests_differential.py` (`PINNED_READ_ROUTES`: every new readable route must be added). The `can_edit` flag is ONE flag for lessons and library together (owner Q2 in F1). D/F2 must use these and must not invent a second access rule.
9. **`AIJobType.LESSON_GENERATION` exists and is unused**, and there is no lesson prompt. AI generation uses the single-call hold helpers (`billing/holds.py`: `begin_single_call`, `hold_for_call`, `abandon_single_call`) like assignment generation does. The estimate must come from a new, simple lesson estimate (BE-B-03).
10. **The zero-credit scope is a ContextVar and does not cross a Celery hop** (`billing/zero_credit.py`). A copy or upload that runs in a task must enter its own scope. Every zero-credit operation gets a name registered in `ZERO_CREDIT_OPERATIONS` and a test using `assert_operation_is_zero_credit`.
11. **Lesson PDF export cannot run on the Railway worker** (Fixer finding, verified). `assignments/pdf_renderer.py:834-875` refuses to start Chromium in a gevent-patched process, and Railway's worker is gevent 200. Lesson PDF therefore renders in the web process (gthread), as a cache-first GET keyed on lesson id and version, answering 503 with Retry-After when the shared render budget is full; never as a Celery task on that worker (owner choice Q17). Side finding, outside this epic: `prerender_assignment_pdfs` skips on Railway, so publish-time warm-up never runs there.
12. **Copy-in must check the source** (Fixer finding). Adding an assignment to the library requires the caller to reach that assignment (`teacher_course_access_q`), or a member could copy a colleague's answer key. P0 row 26.
13. **Original uploaded files are not kept by default** (Q2 A): text only, rebuilt on export. Scans and images are refused (Q2 A). Cloudinary Free is one pooled allowance and a permanent per-lesson file library would outgrow it.

## 1. What D and F2 each include (and what they do not)

| Requirement | Where | Notes |
|---|---|---|
| BE-D-01 Lesson entity, owner teacher or department, no session, no course | D | Schema test: no `session`/`course` column |
| BE-D-02 two creation paths, one stored entity | D | `source` = UPLOAD or AI_GENERATED; only provenance differs |
| BE-D-03 AI generation metered; upload zero-credit | D | Finding 1, 2, 9 |
| BE-D-04 Subject and Unit tags | D + C2-lite | §5 |
| BE-D-05 retrieval interface | D | Built here, consumed by E4 and H later. §7.3 |
| BE-D-06 copy at zero credit, deep, no reference to source | D | §4.4 |
| BE-D-07 draft/published and version history | D (last slice) | Q5 |
| BE-D-08 last edited by/at | D | Captured name and id (G-5 in F1 gaps) |
| BE-D-09 PDF and DOCX | D (PDF), DOCX per Q3 | |
| BE-F-04, BE-F-05, BE-G-03 Department Lessons (admin may create; members read/add/edit; flag enforced) | D+F2 (one slice: the department branch of Lesson) | F1 deferred the denial "on the real lesson API" to here |
| BE-F-06 last-edited on department lessons and library entries | D and F2 | |
| BE-F-07 per-member restriction enforced on lessons and library | F2 | Uses F1 `can_member_edit` |
| BE-F-08, BE-G-04 Shared Assignment Library (members add/edit/copy; admin may not create) | F2 | |
| BE-F-09, BE-G-05, BE-G-06 zero-credit, independent copies both ways | F2 | |
| BE-F-10 membership grants nothing else | D and F2 (matrix) | P0, §9 |
| BE-F-12 content survives removal; delete asks delete-or-move | D and F2 register their content kinds with F1's registry | §10 |
| BE-G-07, BE-G-08 empty list; individual teacher denied | D and F2 on the new routes | |
| FR-D-10, FR-F-13 search and filter | D and F2 | §7 |
| BE-C-06 tags carry over on copy and on adding to the library | D and F2 | Uses `resolve_in_scope` |
| BE-E-09 assignment generation grounded in a lesson | **E4, not here.** D only provides the retrieval interface it will call | |
| BE-C-03 LESSON tags, BE-C-07 analytics by lesson | **C3 / C2 later** |
| BE-C-05 merge | **In D/F2** (owner, 2026-11-30; see OWNER_SHEET "Tag merge added") | |

## 2. Reuse and what is new

Reused as they are:
- `departments/access.py`, `departments/registry.py`, department cache bump (`cachegen:dpt`), the F1 matrix fixture (`tests_matrix_fixture.py`: `build_world`, `private_canaries`) and the differential D0.
- `students/kept_files.py` (Cloudinary private raw storage, row-first, memory backend in tests), `AutoGrader/uploads.py` (`max_upload_size_bytes()`, 10 MB Free-plan default, configurable by env; `refuse_oversized_upload_request`, the 413 request cap) for the lesson file.
- `assignments/pdf_renderer.render_html_to_pdf` (Chromium, KaTeX) for the PDF; the `pdf_cache` idea keyed on a version number.
- `tags/services.resolve_in_scope`, `tags/normalize.py` for tags on copy.
- `billing/zero_credit.py` scope and `billing/testing/zero_credit.py` helper for every zero-credit claim.
- `billing/holds.py` single-call hold (`begin_single_call`, `hold_for_call`, `abandon_single_call`), `AIJobType.LESSON_GENERATION`, the door-style 402 refusal wording, `ai_processor/call_estimates.py` as the pattern for a lesson estimate.
- `assignments/copy.py` field list and per-item result shape for the library copy-out/in (§8.4).
- Audit enums that already exist: `LESSON_CREATE/UPDATE/DELETE`, `LIBRARY_ADD/EDIT/COPY`.

**Not reused, and why:** the upload quote and the upload door. The quote and door exist to tell a teacher what AI will cost before a *paid* upload. Lesson upload is zero-credit, so there is nothing to price (BE-D-03). AI generation is one call, priced by the single-call hold, so the door is not needed either. This is a deliberate non-reuse, not an omission.

New: `lessons` app (models, service, views, retrieval, export, generation), a department-library part (§8), a lesson prompt file and its version constant, a lesson estimate function, an optimistic-concurrency helper, a stored search vector, a DOCX reader (and DOCX writer if Q3 says yes), tag widening for department owners.

## 3. Where the code lives

- `lessons/` new app: `models.py`, `service.py` (the only writer), `access.py` (calls `departments.access`), `serializers.py` (explicit field tuples), `views.py`, `retrieval.py`, `export.py`, `generation.py`, `text_extract.py`, `search.py`, `wording.py`, `docs.py`.
- Library lives in `departments/` or a new `library/` app. I recommend a new `library/` app so F1's access module stays the single decision point and library code imports it (the F1 sweep guard `departments/tests_access_sweep.py` forbids other modules from reading `DepartmentMembership` directly).
- Feature flags: `LESSONS_ENABLED`, `DEPARTMENT_LIBRARY_ENABLED`, both default ON outside tests (owner rule of 2026-11-18), with the `DARK_UNTIL` pattern F1 used (404 when off).

## 4. Data model: Lesson

### 4.1 `lessons_lesson`
- `id` UUID. `title` (255). `content` JSON (ProseMirror document, same shape as `Assignment.raw_input`; nullable when the lesson is only an uploaded file). `content_text` text (plain projection, maintained on save; used by search and retrieval). `search_vector` (stored, GIN).
- `owner_type` TEACHER or DEPARTMENT; `teacher` FK (CASCADE) or `department` FK (**PROTECT**, so BE-F-12 cannot be broken by a delete); CHECK exactly one is set. No `session`, no `course`.
- `status` DRAFT or PUBLISHED; `source` UPLOAD or AI_GENERATED; `grade_level` (nullable text; see Q4); `ai_job` FK to `AIJob` (SET_NULL).
- File fields for the upload path: `file_key` (kept-files storage key, nullable), `file_name`, `file_size`, `file_sha256`, `file_type`. One lesson has at most one source file.
- Captured values (not FKs): `created_by_id`, `created_by_name`, `last_edited_by_id`, `last_edited_by_name`, `last_edited_at`. Authorship must survive a teacher leaving or an account deletion (F1 gap G-5, G-20).
- `version` integer (starts at 1, bumped on every content save). It is the concurrency token (§6) and the key the PDF cache uses.
- `copied_from_id`: **not stored.** BE-D-06 says "no residual reference to the source"; a nullable id with no FK would still be a residual reference. Attribution of a copy is carried as text in the audit event only (Q10).
- Indexes: `(teacher, status, last_edited_at desc)`, `(department, status, last_edited_at desc)`, GIN on `search_vector`.
- Migration: additive, new tables only; no data move; no change to any existing table except the tag widening (§5).

### 4.2 `LessonTag` (Subject and Unit only)
Link table, unique on (lesson, tag), CASCADE on both sides, as 03a §2.5. A service check rejects a LESSON-type tag (a database CHECK cannot see the joined row, so a test covers it).

### 4.3 `LessonVersion` (only if Q5 says yes)
Append-only rows: lesson, version number, title, content, editor id and captured name, timestamp. **Size limit (BE-D-07, sheet Q5):** a version row is written on publish and on an explicit draft save, never on every autosave (same editor within 10 minutes replaces the last draft row). Retention: every published version plus the last 50 drafts per lesson; older drafts are pruned in the same transaction as the write. Each row is capped at the lesson content limit (Q18, default 500 KB of text), so one lesson's history is bounded at about 50 drafts plus its published versions. Tests: the 51st draft prunes the oldest; an oversized content save is refused (413-style 400) before any row is written. Restore writes a new version; it never rewrites history. If Q5 says "later", the `version` counter and `last_edited_*` still ship (they are required by BE-D-08 and NFR-REL-08); only the history table and restore route wait.

## 5. Tags: what D/F2 need ("C2-lite") and what they leave to C3

1. `Tag.owner_type` gains DEPARTMENT; `Tag.department` FK, **PROTECT** (not CASCADE as 03a §2.3 says; F1 gap C-5: CASCADE would silently untag content when a department is deleted). The two CHECK constraints widen additively (`tags/models.py` docstring already describes this).
2. A department-owned lesson or library entry uses department-scoped tags (A3: Licensed teachers in a department share tags). Copying out of the department into a teacher's own space re-resolves each tag by `(type, normalized name)` with `resolve_in_scope`, creating a private one if absent (BE-C-06). Copying in does the reverse.
3. Not in D/F2: the LESSON tag type and `Tag.lesson` FK (C3), analytics by lesson (BE-C-07). D leaves the lesson delete path with one explicit hook ("is this lesson referenced by a tag?") that C3 fills.
4. `TAGS_ENABLED` already gates tags; lessons honour it the same way (no tag field when off).

## 6. Concurrency and last-edited attribution (NFR-REL-08, BE-D-08, BE-F-06)

- Update is a conditional write: `UPDATE ... SET ..., version = version + 1, last_edited_* = ... WHERE id = %s AND version = %s`. The client sends the version it loaded in `If-Match` (as a strong ETag). Zero rows updated means 412 with the current version and the editor's name and time (the research agent's pattern; verified against the MDN `If-Match` page). No locking. Last-edited attribution is written in the same statement, so it can never disagree with the content.
- A missing `If-Match` on update is refused (428) for lessons and library entries, so an old client cannot overwrite blindly (Q9 asks the owner for the wording that tells the teacher what happened).
- Tests: two threads edit from the same version; exactly one wins, the other gets 412; attribution equals the winner (QA-D-06). One planted bug here (§12).

## 7. Search and retrieval

### 7.1 Search (FR-D-10, FR-F-13)
- Filters: title text, Subject tag, Unit tag, status, last-edited date range, owner scope (mine / a department). Usable at 400 lessons per user.
- Text search: Postgres full text over a stored `search_vector` (title weighted above body), query by `websearch_to_tsquery` (accepts raw user input without syntax errors; verified in the Postgres docs), config `simple`, GIN index. No extension is needed. Typo tolerance (`pg_trgm`) would need `CREATE EXTENSION` on the Railway Postgres, which I have not verified; it is **not** in the plan unless the owner asks (Q8).
- Tenant filter first, always: the queryset is built from the caller's own lessons plus `member_department_ids(user)` before any text or tag filter runs. A search can never rank a row the caller may not read.
- Snippets are plain text cut to a fixed length, never raw highlighted HTML (the Postgres docs say `ts_headline` output is not XSS-safe).

### 7.2 Library search (F2) uses the same module on the library entry's own fields.

### 7.3 Retrieval interface (BE-D-05, FR-D-05, D-02, D-05)
- `lessons/retrieval.py`: `retrieve(scope, query=None, tags=None, limit=5) -> list[Snippet]`, where `scope` is an explicit object (`TeacherScope(user)` or `DepartmentScope(user, department)`) built by the caller from `departments.access`, never from request input or prompt text. A `Snippet` is `{lesson_id, title, tags, excerpt}`; the excerpt is cut to a fixed number of characters and the total across the result is capped. There is no call that returns whole lessons.
- General enough for a second corpus: the function takes a `Corpus` protocol (`search(scope, query, tags, limit)`); lessons are the first implementation (District Standards, D-02).
- Tests: the cap holds; a caller scoped to teacher A never gets teacher B's lesson or a department they are not live in; an AST guard fails if any module concatenates `content_text` across rows into a prompt (QA-CMP-05).
- E4 and H call it later. D builds and tests it; D does not wire either consumer.

## 8. F2: the Shared Assignment Library

### 8.1 The shape question (Q6): two options
- **A (spec working default, 03a §2.11):** make `Assignment.course` nullable and add a one-to-one `SharedLibraryEntry` that points at a course-less Assignment, with a CHECK that exactly one of course or library membership is set.
- **B (my recommendation): a content-bearing entry.** `library_entry` holds its own copy of the assignment fields (title, instructions, `raw_input`, `questions` incl. rubric, total points, assignment type, tags through a `LibraryEntryTag` link) and nothing from grading.
- Why B: under A every existing place that reads `assignment.course` (serializers, grading, AI, PDF, analytics, 10,000+ tests) can meet a course-less assignment and crash or leak; the course-scoped access rule that protects assignments today (`teacher_can_reach_course`) has no answer for a row with no course. Under B, library rows are invisible to every existing queryset by construction, which matters most for the P0 rule (BE-F-10). Cost of B: a field list kept in two places. I remove that cost by moving the copyable field list to one shared constant used by `assignments/copy.py` and the library (§8.4). Cost of A: touching the Assignment table, its constraint `(course, title, raw_input_hash)` and a CHECK, in the most-used table in the product.
- BE-F-08 and 03a both allow either; 03a says "must verify" and left it to the Feature Lead/founder.

### 8.2 `library_entry` (under B)
`department` FK PROTECT; the assignment fields above; `added_by_id/_name`, `added_at`; `last_edited_by_id/_name/_at`; `version` (same concurrency token); no teacher FK, no course FK, no student data of any kind. Unique per (department, title, content hash) like the assignment rule. Admin-authoring rule (BE-F-08, D-09): `library.admin_may_author` is **data**: one column on `Department` (default off) read by `can_author_library(user, department)`. Relaxing it later is a data change.

### 8.3 Operations (all zero-credit, each inside `zero_credit_scope`)
- Add to library (teacher's own assignment, or new): requires live membership and `can_edit`; copies the whitelisted fields; tags re-resolved in the department scope; audit `LIBRARY_ADD`.
- Edit entry: conditional write (§6); `can_edit` checked inside the same transaction with the membership row locked (F1's `can_member_edit(..., lock=True)`); audit `LIBRARY_EDIT` with before/after of changed fields.
- Copy out to a course: requires live membership (read is enough; a restricted member may copy, FR-F-07 "restricted members retain read" and BE-G-04 lists copy as read-side) and a course the caller can reach; creates an Assignment in DRAFT with no due date (as E2 copy does), tags re-resolved to the teacher; audit `LIBRARY_COPY` direction OUT.
- Copy in from an own assignment, and bulk copy: per-item results, `BULK_LIMIT` 50, one failure never stops the rest (same semantics as E2 bulk copy).
- Delete entry: `LIBRARY_DELETE` is **missing from the audit enum today**; this plan adds it (a spec gap: BE-F-06/F-11 never say who may delete). Q11.
- Independence in both directions (BE-G-06): the copy shares nothing with the entry; tests edit each side and compare.

### 8.4 One field list
`assignments/copy.py` copies title, instructions, `raw_input`+hash, `total_points`, `question_count`, `assignment_type`, `questions` (deep), `self_assessment`, `custom_ai_prompt`, `ai_generated`, `relative_weight`, category match. For the library: category and `relative_weight` are course notions and are **not** carried into the library; they are re-matched on copy out the way E2 matches categories by name. The shared constant lists the fields that are content; the course-only ones stay in `assignments/copy.py`.

## 9. Authorization and tenancy matrix

One rule, one place: every read or write path goes through `departments.access` (and for personal lessons, `request.user`). A new sweep guard `lessons/tests_access_sweep.py` fails if any module outside the access modules filters on `department` or imports `DepartmentMembership`.

Who can do what (a row exists only if the role can reach the resource at all; a caller who cannot see the object gets 404 with the one uniform body, so existence is not disclosed; a live member who CAN see the object but is restricted (`can_edit` false) gets **403 with reason code `DEPARTMENT_EDIT_RESTRICTED`** on a write, while reads still succeed (BE-F-07, FR-F-07). This is F1's ruled status rule (visible but forbidden is 403, invisible is 404), and F1 reserved that code for D/F2; it is added to `AutoGrader/reason_codes.py` here. A write from a non-member, an Individual Teacher or another school stays 404, never 403):
- **Own lessons (owner_type TEACHER):** the owning teacher, any teacher type (individual or licensed). Nobody else. Not a school admin, not a department colleague, not super admin through the API.
- **Department lessons:** live members (read; add/edit only with `can_edit`); the school admin of that school (read, add, edit; the admin has no flag). Individual teachers, other departments, other schools, students: 404.
- **Library entries:** live members read and copy; add/edit with `can_edit`. School admin (Q12 A, the one rule used in this plan and on the sheet): read, remove, and add only when `can_author_library` is on (off by default, BE-F-08, D-09); **no edit and no copy-out** (an admin has no courses). Q12 B would also allow edit.
- **Students:** no route. Student tokens get 403 on the role check before any lookup (same as F1 teacher-on-admin-route).
- **Lapsed/removed teacher:** loses department lessons and library at once (F1 liveness; no new rule), keeps their own lessons.

### P0 adversarial list (each is a test; written against the API and the serializer)
1. Teacher A requests teacher B's personal lesson by id: 404, byte-identical to a nonexistent id.
2. A department member requests a colleague's *personal* lesson (shared department): 404 (BE-F-10).
3. Member of department X requests department Y's lesson, same school: 404.
4. Member of a department in another school: 404.
5. School admin of school 1 requests a department lesson in school 2: 404.
6. School admin requests a teacher's personal lesson (same school): 404.
7. Individual teacher calls every department and library route: 404/empty per route rule (list = 200 empty for BE-G-07, detail = 404).
8. Student token on every new route: 403.
9. Restricted member (`can_edit` false) POSTs, PUTs, PATCHes, DELETEs lesson and library entries directly: **403 `DEPARTMENT_EDIT_RESTRICTED`**, read still 200 (BE-F-07, FR-F-07); the same write by a non-member is 404, and the two bodies differ only as F1's rule says.
10. Member removed mid-request (race): the write is refused or fully applied under the locked membership row, never half (F1 T20 pattern).
11. Teacher removed from the school then re-added: no revived access (F1 revival rule), department lessons they edited keep their name text only.
12. Search and the retrieval interface called with another teacher's tag id, department id or lesson id in the query: the results never include a row outside scope; the department id is checked against `member_department_ids`, not trusted.
13. Tag leak: a department tag name must not appear to a non-member (autocomplete is scoped).
14. Copy-out from a library entry the caller can no longer read (membership ended) fails as not found; copy-in into a course the caller cannot reach (E2 `reachable_destination`) fails as not found.
15. Copy never carries student data: a library entry or lesson built from an assignment that has submissions, grades, feedback produces a copy with none; canary strings in the source's submissions never appear in the entry, its PDF, its search vector.
16. Serializers: every serializer is an explicit field tuple; canary test with a teacher who has courses, students, grades and a wallet: none of those strings appear in any lesson or library response (BE-F-10 five items).
17. PDF export: a member exports a department lesson; a non-member's request for the same id is 404 and no render starts.
18. Idempotent and concurrent copy: two simultaneous copy-outs make two assignments or one, as documented; never a half row.
19. Admin creates a library entry while `can_author_library` is off: denied (403 with the admin-library reason code, since the admin can see the library); an admin edit or copy-out is denied the same way (Q12 A); flipping the data value turns it on without a code change (test flips it).
20. Department delete: lessons and entries go to "move" or "delete" only on the explicit choice; a delete with neither choice refuses (F1 rule); the registry counts equal the real rows.
21. The membership-invariance differential D0 is extended: every new readable route is in `PINNED_READ_ROUTES`; adding a user to a department changes nothing in a non-member's responses.
22. Cache: department-scoped payloads are keyed with `cachegen:dpt`; a removed member does not see a cached department list (F1 cache test pattern).
23. Audit: no lesson body, no file name with a student's name, no tag text beyond ids in any event (metadata allow-lists extended and guarded).
24. Uploaded file: the client can never name a storage key; if the owner chooses to keep originals (Q2 C), the key is server-chosen and bytes go through the server after the access check, never a signed URL.
25. AI generation: the prompt never contains another user's lesson text or any roster data; the model call for a department lesson bills the *calling* teacher, never the department or a colleague.
26. **Copy-in of someone else's assignment:** a member adds assignment Z (a colleague's, or another school's) to the library: 404. The source must pass `teacher_course_access_q`.
27. **Ownership through the body:** create or update a lesson or entry with another `department_id`, or PATCH `owner_type`: 404 on create, read-only on update.
28. **Move target in another school:** department delete with "move" to a department of another school: refused.
29. **A teacher left off a replacement license** (membership row kept): 404 or empty on every lesson and library route; the check is `live_teachers`, not "a row exists".
30. **A queued AI task whose caller loses access** (membership ends before it runs): the task re-checks at run time, gives up and charges nothing.
31. **Version history of a department lesson read by a former member:** 404; students never see a lesson tag on an assignment.

## 10. Membership changes, deletion, content survival (BE-F-12)

- D registers `ContentKind("lessons", count, move, delete)` and F2 registers `ContentKind("library_entries", ...)` and department tags with F1's registry. "Move" re-points `department` to a department of the same school; "delete" removes rows and, if originals are kept (Q2 C), deletes the stored file after the transaction commits (the same on-commit delete pattern the upload quote uses).
- A teacher removed from a department or the school: their department-owned lessons and entries stay (owned by the department, not the person). Their name stays on the "last edited" line as captured text. Their *personal* lessons stay with their account.
- A teacher who leaves the school keeps personal lessons. Personal lessons of a deleted account follow the account-deletion procedure (§12.4).

## 11. AI generation (BE-D-03, BE-B-03/04/09, BE-I-04)

- Route: POST create-with-AI. Input: topic, grade level (Q4), optional objectives, optional own lesson as reference (retrieval interface, same caller scope). Output: a Lesson in DRAFT with `source = AI_GENERATED`, `ai_job` set.
- **The single-call hold is safe only if generation is exactly one provider call** (BE-B-03/04/07, BE-B-09). The hold is sized for one call's maximum cost (prompt estimate plus a fixed output cap), so the balance cannot go below zero (BE-B-07) only if no second call can happen under it. Assignment generation does not meet this: it makes up to 3 attempts with several tool rounds, each taking its own hold (`billing/holds.py:1283-1300`). Lesson generation is therefore built as **one call: no retry loop, no tool rounds, no fallback model call inside the job.** A malformed or short answer fails the job; the teacher starts a new request, which gets a new estimate and a new hold. How the plan makes sure: (a) `lessons/generation.py` has one call site of the metered path and no loop around it, enforced by an AST guard test; (b) a fake provider counts calls and the test asserts exactly 1 call and exactly 1 hold for a good answer, a malformed answer and a provider error; (c) the output is capped by `max_tokens` so the estimate is an upper bound and actual cost never exceeds the hold; (d) if a future change needs retries or tools, they must fold into one `metered_unit` (BE-B-09) and the guard test is changed on purpose. Whether a failed call is charged is sheet Q13.
- Flow (no new billing mechanism): estimate with a new `lesson_generation_estimate` (pattern of `call_estimates.py`, one call, token estimate from the prompt plus a fixed output allowance); refuse with the existing 402 `insufficient_credits` when the estimate does not fit (advisory per A8: shown, but the existing door behaviour is kept); open the single-call hold (`begin_single_call` with `AIJobType.LESSON_GENERATION`); call the central metered path; settle or abandon. Actual cost is exposed on the response (BE-B-09). A failed call releases the hold and creates no lesson.
- The prompt lives in a new `ai_processor/prompts_archive/LESSON_GENERATION_PROMPT_1.txt` with a version constant recorded on the call record (BE-I-04; Backend Requirements section 5.4: no model named in the prompt). No existing prompt changes, so the golden recordings of assignment rendering are not affected (checked: a new file; I will still run the ai_processor golden tests once).
- Lesson text sent to a model (retrieval, grounding) is marked as data, never instructions, and only a bounded subset goes in (BE-I-07 principle applied to teacher content). The response carries the estimate, a sufficiency verdict and the projected balance (BE-B-03/04/09).
- Returned text is converted to the ProseMirror shape with the existing converter (`assignments/prosemirror_converter.py`) and sanitized before storage.
- Runs inside the request when fast, or as a Celery task like assignment generation does today. **Must verify at build**: how long one lesson generation takes on the primary model; if over the web timeout it must be a task with a status poll. Budgeted as a task (§13).

## 12. Cross-cutting items every new surface needs (each is a known guard in this repo)

1. Reason codes (shared contract, BE-A-06): new `LESSON_*` / `LIBRARY_*` codes in `AutoGrader/reason_codes.py` and the reason-code test.
2. Audit: allow-lists and target labels (`_TARGET_LABEL` is enforced by a test; labels need owner approval, W-items), `audit/tests_route_coverage.py` (a write leaves exactly one event), `LIBRARY_DELETE` and `LESSON_COPY` added.
3. Student data map: new models classified `NOT_A_STUDENT` in `students/student_data_map.py` with a test that the model has no student link.
4. Account deletion and data export: lesson text is user content of the teacher; the deletion/export procedures list it.
5. Swagger text (`docs.py`), `departments/tests_swagger.py` pattern.
6. Migration numbering and the "expand only" rule (MIGRATIONS.md); no destructive step.
7. Zero-credit registrations: `lesson.create_upload`, `lesson.edit`, `lesson.copy`, `lesson.export`, `library.add`, `library.edit`, `library.copy_out`, `library.bulk_copy`; each test uses `assert_operation_is_zero_credit`. (AI generation is the only paid operation.)
8. Migrations: `tags` 0002 (department owner, C2-lite) is owned here; C3 rebases on it. `audit` 0005 for the new enum values (`LESSON_COPY`, `LESSON_EXPORT`, `LIBRARY_DELETE`, `DEPARTMENT_EDIT_RESTRICTED`); the later of two branches renumbers.
9. Redis/cache: no new cache in D. Department lists reuse `cachegen:dpt`; membership and `can_edit` changes already bump it.

## 13. Phased delivery and estimate (draft 2; lean rules: tests first, no declaration commits, STOP only for bugs/failing tests/design, at most 3 planted bugs, staging merged once, under about 12 commits per slice)

Each phase can ship on its own. Each carries the matrix rows for its own surfaces and extends the D0 differential, so security work does not trail behind the features.

**Phase 1: Epic D core, personal lessons (about 14 days).** Needs nothing from F2.
- S1 Lesson core (3): models, migration, service, CRUD for personal lessons, Subject/Unit tags (teacher-owned), audit, reason codes, concurrency (§6: version, If-Match, 412/428), `LESSONS_ENABLED`, matrix fixture, schema tests (no session/course column).
- S2 Upload (1.5): PDF and DOCX text extraction (PyMuPDF; new python-docx dependency, size and zip-bomb checks), no original kept (Q2 A), scans refused (Q2 A), zero-credit test.
- S3 Search and retrieval (2): filters, text search per Q8, retrieval interface with a Corpus protocol, bounded snippets, the AST guard (no prompt concatenates `content_text` across rows).
- S4 AI generation (3.5): prompt file and version constant, estimate with sufficiency verdict and projected balance, one job and one hold with retries folded in, failure charges nothing (Q13 A), task with status poll, text marked as data in the prompt, one real-model evidence run (under about 0.30 USD).
- S5 PDF export (2): in the web process only (Q17 A), cache-first, 503 plus Retry-After when busy, HTML from the sanitized ProseMirror, DOCX writer +1.5 only if Q3 B.
- Matrix and docs for Phase 1 (2): the P0 rows 1, 7-8, 12, 15-17, 21-25, 29-31 (below), swagger text.
- S9 Version history (+2, if Q5 A): last slice of Phase 1; published versions kept plus the last 50 drafts.

**Phase 2: department lessons (about 6 days).** Needs F1 (on staging) and Phase 1.
- S6 Department branch (2.5): `owner_type` DEPARTMENT, `can_edit` enforcement, admin create, draft visibility (Q16), registry kind (count, move to same-school department, delete), last-edited attribution under concurrency.
- Tag widening, "C2-lite" (1.5): `Tag.department` PROTECT, tags 0002; C3 rebases on it (§12).
- Matrix and docs for Phase 2 (2): rows 2-6, 9-11, 13-14, 18-20, 22, 27-28.

**Phase 3: F2 shared assignment library (about 6.5 days).** Needs Phase 2's registry and tag widening; its own table (Q6 B). Can overlap Phase 2 with a second engineer after S1.
- S7 Library (4): entry model, add/edit/copy-out/copy-in/bulk (BULK_LIMIT 50), shared field list with `assignments/copy.py`, source-reach check on copy-in (row 26), registry kind, `LIBRARY_DELETE`, admin-authoring data value, `LESSON_COPY`/export audit events.
- Matrix and docs for Phase 3 (2.5): rows 14, 19, 26, plus the differential and canaries, three planted bugs.

**Total: 26.5 days for the three phases; 28.5 with version history (Q5 A, the recommended answer); +1.5 for Word export (Q3 B); at most 30.** Draft 1 said 23. The increase is the split overhead (about 1.5), PDF in the web process (0.5), the Fixer's extra matrix rows and an explicit docs day per phase (about 3), retention rules (0.25) and counting the tag widening on its own line. The Fixer's 34 also includes LESSON-type tags and the in-use delete rule, which belong to C3 and are not built here, and DOCX.

**Planted bugs (at most 3, only for risky logic):** (1) the department filter dropped from the search queryset; (2) `can_edit` checked outside the locked membership; (3) the copy-out keeps a submission-derived field. Each plant has a named test that must fail.

## 14. Differences between the Backend Requirements and the architecture docs (the PDF binds)
- 03a puts `Department` and `DepartmentMembership` in `classrooms`; the code has them in `departments` (F1 decision). Doc fix only.
- 03a `Tag.department` is CASCADE; BE-F-12 intent needs PROTECT (§5.1).
- 03a §2.11 assumes a nullable `Assignment.course` (§8.1; recommend otherwise).
- 03a and 05 say "two flags" (`can_edit_lessons`, `can_edit_library`); F1 built ONE flag by owner decision (F1 Q2). D/F2 use the one flag.
- 05 working default defers DOCX and version history; BE-D-07 is "should" and BE-D-09 is a requirement. They stay as slices with owner answers (Q3, Q5).
- BE-D-03 "grade-level setting": nothing in code (finding 2).
- BE-A-01 lists "lesson create/update/delete" but not lesson copy or export; I add `LESSON_COPY` and an export event.

## 15. Research (what I relied on, and fit)
All sources below were opened by the research agent unless marked "not verified". Each is a pattern, not a requirement.
- Reuse in Google Classroom and Canvas Commons creates an independent copy that drops students, due dates and linked banks (help pages; snippets only, not verified in full). Fit: BE-D-06 and BE-G-06 already say the same; I keep a strict field whitelist for the copy so nothing else can come across.
- Postgres full text: `websearch_to_tsquery` takes raw input safely; weights rank title above body; `ts_headline` is not XSS-safe (Postgres docs, opened). Fit: §7.1. `pg_trgm` is optional and not planned (docs opened; hosting availability not verified).
- PDF: WeasyPrint's own docs warn it fetches remote and local resources (opened). The repo already runs a hardened Chromium renderer for assignment PDFs, so lessons reuse it rather than add a second renderer. DOCX: no independent fidelity benchmark; python-docx builds documents but does not convert HTML (not verified in depth). Fit: Q3.
- Versions and concurrency: `If-Match` returns 412 on a changed resource (MDN, opened); restore as a new version is the Confluence model (snippet; not verified in depth). Fit: §6 and §4.3.
- K-12 privacy: the main risk is teachers pasting student data into tools (secondary sources: Edutopia, Chalkbeat; not regulator text, not verified). Fit: lessons have no student fields, a notice at upload and generation (W-item), and a copy whitelist.
- Not verified: how MagicSchool, Planbook, and Notion/Confluence team spaces handle copy and attribution.

## 16. Risks
1. The tenancy matrix is the long pole; if a path is missed it is a P0. Mitigation: sweep guard, differential, canaries.
2. Chromium renderer capacity (and not runnable on the gevent worker, finding 11): lesson PDFs share the assignment renderer's limits; a burst of exports can return "busy". Mitigation: the existing `ensure_capacity` refusal, wording W-item.
3. DOCX upload reader is a new third-party parser on user files: size limit and a time/zip-bomb check required (Q2 asks whether DOCX upload is wanted).
4. AI lesson quality is not testable by golden recordings; the evidence is a real-model run and a structure check (title, sections, grade level present), not a quality score.
5. Cloudinary Free plan 10 MB limit applies to lesson files (configurable by env after the plan upgrade).
6. Shared library edits by several teachers will produce conflicts; the 412 flow needs the front end to implement the "reload or save as copy" choice (a front-end dependency to flag to the SM).
