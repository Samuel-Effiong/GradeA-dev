# Word (.docx) uploads: frontend note

Backend change, 2026-12-17 (owner sign-off). Plan: `docs/evidence/word-uploads/PLAN.md`.

Teachers and students can now upload a Word file (`.docx`) wherever they can upload a PDF or an image. The backend turns the Word file into a PDF and grades or extracts it the same way as a PDF. No request or response field is new or renamed.

## 1. File pickers: accept .docx

Add `.docx` and its MIME type to the `accept` list on every picker below:

```
.docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document
```

For example, a picker that today has
`accept=".pdf,.jpg,.jpeg,.png,.gif,.webp"` becomes
`accept=".pdf,.docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document,.jpg,.jpeg,.png,.gif,.webp"`.

| Screen | Route |
|---|---|
| Teacher: upload an assignment (one file) | `POST /api/v1/assignments/upload` |
| Teacher: upload assignments (background) | `POST /api/v1/assignments/upload-async` |
| Teacher: upload students' answers (batch) | `POST /api/v1/submissions/{assignment_id}/batch-upload` |
| Student: upload my answers (one file) | `POST /api/v1/submissions/{assignment_id}/upload` |
| Student: upload my answers (background) | `POST /api/v1/submissions/{assignment_id}/upload-async` |
| Credit estimate (upload quote) | `POST /api/v1/submissions-credit-estimate` and `.../{id}/files` |

- Send the file as you send a PDF today, in the same form field. Send the browser's own MIME type for the file. The backend checks the file's contents, not only its name.
- Only `.docx` is accepted. `.doc` (old Word), `.docm` (Word with macros), `.dotx` (templates), `.odt`, `.rtf` and others are still refused (see §3).
- The size limit is unchanged: 10 MB per file, measured on the `.docx` as uploaded.

## 2. What the user sees differently

- **A Word file takes a few seconds longer.** The conversion takes about 3–7 s per file. On the two one-file routes (`/assignments/upload` and `/submissions/{id}/upload`) that time is added to the request, so keep the usual spinner up. A large batch of Word files can wait in line for a converter (see the batch timing below).
- **Page counts are the converted PDF's.** The upload door's early check (affordability, parked files) uses the page count Word saved in the file. The credit estimate measures the converted PDF, so its page count is exact.
- **No preview of the converted PDF is returned.** The stored file is the original `.docx`.

## 3. Errors: no new codes

All refusals use the existing codes and shapes. One value changes: `accepted_types` in `FILE_TYPE_UNSUPPORTED` now lists Word.

| Case | Code | HTTP |
|---|---|---|
| `.doc`, `.docm`, `.dotx` or any other type | `FILE_TYPE_UNSUPPORTED` | 415 |
| A file named `.docx` (or sent as the Word MIME type) that isn't a clean Word file: damaged, password-protected, macros, too big when unzipped, or another file renamed to `.docx` | `FILE_UNREADABLE` | 422 |
| Over 10 MB as uploaded | `FILE_TOO_LARGE` | 413 |
| Over the page limit after conversion | `FILE_TOO_LARGE` | 413 |
| A blank document (no text, no pictures) | `SUBMISSION_EMPTY` (answers) / as an empty PDF today (assignments) | as today |

`accepted_types` text:

- Word uploads on (the default): `PDF, Word (.docx), JPEG, PNG, GIF, WebP`
- Word uploads switched off on the server: `PDF, JPEG, PNG, GIF, WebP`

If you show your own list of accepted types, read it from `params.accepted_types` in the refusal rather than hard-coding it. The server can switch Word uploads off without a deploy, and then a `.docx` gets `FILE_TYPE_UNSUPPORTED` with the shorter list.

Unchanged: the student routes' own sentence for a request with no file ("Use a PDF or an image (JPEG, PNG, GIF or WebP).") stays as it is (owner, 3A).

## 4. Background uploads

Nothing changes in how you poll a background task. A Word file in a large batch can wait for a free converter: the task stays in its current processing state and is retried by the server. This is not a failure and does not count against the task's retries. Only if no converter frees up for about 40 minutes does the item fail, uncharged, with today's system failure.

Measured on the build machine (2 converters, 30 Word files at once):

- On a quiet machine one conversion took about 4 s, so the last of the 30 starts converting after about a minute.
- On a heavily loaded machine conversions took 15–25 s. The longest wait for a converter was 108 s, and 18 of the 30 files were sent again for a later turn (not a failure). The whole batch then takes several minutes.

So a large Word batch can show "processing" for a few minutes. Keep polling as today.
