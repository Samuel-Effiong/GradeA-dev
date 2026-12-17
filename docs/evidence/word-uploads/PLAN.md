# Word (.docx) uploads for assignments and answers: plan

Plan only (owner, 2026-12-17). Nothing is built until the owner signs this off.
Revised 2026-12-17 for the owner's answers 1B 2A 3A 4A 5A 6A (§14).
Branch `task/word-uploads`, off beta 58101ecc7.

## 1. What the owner ruled

- **1A.** Each .docx is converted to a PDF on our own servers with LibreOffice headless. The PDF then goes through today's PDF pipeline unchanged, so layout, tables, equations and pictures are kept.
- **2A.** All three entry points get it: the teacher's assignment upload, the teacher's upload of student answers, and the student's self-upload.
- **3A.** Only .docx is added. .doc, .docm, .dotx, .rtf, .odt and the rest keep today's refusal.
- **4.** `ACCEPTED_FILE_TYPES` becomes `"PDF, Word (.docx), JPEG, PNG, GIF, WebP"` (`AutoGrader/reason_codes.py:67`). The remediation sentence stays the same. No other new wording.
- **Answers to the first questions (2026-12-17):**
  - **1B:** LibreOffice runs inside our image, as an upstream 26.8.x build (§4.1).
  - **2A:** Cloudinary keeps the original .docx only.
  - **3A:** the students' own sentence at `students/views.py:650`/`:756` is left as it is.
  - **4A:** `WORD_UPLOADS_ENABLED`, default on.
  - **5A:** Word's saved `<Pages>` figure is the advisory door figure.
  - **6A:** the file name is dropped from `_estimate_for`'s log line in this change.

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
  - `convert_word_to_pdf(name, data) -> bytes` runs LibreOffice in the sandbox (§4.1) and returns the PDF bytes.
- **One new script:** `AutoGrader/word_sandbox.py` (about 80 lines). It locks itself down and then execs `soffice`.
- **Where it plugs in:** `prepare_ai_content` gains one branch before today's type check. For a Word file it checks, converts, wraps the PDF bytes as an in-memory file with `content_type="application/pdf"` (keeping the original file name for messages), and hands that to the unchanged PDF branch (`PDFService.extract`).
- **What doesn't change:** after the branch everything is today's code: page cap, empty PDF, rendering, prompts, charging. The upload quote's `_refusal_of` and the door estimate use `is_word_file`/`word_page_figure`, so they never convert in a web request on the batch routes.

## 4. Where the conversion runs

### 4.1 The converter: upstream LibreOffice in our image (owner 1B)

**Version and install.**

- **Which build.** The Document Foundation's upstream **LibreOffice 26.8.3** (`26.8.3.1`), the x86-64 deb tarball. Debian bookworm's own 7.4.7 is not used: it has open 2026 CVEs (§8).
- **Where it comes from.** The archive URL `https://downloadarchive.documentfoundation.org/libreoffice/old/26.8.3.1/deb/x86_64/LibreOffice_26.8.3.1_Linux_x86-64_deb.tar.gz`. It stays put when a newer release comes out; the `stable/` path drops old versions, which would break rebuilds.
- **Build stage** (it has apt, so curl and gnupg can be added there, not in the runtime image):
  1. Download.
  2. Check the SHA-256 against the pinned value: `e7cd3538e85818ff9dd9bb65386769fde927011242aace5a144989f4000dcabf`. Measured 2026-12-17; it equals TDF's published `.sha256`.
  3. Check the `.asc` signature against the pinned TDF build key `C2839ECAD9408FBE9531C3E9F434A1EFAFEEAEA3`. Measured: "Good signature from LibreOffice Build Team (CODE SIGNING KEY)".
  4. Unpack only the Writer set: `libreoffice26.8`, `-ure`, `libobasis26.8-core`, `-writer`, `-math` (equations), `-graphicfilter`, `-ooofonts` (Carlito, Caladea, Liberation, DejaVu: metric-compatible stand-ins for Word's fonts), `-en-us`, `libreoffice26.8-en-us`, `-writer`, `-math`.
  5. Left out on purpose: `pyuno` and the Java/JavaScript/BeanShell script providers (less macro surface), Base/Firebird/PostgreSQL, Calc/Impress, extensions, GNOME/KDE integration, dictionaries and `images`.
- **Runtime stage:** `COPY --from=build /opt/libreoffice26.8 /opt/libreoffice26.8`, owned by root and read-only.
  - The system libraries it needs (cairo, cups, dbus, nss, X11 client libs, fontconfig, freetype) are mostly in the image already through Playwright's Chromium `--with-deps`. Any missing ones are added to the runtime `apt-get install` line.
  - A build step runs `ldd /opt/libreoffice26.8/program/soffice.bin | grep "not found"` and fails the build if anything is missing, then `soffice --version` must print `26.8.3`.
- **Pins:** `LO_VERSION`, `LO_SHA256` and `LO_KEY` are Dockerfile `ARG`s, so a bump is three lines (§11, CVE watch).

**Size and start.**

- **Image size:** the Writer set is **446 MB unpacked** (measured: core 335 MB, fonts 52 MB). The full tarball is 221 MB. Expect about +450–470 MB on the image, and roughly +170–200 MB compressed per deploy pull.
  - Docker was not running on this machine, so the image delta and pull size are to be measured at build: `docker image inspect` before and after.
- **Cold start:** LibreOffice is **not** started with the app. It runs once per file and exits, so gunicorn and celery start as today. The only change is the bigger image pull on deploy.
  - The first conversion after a container starts was slower (6.5 s vs 2.5–4 s) while the files come into the page cache.

**Concurrency cap, per container (hand-built).**

- **Slots:** `WORD_CONVERT_SLOTS` (env), default **1 on web, 2 on the worker**. Set per Railway service.
- **Mechanism:** slot files in `/tmp/word-convert-slots/` held with `fcntl.flock(LOCK_EX | LOCK_NB)`.
  - It works across gunicorn's 9 processes and inside the one gevent worker process.
  - The kernel drops a lock when its holder dies, so nothing leaks after a kill or crash.
  - Waiting polls every 0.25 s with `time.sleep`, which gevent patches, so a waiting conversion never blocks the worker's other 199 greenlets.
- **Waits:**
  - Web: at most 20 s for a slot, then today's system failure. Not the user's fault, and the sync request stays under gunicorn's 100 s.
  - Worker: at most 120 s, then a retry with countdown (below).
- **Queueing in the worker: 200 greenlets vs 2 slots.** The staging and beta worker runs Railway's custom start command, `celery ... --pool=gevent --concurrency=200 --prefetch-multiplier=1`, not `scripts/start-worker.sh`. So up to 200 upload tasks can be running in the one worker process at once, and only 2 of them convert.
  - **What waits:** a task that reaches conversion without a slot sleeps in its greenlet, polling every 0.25 s. That costs no CPU and doesn't block the other greenlets. It holds only the file's bytes (≤ 10 MB) and no DB connection: the slot is taken before any DB or AI work for that file, and the conversion holds no transaction.
  - **Order:** whoever polls first after a slot frees gets it. Order isn't guaranteed (flock isn't FIFO), but every waiter gets a turn within the wait.
  - **Example:** a 30-file Word batch is 30 tasks. 2 convert at a time at about 4 s each, so the last starts after about 60 s, inside the 120 s wait. Bigger bursts (several teachers at once) hit the 120 s wait and retry.
  - **Retries:**
    - A wait-for-a-slot retry is not a failure. It must not use the task's `max_retries=3` (`assignments/tasks.py:1248`), which is for real failures.
    - It is counted on its own (a task header counter, `self.retry(countdown=30-60 s jittered, max_retries=None)` with our own cap of 20 waits, about 40 min). Only past that cap does the item fail as today's system failure: uncharged, hold released.
    - The task's soft time limit (2700 s answers, 1800 s assignment) restarts on each retry, so the waits don't eat it.
  - **Other work goes on:** grading and other tasks in the same worker aren't held up, because waiting greenlets yield. Only Word conversions queue.
  - **Measured at build:** the 30-file batch end to end (§9), recording the longest wait.
- **gevent + subprocess:** the worker runs with `--pool=gevent`, which patches `subprocess`. `subprocess.run(..., timeout=...)` waits cooperatively, so the hub stays free while LibreOffice runs.
- **Timeouts:** `WORD_CONVERT_TIMEOUT_SECONDS`, default 60. On expiry the whole process group is killed with SIGKILL (`start_new_session=True`, then `os.killpg`), the temp dir is removed, and the result is `FILE_UNREADABLE`.
- **Memory headroom:** measured peak **about 240 MB per conversion** (190 MB inside the sandbox). So web takes at most +240 MB per container, and the worker at most +480 MB, on top of today's use.
  - Railway's memory limits for the web and worker services are not in the repo. The owner should check them in the dashboard before switch-on (new Q1).
  - Raise the slots only after the batch measurement in §9.

**Where it runs.**

- **The worker** runs every conversion on the batch and async routes, the upload quote and the kept-file retry (§4.2).
- **The web container** runs it only for the two sync routes: `upload_assignment` #1 and `upload_answers` #4. They answer with the result in the same request, so they need it in the request; this cannot be moved to the worker without changing those routes' contract.
- Both containers get the same image.

**Mitigations for the secret exposure (no root at runtime).** Measured on this machine (kernel 7.0) with a prototype wrapper.

1. **Landlock sandbox (main layer).** `AutoGrader/word_sandbox.py` is started as `python -I word_sandbox.py <workdir> -- soffice ...`. Before it execs LibreOffice it calls Landlock, an unprivileged Linux security module that needs no root or capabilities. Measured:
   - **Read-only:** `/opt/libreoffice26.8`, `/usr`, `/lib`, `/lib64`, `/etc`, `/dev`, `/proc`, `/sys`.
   - **Read-write:** only its own per-file work dir (0700, under `TMPDIR`).
   - **`/tmp`:** only "make a socket" and "remove a file". LibreOffice binds its single-instance IPC socket in `/tmp` whatever `TMPDIR` says.
   - **No TCP connect or bind** (Landlock ABI 4+).
   - **Results:**
     - Reading a file outside the allowed paths: **Permission denied**.
     - Writing outside the work dir: **denied**.
     - Listing `/home`: **denied**.
     - TCP connect: **denied**.
     - **Reading `/proc/<pid>/environ` of any of our processes: denied**, even for a dumpable process. A Landlock-restricted process may not ptrace-read processes outside its own domain.
     - Conversion still works: same pages as unsandboxed, junk refused, 3.7–3.9 s vs 2.5–3.0 s plain for 14 pages.
   - `/app` (our code) and other conversions' work dirs are outside the allowed paths, so it can't read or change them.
   - `PR_SET_NO_NEW_PRIVS` is set first, as Landlock requires.
2. **Private network namespace (second layer, where allowed).** The wrapper also tries `os.unshare(CLONE_NEWUSER | CLONE_NEWNET)` with a one-to-one uid map. Inside, there is no network at all: no TCP, no **UDP or DNS** (Landlock does not cover UDP). Measured here: works, and conversion still succeeds. Railway may forbid unprivileged user namespaces. Then this layer is skipped, logged once, and Landlock still stands.
3. **Scrubbed environment.** soffice gets only `PATH`, `HOME=<workdir>`, `TMPDIR=<workdir>`, `LANG`. No secret is in its own environ.
4. **Non-dumpable app processes (fallback layer, cheap).** This is set **in-process**, from code our processes import, never from start scripts. Railway's web and worker services use custom start commands (the worker doesn't use `scripts/start-worker.sh`), so a script change wouldn't reach them.
   - One helper, `AutoGrader/process_hardening.py: make_non_dumpable()`, calls `prctl(PR_SET_DUMPABLE, 0)` through ctypes. It is idempotent, Linux only, and a no-op elsewhere.
   - **Worker:** called at import of `AutoGrader/celery.py`, which every `celery -A AutoGrader ...` command imports whatever its flags. With `--pool=gevent` there is one process, so that covers all 200 greenlets.
   - **Prefork workers** (local `start-worker.sh`): also hooked on the `worker_process_init` signal in `AutoGrader/celery_signals.py`. Forked children inherit the flag anyway; the hook is a belt for a pool that execs.
   - **Beat:** covered by the same `celery.py` import.
   - **gunicorn workers:** called in `AutoGrader/wsgi.py`, which every gunicorn worker imports, whatever the command line.
   - **gunicorn master:** it doesn't import `wsgi.py` (no `--preload`), so a `gunicorn.conf.py` at the repo root has an `on_starting` hook (and `post_fork`, as a belt). gunicorn reads `./gunicorn.conf.py` from the working directory (`/app`) by default, with or without a custom command, unless the command passes `-c` elsewhere. There is no such file today.
   - **Check at start-up:** each process logs `prctl(PR_GET_DUMPABLE)` once (0 expected) with the sandbox line. A test checks the helper sets it, and that `celery.py` and `wsgi.py` call it.
   - **Trade-off:** a non-dumpable process writes no core dumps and can't be attached to by same-user debuggers (py-spy, gdb). We use neither in production.
   - Measured: a same-uid process can read another's `/proc/<pid>/environ` (it is readable today). After `PR_SET_DUMPABLE=0` the `/proc/<pid>` files belong to root and the read is **denied**.
   - An exec'd child is dumpable again (measured). That is fine for soffice, but it means children such as `pdftoppm` that inherit the full environment stay readable. Landlock (1) is what covers those.
5. **PID 1.**
   - The web `CMD` becomes `... ; exec gunicorn ...`. Today a `/bin/sh` stays as PID 1 holding every secret in a dumpable environ.
   - The worker's Railway custom start command is plain `celery ...`. Whether Railway wraps it in a shell isn't in our hands. In-process `prctl` can't reach a wrapping shell, and that shell would hold every secret.
   - So the start-up line also logs PID 1's `/proc/1/comm` (a name, no secrets), checked once on beta. If it is a shell, Railway's start command becomes `exec celery ...` (an owner change in the dashboard). Either way Landlock (1) already stops soffice from reading PID 1's environ.
6. **Code not writable by the app user.** Today the Dockerfile does `COPY --chown=appuser` and `chown appuser /app`, so anything running as `appuser` could edit our Python code, and gunicorn reloads it on its `--max-requests` restarts.
   - Change: code owned by root and read-only. Only the directories that need writes (the `collectstatic` target and the media folder, to be confirmed at build) stay owned by `appuser`.
   - Landlock already denies `/app` to soffice; this covers the fallback.
7. **No network by content** (§5.5): external relationships are rewritten before LibreOffice sees the file.
8. **A separate Unix user, not used.**
   - `setpriv`/`su-exec` need root (CAP_SETUID) to switch users. As `appuser` they would need a setuid-root helper in the image. A setuid binary is its own privilege-escalation surface, and Landlock already gives stronger, file-by-file limits without one.
   - `hidepid` is a `/proc` mount option. Mounting needs root (or CAP_SYS_ADMIN), which Railway containers don't give us.

**Residual risk, in plain words.**

- **If Landlock is active on Railway** (checked at start-up, below): a crafted Word file that exploits an unpatched LibreOffice bug runs code as `appuser`, but only inside that one conversion.
  - It can read the LibreOffice program files and system files.
  - It can write only its own temp dir.
  - It can't read our code, other students' files, other processes' secrets or `.env`-style files.
  - It can't open TCP connections.
  - It can burn CPU until the 60 s kill, and it can delete (not read) files directly under `/tmp`.
  - Without the network namespace it could still send UDP/DNS packets, but the only data it holds is the file it was given.
- **If Landlock is not available** (old kernel, or blocked by the platform's seccomp): only layers 3–7 remain.
  - The code would run as `appuser` with read access to whatever `appuser` can read: other conversions' and page renders' temp files, and the environ of dumpable children such as `pdftoppm`, which hold our secrets. It would also have open network.
  - That is a real exposure. New Q2 asks whether to refuse Word uploads (fail closed) in that case.
- **Start-up check:** the first conversion in each process probes the Landlock ABI (and the namespace). It logs one line, `word sandbox: landlock abi=N netns=yes|no`, with no secrets. The result is cached.

**Settings (env):**

- `WORD_UPLOADS_ENABLED` (default True)
- `WORD_CONVERT_SLOTS` (web 1 / worker 2)
- `WORD_CONVERT_TIMEOUT_SECONDS` (60)
- `WORD_CONVERT_REQUIRE_SANDBOX` (per new Q2)

No secrets are needed.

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

### 4.3 Cloudinary: the original only (owner 2A)

- The kept file is the original .docx, as uploaded. One source of truth, no doubled storage, and every file fits the 10 MB Free-plan raw limit already checked.
- A retry or confirm converts again: about 3–5 s, and no AI cost.
- The converted PDF lives only in the task's memory and its sandbox work dir, and is deleted with it.

## 5. Safety (untrusted files)

The checks, in order. All of them run before any byte reaches LibreOffice.

1. **By the bytes, not the name.**
   - The file is Word when it starts with `PK\x03\x04`, opens as a zip, has `word/document.xml`, and `[Content_Types].xml` declares the main part as `...wordprocessingml.document.main+xml`.
   - `.docm` (`macroEnabled`), `.dotx` (`template`), any `word/vbaProject.bin`, an old `.doc` (OLE, `D0 CF 11 E0` with a non-.docx name) and anything else → `FILE_TYPE_UNSUPPORTED` (3A).
   - **Measured:** a junk file renamed `.docx` **converts successfully** to a 1-page PDF when LibreOffice is left to guess (it imports it as plain text). So this check is required, not optional. The converter is also forced to the Word filter (`--infilter="MS Word 2007 XML"`). With it, junk and a PDF renamed `.docx` are both refused (§9).
   - Also measured with 26.8.3 inside the sandbox.
2. **Zip bomb.**
   - Reuse `lessons/text_extract.py`'s limits: `MAX_ZIP_ENTRIES = 5000`, `MAX_UNZIPPED_BYTES = 100 MB`. They are checked from the zip directory before anything is unpacked.
   - Also refuse a single entry over 25:1 compression above 1 MB unzipped.
   - These move into `AutoGrader/word_files.py`, with `lessons/text_extract.py` importing them so there is one copy. Lesson behavior is unchanged and pinned by `lessons/tests_text_extract.py`.
   - Result: `FILE_UNREADABLE`.
3. **Password-protected.** A protected .docx is an OLE container, not a zip. OLE bytes with a `.docx` name or the docx MIME → `FILE_UNREADABLE`, as ruled. A corrupt or truncated zip → `FILE_UNREADABLE`.
4. **Macros.** A .docx cannot carry macros, and any `vbaProject.bin` is refused in step 1. The install leaves out `pyuno` and the script providers. The per-file profile sets `MacroSecurityLevel=3` and `DisableMacrosExecution=true`.
5. **No network, no external links or OLE fetch.**
   - Railway cannot block a container's outbound traffic, and Landlock blocks TCP but not UDP. So the app rewrites the file before LibreOffice reads it: every `Relationship` with `TargetMode="External"` in `word/_rels/*.rels` gets an empty local target. That covers linked images, `attachedTemplate`, `subDocument`, `altChunk`, linked OLE and hyperlinks. `w:fldSimple`/`INCLUDEPICTURE`/`INCLUDETEXT` fields are left as their cached result.
   - The rewrite uses the hardened parser and writes a new zip in memory. It is checked by a unit test and by a plant.
   - The second layer is the sandbox: no TCP connect under Landlock, and no network at all in the namespace where it's allowed.
   - The per-file profile also points the proxy at `127.0.0.1:9` and sets link updates to never.
6. **Sandbox.**
   - Everything in §4.1 "Mitigations": Landlock, the network namespace where allowed, the scrubbed env, non-dumpable app processes, read-only code.
   - Per file: a `tempfile.TemporaryDirectory()` (0700) for input, output and a fresh `-env:UserInstallation` profile. `start_new_session=True`, `--headless --norestore --nolockcheck --nodefault --nologo "--infilter=MS Word 2007 XML" --convert-to pdf:writer_pdf_Export`.
   - A template profile was measured and doesn't help (3.6–4.7 s vs 2.8–6.9 s), so each file gets a fresh one.
7. **Kill on timeout.** `subprocess.run(timeout=...)`; on expiry `os.killpg(SIGKILL)` on the whole session, and the temp dir is removed in `finally`. Result: `FILE_UNREADABLE` (the file could not be opened in time).
8. **The output is checked.** It must start with `%PDF-`. It then goes through `PDFService.extract`, which checks it opens, has pages, and has no more than 300 of them.
9. **Logs (BE-A-04).** The new code logs no file name, no text, and no part of the file. It logs only size, duration, outcome code and the correlation id.
   - **Gap found:** today's `_estimate_for` logs `uploaded_file.name` (`assignments/upload_door.py`, "Upload door could not estimate %s"). A student's file name can be their name.
   - The name is dropped from that line in this change (owner 6A). It is a log line, not user wording.

## 6. Errors: existing coded refusals only

| Case | Code (existing) | HTTP | Taxonomy (BE-A-05) |
|---|---|---|---|
| .doc, .docm, .dotx, renamed non-Word, anything else | `FILE_TYPE_UNSUPPORTED`, `accepted_types` now lists Word | 415 | user |
| zip bomb, corrupt zip, password-protected, LibreOffice can't load it, timeout, output not a PDF | `FILE_UNREADABLE` | 422 | user |
| over 10 MB as uploaded | `FILE_TOO_LARGE` (bytes) | 413 | user |
| over 300 pages after conversion | `FILE_TOO_LARGE` (pages), today's PDF mapping | 413 | user |
| empty document (no text, no pictures), so a blank 1-page PDF | `SUBMISSION_EMPTY` for answers / `FILE_UNREADABLE` for an assignment, as an empty PDF today | as today | user |
| no free conversion slot in time | **not** the user's fault: raised as today's transient infrastructure error, so the task's existing retry policy applies (`assignments/tests_upload_task_retry_policy.py`); a sync route answers with today's system failure | as today | system |
| sandbox unavailable and `WORD_CONVERT_REQUIRE_SANDBOX` on (new Q2, option A) | today's refusal, as if `WORD_UPLOADS_ENABLED` were off: `FILE_TYPE_UNSUPPORTED` with today's list | 415 | user-facing, plus one alert log line |

No new reason code (BE-A-06 shared contract). The only catalogue change is the `accepted_types` default (ruling 4), which the frontend gets in the note. `detected_type` stays today's `_declared_type`, so `INTRO.doc` reads "INTRO.doc is a doc file, which isn't supported. Accepted types: PDF, Word (.docx), JPEG, PNG, GIF, WebP."

## 7. Billing

- **Conversion is not an AI call. It is zero-credit** (BE 5.3, BE-B-01): no metering, no ledger row.
- **The AI charge is today's** for a PDF of the same pages, taken in the task in `billing.holds.metered_unit`. The actual cost is exposed as today (BE-B-09).
- **A failed conversion makes no AI call**, so nothing is charged and the item's hold is released by today's failed-item refund. This matches the failed-tries-uncharged rule (`generate-empty-refusal`, `uncharged-failed-calls`). Tested on both the answer and assignment tasks: no `CreditUsageLog` row, hold released.
- **No free slot** retries in the task. If it fails for good, it is a failed item: uncharged, hold released.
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
- **So:** do not use bookworm's or bookworm-backports' build. Pin the upstream 26.8.x (§4.1) and bump it on every LibreOffice security release (§11, CVE watch).
- Landlock (unprivileged sandboxing, Linux 5.13+; TCP rules 6.7+): https://docs.kernel.org/userspace-api/landlock.html

Sources:

- Gradescope file requirements: https://help.gradescope.com/article/smt7jgd83v-file-requirements
- Google Classroom: https://support.google.com/edu/assignments/answer/9069149
- Canvas DocViewer: https://canvadocs.instructure.com/docs/docs/fileTypes.html
- Moodle unoconv: https://docs.moodle.org/311/en/unoconv
- LibreOffice advisories: https://www.libreoffice.org/about-us/security/advisories/
- Debian tracker: https://security-tracker.debian.org/tracker/libreoffice and https://security-tracker.debian.org/tracker/DLA-4633-1
- OWASP server-side document rendering: https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Document_and_Media_Rendering_Cheat_Sheet.html
- LibreOffice 26.8.3 archive: https://downloadarchive.documentfoundation.org/libreoffice/old/26.8.3.1/deb/x86_64/

The 2026 CVE counts came from a research pass and spot-checked tracker pages. Re-check them on the tracker at build time.

## 9. Measured today (spike, this machine)

The test files were the two .docx files in `docs/backend/phase 2/`: the 17-page QA requirements and the 13-page Frontend requirements.

| Run | Time | Peak RSS |
|---|---|---|
| fresh profile, 17 pages | 6.2–7.8 s | 212 MB |
| fresh profile, 13 pages | 5.3–5.5 s | 211 MB |
| reused profile, 17 pages | 3.8–5.0 s | 214 MB |

Those were the system LibreOffice 26.2.6. Next, the planned **upstream 26.8.3 Writer set**, run from the unpacked debs with the scrubbed env:

| Run (26.8.3) | Time | Peak RSS |
|---|---|---|
| fresh profile, QA file (14 pages under 26.8.3) | 2.5–6.9 s | 242 MB |
| fresh profile, Frontend file (11 pages) | 2.8–4.7 s | 239 MB |
| in the Landlock + network-namespace sandbox, QA file | 3.7–3.9 s | 193 MB |
| plain, same 3 runs back to back | 2.5–3.0 s | 242 MB |
| junk renamed .docx, Word filter forced | refused, exit 1 | 187 MB |

- **Install size:** 446 MB unpacked (Writer set). The tarball is 221 MB, with the SHA-256 and GPG signature checked.
- **Pagination:** the same files paginate differently between 26.2.6 with system fonts (17/13 pages) and 26.8.3 with its bundled fonts (14/11). The page count, and so the AI cost, depends on the fonts the image has. That is why the door's `<Pages>` figure is only advisory and the charge uses the converted PDF.
- **Sandbox:** reads outside the allow-list denied; writes outside the work dir denied; TCP connect denied; `/proc/<pid>/environ` of both a dumpable and a non-dumpable process denied. Without the sandbox, a same-uid process read another's environ, and `PR_SET_DUMPABLE=0` turned that into "Permission denied".

Bad inputs:

- a truncated .docx: exit 1, "source file could not be loaded"
- `not a zip` saved as .docx: **exit 0, a 1-page PDF**
- with `--infilter="MS Word 2007 XML"`, both the junk file and a PDF renamed .docx: exit 1

**To measure at build** (into `docs/evidence/word-uploads/`):

- the image size before and after, and the compressed pull size (Docker was not available here)
- p50/p95 in the image for 1, 10 and 30 pages, with a picture-heavy file and an equation file
- 1 and 2 at once (the slot defaults)
- a batch of 30 Word files end to end through the async answers route (mocked AI)
- container memory with the slots full, against the Railway limits
- whether Landlock and the network namespace are available on Railway (the start-up log line on beta)
- door time for `word_page_figure`; target < 20 ms per file

The fidelity check:

- Equations (OMML) and tables in the converted PDF are compared by eye against Word's own PDF on 3 sample files.
- Missing Microsoft fonts fall back to metric-compatible Carlito/Liberation, which the `ooofonts` package ships. Line breaks may shift slightly.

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
7. External links: a file with an external image, attachedTemplate and altChunk reaches LibreOffice with **no** external target left.
7a. Slots: with all slots held, a web conversion gives today's system failure after the wait, and a worker conversion retries. A killed holder frees its slot.
7b. Sandbox (needs Linux with Landlock; skipped otherwise):
   - the wrapper denies reading a file outside its allow-list, writing outside the work dir, a TCP connect, and reading a sibling process's environ
   - with `WORD_CONVERT_REQUIRE_SANDBOX` on and Landlock forced unavailable (mocked), Word is refused per new Q2
7c. The environment soffice gets has only the four allowed names.
8. Kill switch: `WORD_UPLOADS_ENABLED=False` gives today's refusal **and today's list** in the text.
9. Logging: on every failure above, no log record contains the file name or text.
10. Real LibreOffice integration (skipped when `/opt/libreoffice26.8` or `soffice` is absent; runs in the image at build):
    - a fixture .docx becomes a PDF with pages
    - junk renamed .docx is refused (the §9 finding)
    - a timeout kills the process group and leaves no temp dir

**Existing tests that change** (names to be confirmed at build):

- `assignments/tests_file_reason_codes.py`: `test_a_text_file_is_an_unsupported_type_listing_every_accepted_type` (new list).
- `AutoGrader/tests_reason_codes.py`: the catalogue pin, if it pins the text.
- `lessons/tests_text_extract.py`: only if the shared constants move (behavior unchanged).

**Plants (≤3):**

- (a) drop the bytes check, so junk `.docx` goes to the converter (tests 2 and 10 must fail)
- (b) drop the Landlock `/proc` and outside-file rules, i.e. allow `/` (test 7b must fail)
- (c) charge before conversion / no refund on a failed conversion (test 3)

**Run labels:**

- `assignments students ai_processor lessons AutoGrader billing audit`, plus `audit.tests_route_coverage departments.tests_differential`, plus the 69 guards (`guards66.txt`)
- `ai_processor` golden tests, since prompts are unchanged
- import-every-test-module check, `makemigrations --check` (no migration expected), pre-commit with mypy

## 11. Rollout

- **Feature flag:** `WORD_UPLOADS_ENABLED`, default **on** (owner 4A). It is a kill switch for a new LibreOffice CVE, flipped without a deploy. When it is off, Word files get today's refusal and the list drops "Word (.docx)".
- **Order:**
  1. Owner: check web and worker memory limits on Railway (new Q1).
  2. Push to beta.
  3. On beta, read the start-up sandbox line (Landlock ABI, netns) and do one real conversion with a test teacher.
  4. Staging, then main on the owner's OK.
- **No migration. No new Railway service, no new secrets.**
- **CVE watch (how we learn of and ship LibreOffice security fixes):**
  - **Learn:**
    - TDF's security advisories page (https://www.libreoffice.org/about-us/security/advisories/) and its announce list. The owner, or whoever runs ops, subscribes to the list. Each advisory names the fixed versions.
    - A check of the page at every beta batch push, done by the SM as part of the batch.
    - Optional automation (new Q3): a weekly scheduled check that compares our pinned `LO_VERSION` with TDF's latest 26.8.x and with the advisories, and raises an alert.
  - **Ship**, using a runbook `docs/ops/libreoffice.md` written in this task:
    1. Take the new 26.8.x from the archive URL.
    2. Verify the signature against the pinned key.
    3. Update `LO_VERSION`/`LO_SHA256`.
    4. Run the Word test labels plus the real-LibreOffice integration test in the built image.
    5. One commit, then the owner's OK to push.
    - About an hour of work, no code change.
  - **If a critical fix isn't out yet:** set `WORD_UPLOADS_ENABLED=false` until it is.
  - **Why not apt or Dependabot:** neither watches a tarball pinned by hand.
- **Frontend note** (`docs/evidence/word-uploads/FRONTEND_NOTE.md`):
  - Add `.docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document` to the file pickers on all three entry points and the quote.
  - Word files take a few seconds longer to process.
  - The quote's page count is the converted PDF's.
  - Refusal codes are unchanged, and `accepted_types` now lists Word.
  - No preview of the converted PDF is returned.
  - The students' own sentence for a non-file upload is unchanged (owner 3A).

## 12. Alternatives rejected

- **Gotenberg sidecar:** not chosen by the owner (1B).
- **LibreOffice from Debian bookworm (apt):** open 2026 CVEs (§8).
- **bookworm-backports 25.2:** also behind on the 2026 fixes.
- **Move the image to Debian trixie for trixie-security's 26.8:** it changes the whole runtime (Python base, Playwright's `--with-deps`, poppler) for one feature. Upstream debs give the same version on today's base.
- **A setuid helper to run soffice as a second user:** needs a setuid-root binary in the image. Landlock gives tighter limits without one (§4.1).
- **unoserver (persistent listener):** faster per file, but one long-lived LibreOffice shares its profile and memory across students' files, and needs a supervisor for crashes. One process per file is simpler to sandbox and kill.
- **docx2pdf:** needs Microsoft Word on Windows or macOS.
- **pandoc → PDF:** rebuilds the layout (headers, floats, some equations lost). This breaks ruling 1A's "layout kept".
- **mammoth → HTML → PDF** (WeasyPrint or the Chromium we already ship): keeps text, not layout. Page breaks, complex tables and many equations are lost.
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
| D-06 | LibreOffice is installed in the image from a pinned, checked tarball. The sandbox uses Linux features, not a Railway primitive. Slots and timeouts are env settings. |

**Code that differs from what you might expect:**

- The answer and assignment routes decide image/PDF by `content_type`, not by bytes. Only PyMuPDF and Pillow check the bytes later. This plan decides Word by the bytes and leaves the image/PDF logic alone (out of scope).
- The two student routes carry their own sentence, "Use a PDF or an image (JPEG, PNG, GIF or WebP)." (`students/views.py:650`, `:756`), outside the catalogue. Once Word is accepted it is incomplete. Left as is by the owner's 3A.

## 14. Questions for the owner

### Answered (owner, 2026-12-17)

1. Where LibreOffice runs: **B**, upstream 26.8 inside our image (§4.1).
2. What Cloudinary keeps: **A**, the original .docx only (§4.3).
3. The students' own sentence: **A**, left as is.
4. Kill switch `WORD_UPLOADS_ENABLED`: **A**, added, default on.
5. The door's figure for Word: **A**, Word's saved `<Pages>`, advisory.
6. The file-name log line: **A**, dropped in this change.

### New questions raised by 1B

1. **Memory headroom.** One conversion peaks at about 240 MB (190 MB sandboxed). The planned caps are 1 at a time per web container and 2 per worker container, so at most +240 MB (web) and +480 MB (worker). Railway's memory limits for the web and worker services aren't in the repo.
   - **A.** You read the two limits from the Railway dashboard before switch-on, and we keep the 1/2 defaults if there is at least 1 GB free on each.
   - **B.** Start with 1 slot on both and raise after the beta measurement.
   - The spec is silent. **Recommend A.**
2. **If the sandbox isn't available on Railway** (Landlock missing or blocked; checked by the start-up log line on beta).
   - **A.** Fail closed: Word files get today's refusal as if `WORD_UPLOADS_ENABLED` were off, plus one alert log line. PDF and image uploads are unaffected.
   - **B.** Convert anyway with only the fallback layers: scrubbed env, non-dumpable app processes, read-only code. A crafted file exploiting an unpatched bug could then read temp files and some processes' secrets and reach the network.
   - BE 5.1 / 5.2 (compliance, tenancy) apply. **Recommend A.**
3. **CVE watch.**
   - **A.** Manual: you (or ops) subscribe to TDF's announce list, the SM checks the advisories page at every beta batch, and bumps follow the runbook.
   - **B.** A also a weekly automatic check that compares our pinned version with TDF's latest 26.8.x and alerts. It needs a scheduled job somewhere with network access, e.g. a GitHub scheduled workflow on the copy repo.
   - The spec is silent. **Recommend B** (A alone depends on someone remembering).
