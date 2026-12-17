# Word (.docx) uploads for assignments and answers: plan

Plan only (owner, 2026-12-17). Nothing is built until the owner signs this off.
Branch `task/word-uploads`, off beta 58101ecc7.

## 1. What the owner ruled

- **1A.** Each .docx is converted to a PDF on our own servers with LibreOffice headless. The PDF then goes through today's PDF pipeline unchanged, so layout, tables, equations and pictures are kept.
- **2A.** All three entry points get it: the teacher's assignment upload, the teacher's upload of student answers, and the student's self-upload.
- **3A.** Only .docx is added. .doc, .docm, .dotx, .rtf, .odt and the rest keep today's refusal.
- **4.** `ACCEPTED_FILE_TYPES` becomes `"PDF, Word (.docx), JPEG, PNG, GIF, WebP"` (`AutoGrader/reason_codes.py:67`). The remediation sentence stays the same. No other new wording without the owner (see Q3).

## 2. What happens today

- **The type check.** Every assignment and answer route decides the type from the client's `content_type`. The check is in one place: `AssignmentProcessingService.prepare_ai_content` (`assignments/services.py:672`, with `IMAGE_FORMATS`/`PDF_FORMAT` at :610-611).
  - Images are then checked by their bytes (Pillow, `_compress_uploaded_image` :614).
  - PDFs are checked by PyMuPDF inside `PDFService.extract` (`ai_processor/services.py:6682`). That function also renders every page to a JPEG (pdf2image/poppler, chunks of 50, at most 300 pages via `MAX_PAGE_COUNT` :6656).
- **Grading** works on those extracted page images. No original file is kept on the submission.
- **Lesson uploads** already accept .docx, decided by the bytes (`lessons/text_extract.py:extract_lesson` :95). That path keeps text only (mammoth) and is not touched here, but its zip checks are reused (§6).

### 2.1 Every door that checks the type, the size or the file

| # | Route / door | Where | What it checks today | Change |
|---|---|---|---|---|
| 1 | Teacher assignment upload, sync | `AssignmentViewSet.upload_assignment` `assignments/views.py:1000` → `upload_assignment_file` `assignments/file_uploads.py:90` → `prepare_ai_content` (:121) | size (:1061), type, PDF/image bytes; runs in the web request | converts in the request (one file) |
| 2 | Teacher assignment upload, async | `upload_assignment_async` `assignments/views.py:1170`; task `upload_assignment_async` `assignments/tasks.py:1628` | request cap (:466), door estimate `parked_files` (:1199), size (:1242); the type is refused **in the task** | door: page figure only (§4.2); task: converts |
| 3 | Teacher upload of student answers (batch) | `StudentSubmissionViewSet.batch_upload` `students/views.py:1594`; task `upload_answers_engine_async` `assignments/tasks.py:1253` | cap (:317/:323), `parked_files` (:1610), size (:1654); the type is refused in the task | same as #2 |
| 4 | Student self-upload, sync | `upload_answers` `students/views.py:635` | size (:656), `prepare_ai_content` (:674) → a direct 415; non-file sentence (:650) | converts in the request (one file) |
| 5 | Student self-upload, async | `upload_answers_async` `students/views.py:741` | size (:762), `upload_refusal_if_unaffordable` (:785); the type is refused in the task; non-file sentence (:756) | as #2 |
| 6 | Door estimate | `assignments/upload_door.py:_estimate_for` :100 (calls `prepare_ai_content`), `upload_refusal_if_unaffordable` :128, `parked_files` :176, `plan_parking`, `DoorHold` :316 | renders the PDF in the web request to count pages | Word files take a page figure from the file, without converting (§4.2) |
| 7 | Upload quote / estimate | `students/upload_quote_service.py`: `ALLOWED_TYPES` :57, `_refusal_of` :131, `_prepare` ~:162, `_store_one` :334; measure `students/upload_quote_measure.py:_work` :240 (→ `prepare_ai_content` :261); confirm `students/upload_quote_confirm.py:82-87`; routes `students/upload_quote_views.py` (`CappedUpload` :181) | type from `content_type` at create; pages counted in the `quote_measure` worker task | `_refusal_of` decides Word by the bytes; the measure task converts, so the quote's pages are exact |
| 8 | Kept (parked) uploads | `students/kept_uploads.py`: `DoorFile` :69, `attach` :94, `open_upload` :149; `students/kept_files.py:store` :126 (Cloudinary raw, private) | stores the original bytes and `content_type` | none: the original .docx is kept (§4.3) |
| 9 | "Late" door = retry from a kept file | `students/item_retry.py`: `_kept_estimate` :365 (→ `_estimate_for`), `_relaunch_upload` :395 | estimate on the kept bytes | page figure as #6; the task converts again |
| 10 | Request cap | `AutoGrader/uploads.py:refuse_oversized_upload_request` :131, `UploadRequestCapMixin` :161 (`UPLOAD_REQUEST_MAX_MB=500`) | Content-Length | none |
| 11 | Per-file size | `AutoGrader/uploads.py:validate_upload_size` :107 (`MAX_UPLOAD_FILE_SIZE_MB=10`, the Cloudinary Free raw limit) | bytes of the upload | none: the 10 MB applies to the .docx as uploaded |

There is no separate "late upload" route. In this code "late door" means the kept-file retry (#9). The answer and assignment tasks read the file back through `open_upload` with its stored `content_type`, so a Word file reaches the task still marked as Word.

## 3. The design in one paragraph

- **One new module:** `AutoGrader/word_files.py`.
  - `is_word_file(name, content_type, data)` decides by the bytes.
  - `check_word_file(name, data)` runs the zip-bomb, encryption, macro and external-link checks.
  - `word_page_figure(data)` reads the page count from the file.
  - `convert_word_to_pdf(name, data) -> bytes` calls the converter backend.
- **Where it plugs in:** `prepare_ai_content` gains one branch before today's type check. For a Word file it checks, converts, wraps the PDF bytes as an in-memory file with `content_type="application/pdf"` (keeping the original file name for messages), and hands that to the unchanged PDF branch (`PDFService.extract`).
- **What doesn't change:** after the branch everything is today's code: page cap, empty PDF, rendering, prompts, charging. The upload quote's `_refusal_of` and the door estimate use `is_word_file`/`word_page_figure`, so they never convert in a web request on the batch routes.

## 4. Where the conversion runs

### 4.1 The converter: a separate service (recommended, Q1)

LibreOffice runs **outside the web and worker containers**, in a pinned **Gotenberg** container on Railway's private network. Our code makes one HTTP call per file (`POST /forms/libreoffice/convert`, through `requests`, which gevent already patches in the worker).

Why not inside our image:

- **The stock package is not safe.** Debian bookworm's LibreOffice (7.4.7-1+deb12u14) still has open 2026 CVEs on the Debian tracker. Several are importer memory bugs and macro/link bypasses, exactly the class that matters for untrusted student files. Bookworm moved to LTS in June 2026. Only trixie-security (26.8.3.x) or an upstream 26.8.x build is current. Details are in §8.
- **Same-user reach.** A converter running as `appuser` in our containers could, if exploited, read `/proc/<gunicorn pid>/environ`: same user, so it gets every secret (DB URL, Stripe, Cloudinary). Clearing the subprocess's environment does not stop that. A separate container holds no secrets at all.
- **Size and memory.** One conversion peaks at about 210 MB RSS (measured, §9). The web runs 9 gthread workers × 4 threads, and the worker runs gevent with concurrency 200. Uncapped, a batch of Word files could take a container's memory. Gotenberg has its own queue (`--libreoffice-max-queue-size`), restarts LibreOffice after N conversions, and has an API timeout.
- **The image stays the same.** No image size increase and no cold-start change for web/worker. Gotenberg is a plain container behind an HTTP API, so it is not tied to Railway (BE D-06).

Settings (env, never logged):

- `WORD_CONVERTER_URL`: private network address.
- `WORD_CONVERTER_USERNAME` / `WORD_CONVERTER_PASSWORD`: Gotenberg basic auth.
- `WORD_CONVERTER_TIMEOUT_SECONDS`: default 90, below gunicorn's `--timeout 100` for the two sync routes.
- `WORD_UPLOADS_ENABLED`: default **True** (Q4).

Gotenberg flags to set and verify against the pinned version's docs at build:

- basic auth on
- Chromium routes off
- webhook off
- `--api-timeout=90s`
- `--libreoffice-restart-after` 10
- `--libreoffice-max-queue-size` 10
- the untrusted-linked-content block (added in 8.34)
- no public domain

Pin by image digest. The build checks the bundled `soffice --version` is ≥ 26.8.2, or the current fixed line.

**For local dev and tests,** a second backend, `local`, runs `soffice` as a subprocess (§6.3). CI mocks the backend; one integration test uses real `soffice` when it is installed and skips otherwise.

### 4.2 Web vs worker, and order against the quote and hold

| Route | Where the conversion runs | Before/after the hold |
|---|---|---|
| Async teacher assignment, teacher batch answers, async student (#2, #3, #5) | **worker**, inside the existing task, before the first AI call | **after** the hold. The door holds on a page figure read from the file (below). The task converts, the PDF pipeline counts the real pages, and the charge is on the real pages (BE-B-09). |
| Upload quote (#7) | **worker** (`quote_measure` task) | **before**: the quote's page count comes from the converted PDF, so the quote is exact (BE-B-03). Confirm then holds on it. |
| Kept-file retry (#9) | worker, in the relaunched task | after its hold, as above |
| Sync teacher assignment, sync student (#1, #4) | **web request**, one file | these routes have no hold today; unchanged |

**The door's page figure for a Word file.** Word writes the page count into `docProps/app.xml` (`<Pages>`) when it saves.

- `word_page_figure` reads it with the hardened lxml parser `lessons/text_extract.py` already uses (no entities, no network, no DTD), capped at 300.
- `_estimate_for` turns it into the same per-page figure a PDF of that many pages gets.
- When the figure is missing or nonsense (some Google Docs and LibreOffice exports), the estimate is `None`. That is today's existing "the door cannot say; the task decides" path (`plan_parking` leaves it to the task).
- The figure is advisory (assumption A8). The real figure is the converted PDF's, charged in the task.
- Why not convert at the door: 4–8 s per file inside a web request, times a batch of up to 30 files, would pass gunicorn's 100 s timeout.

### 4.3 Cloudinary: the original only (recommended, Q2)

- The kept file is the original .docx, as uploaded. One source of truth, no doubled storage, and every file fits the 10 MB Free-plan raw limit already checked.
- A retry or confirm converts again: about 5 s, and no AI cost.
- The converted PDF lives only in the task's memory and temp dir, and is deleted with it.

## 5. Safety (untrusted files)

The checks, in order. All of them run before any byte reaches LibreOffice.

1. **By the bytes, not the name.**
   - The file is Word when it starts with `PK\x03\x04`, opens as a zip, has `word/document.xml`, and `[Content_Types].xml` declares the main part as `...wordprocessingml.document.main+xml`.
   - `.docm` (`macroEnabled`), `.dotx` (`template`), any `word/vbaProject.bin`, an old `.doc` (OLE, `D0 CF 11 E0` with a non-.docx name) and anything else → `FILE_TYPE_UNSUPPORTED` (3A).
   - **Measured:** a junk file renamed `.docx` **converts successfully** to a 1-page PDF when LibreOffice is left to guess (it imports it as plain text). So this check is required, not optional. The converter is also forced to the Word filter (`--infilter="MS Word 2007 XML"` locally; Gotenberg's equivalent). With it, junk and a PDF renamed `.docx` are both refused (§9).
2. **Zip bomb.**
   - Reuse `lessons/text_extract.py`'s limits: `MAX_ZIP_ENTRIES = 5000`, `MAX_UNZIPPED_BYTES = 100 MB`. They are checked from the zip directory before anything is unpacked.
   - Also refuse a single entry over 25:1 compression above 1 MB unzipped.
   - These move into `AutoGrader/word_files.py`, with `lessons/text_extract.py` importing them so there is one copy. Lesson behavior is unchanged and pinned by `lessons/tests_text_extract.py`.
   - Result: `FILE_UNREADABLE`.
3. **Password-protected.** A protected .docx is an OLE container, not a zip. OLE bytes with a `.docx` name or the docx MIME → `FILE_UNREADABLE`, as ruled. A corrupt or truncated zip → `FILE_UNREADABLE`.
4. **Macros.** A .docx cannot carry macros, and any `vbaProject.bin` is refused in step 1. LibreOffice in Gotenberg runs with macros disabled. The local backend's profile also sets `MacroSecurityLevel=3` and `DisableMacrosExecution=true`.
5. **No network, no external links or OLE fetch.**
   - Railway cannot block a service's outbound traffic. So the app rewrites the file before sending it: every `Relationship` with `TargetMode="External"` in `word/_rels/*.rels` gets an empty local target. That covers linked images, `attachedTemplate`, `subDocument`, `altChunk`, linked OLE and hyperlinks. `w:fldSimple`/`INCLUDEPICTURE`/`INCLUDETEXT` fields are left as their cached result.
   - The rewrite uses the hardened parser and writes a new zip in memory. It is checked by a unit test and by a plant.
   - Gotenberg's untrusted-link block (8.34+) is the second layer.
   - The local backend's profile also points the proxy at `127.0.0.1:9` and sets link updates to never.
6. **Sandbox.**
   - **Gotenberg:** its own container, non-root, no secrets in its env, no public domain, basic auth.
   - **Local backend:** a `tempfile.TemporaryDirectory()` (0700) for input, output and a fresh `-env:UserInstallation` profile copied from a hardened template. The environment is reduced to `PATH`, `HOME=<tmp>` and `LANG`. `start_new_session=True`, `--headless --norestore --nolockcheck --nodefault --nologo`.
7. **Kill on timeout.** Gotenberg: `--api-timeout` plus our HTTP timeout. Local: `subprocess.run(timeout=...)`; on expiry `os.killpg(SIGKILL)` on the whole session, and the temp dir is removed in `finally`. Result: `FILE_UNREADABLE` (the file could not be opened in time).
8. **The output is checked.** It must start with `%PDF-`. It then goes through `PDFService.extract`, which checks it opens, has pages, and has no more than 300 of them.
9. **Logs (BE-A-04).** The new code logs no file name, no text, and no part of the file. It logs only size, duration, outcome code and the correlation id.
   - **Gap found:** today's `_estimate_for` logs `uploaded_file.name` (`assignments/upload_door.py`, "Upload door could not estimate %s"). A student's file name can be their name.
   - I propose dropping the name from that line in the same change. It is a log line, not user wording.

## 6. Errors: existing coded refusals only

| Case | Code (existing) | HTTP | Taxonomy (BE-A-05) |
|---|---|---|---|
| .doc, .docm, .dotx, renamed non-Word, anything else | `FILE_TYPE_UNSUPPORTED`, `accepted_types` now lists Word | 415 | user |
| zip bomb, corrupt zip, password-protected, LibreOffice can't load it, timeout, output not a PDF | `FILE_UNREADABLE` | 422 | user |
| over 10 MB as uploaded | `FILE_TOO_LARGE` (bytes) | 413 | user |
| over 300 pages after conversion | `FILE_TOO_LARGE` (pages), today's PDF mapping | 413 | user |
| empty document (no text, no pictures), so a blank 1-page PDF | `SUBMISSION_EMPTY` for answers / `FILE_UNREADABLE` for an assignment, as an empty PDF today | as today | user |
| converter unreachable or 5xx | **not** the user's fault: raised as today's transient infrastructure error, so the task's existing retry policy applies (`assignments/tests_upload_task_retry_policy.py`); a sync route answers with today's system failure | as today | system |

No new reason code (BE-A-06 shared contract). The only catalogue change is the `accepted_types` default (ruling 4), which the frontend gets in the note. `detected_type` stays today's `_declared_type`, so `INTRO.doc` reads "INTRO.doc is a doc file, which isn't supported. Accepted types: PDF, Word (.docx), JPEG, PNG, GIF, WebP."

## 7. Billing

- **Conversion is not an AI call. It is zero-credit** (BE 5.3, BE-B-01): no metering, no ledger row.
- **The AI charge is today's** for a PDF of the same pages, taken in the task in `billing.holds.metered_unit`. The actual cost is exposed as today (BE-B-09).
- **A failed conversion makes no AI call**, so nothing is charged and the item's hold is released by today's failed-item refund. This matches the failed-tries-uncharged rule (`generate-empty-refusal`, `uncharged-failed-calls`). Tested on both the answer and assignment tasks: no `CreditUsageLog` row, hold released.
- **A converter outage** retries in the task. If it fails for good, it is a failed item: uncharged, hold released.
- **Permissions:** no permission class changes. The billing label still runs because the hold/refund path is under test.

## 8. Research

**How others handle Word submissions**

- **Gradescope:** templated Exam/Homework submissions take only PDF or images. Students convert Word themselves; .docx is not accepted there.
- **Google Classroom:** any file can be attached and it is kept as the original. Turning it into a Google Doc is optional and can shift tables and fonts.
- **Canvas (DocViewer):** converts DOC/DOCX/RTF etc. on the server for preview and annotation. Limits: 100 MB / 999 pages.
- **Moodle "Annotate PDF":** converts .docx to PDF with unoconv, i.e. LibreOffice. It recommends a long-running converter service.
- **Takeaway:** the LMS convention is server-side LibreOffice-class conversion. Our ruling matches Canvas/Moodle, with a pinned, isolated converter.

**LibreOffice security**

- Advisories from 2023–2025 (CVE-2023-2255 remote iframe load, CVE-2023-6185/6186, CVE-2024-3044 graphic-click script, CVE-2024-6472 signed macros, CVE-2024-12425/12426 file write and env leak, CVE-2025-1080 macro URL) are all fixed upstream and backported to bookworm.
- About 60 advisories in 2026 are fixed upstream in 26.2.7 / 26.8.2. The Debian tracker still lists about 41 as **vulnerable in bookworm**, and only trixie-security (26.8.3.x) is current. Among them: import-side memory bugs, macro-event bypass, file write on DOCX export, local file read and SSRF.
- **So:** do not use bookworm's or bookworm-backports' build. Pin a current 26.8.x and bump on every LibreOffice security release. The bump is one line (the Gotenberg digest) and is recorded in `docs/ops/railway-services.md`.

Sources:

- Gradescope file requirements: https://help.gradescope.com/article/smt7jgd83v-file-requirements
- Google Classroom: https://support.google.com/edu/assignments/answer/9069149
- Canvas DocViewer: https://canvadocs.instructure.com/docs/docs/fileTypes.html
- Moodle unoconv: https://docs.moodle.org/311/en/unoconv
- LibreOffice advisories: https://www.libreoffice.org/about-us/security/advisories/
- Debian tracker: https://security-tracker.debian.org/tracker/libreoffice and https://security-tracker.debian.org/tracker/DLA-4633-1
- OWASP server-side document rendering: https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Document_and_Media_Rendering_Cheat_Sheet.html
- Gotenberg LibreOffice route: https://gotenberg.dev/docs/convert-with-libreoffice/convert-to-pdf

The 2026 CVE counts came from a research pass and spot-checked tracker pages. Re-check them on the tracker at build time.

## 9. Measured today (spike, this machine, LibreOffice 26.2.6)

The test files were the two .docx files in `docs/backend/phase 2/`: the 17-page QA requirements and the 13-page Frontend requirements.

| Run | Time | Peak RSS |
|---|---|---|
| fresh profile, 17 pages | 6.2–7.8 s | 212 MB |
| fresh profile, 13 pages | 5.3–5.5 s | 211 MB |
| reused profile, 17 pages | 3.8–5.0 s | 214 MB |

Bad inputs:

- a truncated .docx: exit 1, "source file could not be loaded"
- `not a zip` saved as .docx: **exit 0, a 1-page PDF**
- with `--infilter="MS Word 2007 XML"`, both the junk file and a PDF renamed .docx: exit 1

**To measure at build** (into `docs/evidence/word-uploads/`):

- p50/p95 through Gotenberg for 1, 10 and 30 pages, with a picture-heavy file and an equation file
- 3 at once
- a batch of 30 Word files end to end through the async answers route (mocked AI)
- Gotenberg memory at its queue limit
- door time for `word_page_figure`; target < 20 ms per file

The fidelity check:

- Equations (OMML) and tables in the converted PDF are compared by eye against Word's own PDF on 3 sample files.
- Missing Microsoft fonts fall back to metric-compatible Carlito/Liberation, which the Gotenberg image ships. Line breaks may shift slightly.

## 10. Tests first

Tests go in new modules `AutoGrader/tests_word_files.py` and `assignments/tests_word_uploads.py`, plus `students/tests_word_upload_quotes.py`. The converter is mocked: it returns a fixture PDF or raises.

1. A .docx is accepted on each route: #1, #2, #3, #4, #5 and the quote (#7).
   - The converter is called once, in the task or the request named in §4.2, and never in an async door.
   - `PDFService.extract` gets PDF bytes.
   - The item succeeds.
2. Decided by the bytes:
   - `.doc` (OLE), `.docm`, `.dotx`, a zip without `word/document.xml`, a PDF renamed `.docx`, and junk renamed `.docx` → `FILE_TYPE_UNSUPPORTED` with the new list.
   - A real .docx sent as `application/octet-stream` → accepted.
3. `FILE_UNREADABLE` for: a zip bomb (entries; size; ratio), a truncated zip, password-protected (OLE named .docx), converter "can't load", converter timeout, output not `%PDF-`. Each one: no charge, hold released.
4. Converter unreachable → the task retries, then fails uncharged with today's system code. The sync route gives today's system failure.
5. Converted PDF over 300 pages → `FILE_TOO_LARGE` (pages). Blank document → `SUBMISSION_EMPTY` (answers) / `FILE_UNREADABLE` (assignment).
6. Door figure:
   - `<Pages>12</Pages>` gives the same estimate as a 12-page PDF.
   - Missing or junk gives `None`, and the file is left to the task.
   - The quote's pages equal the converted PDF's pages.
7. External links: a file with an external image, attachedTemplate and altChunk is sent with **no** external target left.
8. Kill switch: `WORD_UPLOADS_ENABLED=False` gives today's refusal **and today's list** in the text.
9. Logging: on every failure above, no log record contains the file name or text.
10. Local backend integration (skipped without `soffice`):
    - a fixture .docx becomes a PDF with pages
    - junk renamed .docx is refused (the §9 finding)
    - a timeout kills the process group and leaves no temp dir

**Existing tests that change** (names to be confirmed at build):

- `assignments/tests_file_reason_codes.py`: `test_a_text_file_is_an_unsupported_type_listing_every_accepted_type` (new list).
- `AutoGrader/tests_reason_codes.py`: the catalogue pin, if it pins the text.
- `lessons/tests_text_extract.py`: only if the shared constants move (behavior unchanged).

**Plants (≤3):**

- (a) drop the bytes check, so junk `.docx` goes to the converter (tests 2 and 10 must fail)
- (b) skip the external-link rewrite (test 7)
- (c) charge before conversion / no refund on a failed conversion (test 3)

**Run labels:**

- `assignments students ai_processor lessons AutoGrader billing audit`, plus `audit.tests_route_coverage departments.tests_differential`, plus the 69 guards (`guards66.txt`)
- `ai_processor` golden tests, since prompts are unchanged
- import-every-test-module check, `makemigrations --check` (no migration expected), pre-commit with mypy

## 11. Rollout

- **Feature flag:** `WORD_UPLOADS_ENABLED`, default **on**, per the owner's "features default on". It is a kill switch for a converter outage or a new LibreOffice CVE, flipped without a deploy (Q4). When it is off, Word files get today's refusal and the list drops "Word (.docx)".
- **Order:**
  1. The owner creates the Gotenberg service on Railway (private only, auth env) for beta.
  2. Set the env on web and worker.
  3. Push.
  4. Check health and one real conversion on beta with a test teacher.
  5. Staging, then main on the owner's OK.
- **No migration.**
- **Frontend note** (`docs/evidence/word-uploads/FRONTEND_NOTE.md`):
  - Add `.docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document` to the file pickers on all three entry points and the quote.
  - Word files take about 5–10 s longer to process.
  - The quote's page count is the converted PDF's.
  - Refusal codes are unchanged, and `accepted_types` now lists Word.
  - No preview of the converted PDF is returned.

## 12. Alternatives rejected

- **LibreOffice inside our image from Debian bookworm:** open 2026 CVEs (§8), and same-user reach to every secret (§4.1).
- **Upstream LibreOffice 26.8 .debs in our image:** patched, but every web and worker container grows by about 400 MB, the parser shares a user with our secrets, and concurrency has to be capped by hand. This is Q1's option B.
- **Move the image to Debian trixie:** patched packages, but it changes the whole runtime (Python base, Playwright's `--with-deps`, poppler) for one feature. Q1 option C.
- **unoserver (persistent listener):** fast, but one shared profile across students' files, no crash restart, and still in our containers.
- **docx2pdf:** needs Microsoft Word on Windows or macOS.
- **pandoc → PDF:** rebuilds the layout (headers, floats, some equations lost). This breaks ruling 1A's "layout kept".
- **mammoth → HTML → PDF** (WeasyPrint or the Chromium we already ship): keeps text, not layout. Page breaks, complex tables and many equations are lost. Ruling 1A asks for layout.
- **A cloud conversion API:** sends student work to a new third party. BE 5.1 would need a subprocessor disclosure, and the owner ruled "on the server".

## 13. Requirements map and where code/docs differ

| BE id | How this plan meets it |
|---|---|
| §2 System context ("digital or scanned paper submissions") | Word is a common digital submission. The spec is **silent** on accepted file types. |
| BE 5.1 (compliance, third parties) | conversion on our own infrastructure; no new subprocessor |
| BE 5.3 / BE-B-01 | conversion is zero-credit; the AI charge goes through the existing metering |
| BE-A-01 | submission upload events unchanged; propose `converted_from: "docx"` in the bounded metadata |
| BE-A-04 | new code logs no names or content. **Differs:** `_estimate_for` logs the file name today (§5.9). |
| BE-A-05 / A-06 | existing codes only; user vs system classified (§6); the catalogue `accepted_types` change is a coordinated change, via the frontend note |
| BE-A-09 | metrics: conversion count, duration and failures by reason code |
| BE-B-03 / B-04 / A8 | quote exact from the converted PDF; the door figure from `<Pages>` is advisory |
| BE-B-05 / B-06 | a Word file in a batch that doesn't fit is parked and kept like any file; nothing is re-uploaded |
| BE-B-07 | holds unchanged |
| BE-B-09 | actual cost from the real pages, as today |
| BE-I-07 | the converted PDF goes through the same image pipeline; submission text stays data |
| D-06 | Gotenberg is a plain container behind HTTP, not a Railway primitive |

**Code that differs from what you might expect:**

- The answer and assignment routes decide image/PDF by `content_type`, not by bytes. Only PyMuPDF and Pillow check the bytes later. This plan decides Word by the bytes and leaves the image/PDF logic alone (out of scope).
- The two student routes carry their own sentence, "Use a PDF or an image (JPEG, PNG, GIF or WebP)." (`students/views.py:650`, `:756`), outside the catalogue. Once Word is accepted it is incomplete (Q3).

## 14. Questions for the owner

1. **Where LibreOffice runs.** Debian bookworm's LibreOffice has open 2026 CVEs, and a converter inside our containers can reach every secret.
   - **A.** A pinned Gotenberg service on Railway's private network. Our image is unchanged; it costs one more always-on service of about 1–2 GB RAM.
   - **B.** Upstream LibreOffice 26.8 inside our image: about +400 MB per container, and a hand-built cap on concurrency.
   - **C.** Move our whole image to Debian trixie.
   - The spec is silent; BE 5.1 and D-06 apply. **Recommend A.**
2. **What Cloudinary keeps.**
   - **A.** The original .docx only; a retry converts again (about 5 s, no AI cost).
   - **B.** The original and the PDF: double storage, and the PDF may pass the 10 MB Free limit.
   - The spec is silent. **Recommend A.**
3. **The students' own sentence** at `students/views.py:650`/`:756`.
   - **A.** Leave it. It then omits Word.
   - **B.** Change it to "This file can't be uploaded. Use a PDF, a Word file (.docx) or an image (JPEG, PNG, GIF or WebP)." This is new wording and needs your OK.
   - **C.** Replace it with the catalogue's `FILE_TYPE_UNSUPPORTED` text.
   - The spec is silent (BE-A-06 prefers catalogue codes). **Recommend B.**
4. **Kill switch** `WORD_UPLOADS_ENABLED`.
   - **A.** Add it, default on.
   - **B.** No switch.
   - The spec is silent; this follows your "features default on" rule. **Recommend A.**
5. **The door's figure for Word files** on the direct upload routes.
   - **A.** Use the page count Word saves in the file. It is advisory per A8; if it is missing, the task decides.
   - **B.** No figure, so every Word file is left to the task.
   - **C.** Convert at the door: exact, but 4–8 s per file in a web request.
   - BE-B-03/04, A8. **Recommend A.**
6. **The file-name log line** (BE-A-04): drop the file name from `_estimate_for`'s warning in this change?
   - **A.** Yes.
   - **B.** A separate task.
   - **Recommend A.**
