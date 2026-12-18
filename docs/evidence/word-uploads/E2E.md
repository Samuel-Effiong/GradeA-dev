# Word uploads: local end-to-end run (2026-12-18)

Code 4485c678e. Real gunicorn server and real Celery worker (gevent, concurrency 200, as on staging) over HTTP; real LibreOffice 26.8.3 in its sandbox; real AI. A fresh local database and local Redis only: the run's settings refused to start unless both were on 127.0.0.1, and no connection to a remote database or Redis was open during the run. No email or Stripe call could be made. Made-up teachers, students and work only.

Test files: Word documents made for the run, each with a table, an equation and a picture (a chart in the quiz; in the answers, answer 3 exists only as text inside a picture). PDF copies of three of them for comparison.

## Routes

1. Teacher, `POST assignments/upload` (.docx): PASS. 201 in 34 s, 4 questions, 20 points, equation as LaTeX.
2. Teacher, `POST assignments/upload-async` (.docx), polled: PASS. Completed in 39 s; 4 questions, Q1 kept its table as HTML.
3. Teacher, `POST submissions/{id}/batch-upload`, 3 .docx + 1 PDF: PASS. 202, all 4 accepted and completed within 30 s; each matched to the right student.
4. Student, `POST submissions/{id}/upload` (.docx): PASS. 201 in 23 s.
5. Student, `POST submissions/{id}/upload-async` (.docx), polled: PASS. Completed in 26 s.
6. Credit estimate `submissions-credit-estimate`, files to ready to confirm to finished: PASS for both kinds.
   - Answer papers: ready in 6.7 s, 1 page, estimate 13-19 credits; confirmed, completed; charged 13.4.
   - Assignment files: ready in 8.2 s, 2 pages, estimate 19-28; confirmed, completed; charged 22.1.
7. Grading, Word vs PDF of the same document: PASS (see the comparison below).

## What survived the conversion

- Table: the answer table's rows (Day 9 10.1, Day 1 3.7, Growth 6.4 cm) were read in every Word submission.
- Equation: read as `$x = \sqrt{4 \times 9} = 6$` in every Word submission; the quiz's `$$\frac{x^2}{4} = 9$$` in every assignment.
- Picture: answer 3, which exists only inside a picture, was read in full ("Tuesday had the most visitors. There were 19 of them.") in every Word submission; the quiz's chart gave the model answer "Tuesday, 19 visitors".

## Word vs PDF of the same document

| | Word | PDF |
|---|---|---|
| Assignment: pages sent to the AI | 2 | 2 |
| Assignment: questions, points | 4, 20 | 4, 20 |
| Assignment: model answers | same 4 | same 4 |
| Assignment: credits charged | 21.2 | 21.2 |
| Answers: pages, answers read | 1, 4 | 1, 4 |
| Answers: credits charged | 13.6 | 13.3 |
| Grade | 20/20 | 20/20 |
| Grading: credits charged (2 calls each) | 26.1 | 26.0 |

Difference, AI variance: the one-file Word assignment put Q1's table only in the marking guide, not in the question text; the PDF and the background Word upload put it in the question text.

## Refusals (student one-file route; credits, holds and AI calls unchanged for every one)

| File | Status | Code | Message |
|---|---|---|---|
| .doc | 415 | FILE_TYPE_UNSUPPORTED | "old_src.doc is a DOC file, which isn't supported. Accepted types: PDF, Word (.docx), JPEG, PNG, GIF, WebP." |
| .docm | 415 | FILE_TYPE_UNSUPPORTED | "macro.docm is a DOCM file, which isn't supported. Accepted types: PDF, Word (.docx), JPEG, PNG, GIF, WebP." |
| damaged .docx | 422 | FILE_UNREADABLE | "We couldn't read damaged.docx. It may be damaged, password-protected or incomplete." |
| password-protected .docx | 422 | FILE_UNREADABLE | "We couldn't read locked.docx. It may be damaged, password-protected or incomplete." |
| blank .docx | 422 | SUBMISSION_EMPTY | "blank.docx has no student answers to grade." |
| over 10 MB | 413 | FILE_TOO_LARGE | "huge.docx is 11.0 MB and the limit is 10 MB." |
| WORD_UPLOADS_ENABLED=false (a second server): good, damaged and blank .docx | 415 | FILE_TYPE_UNSUPPORTED | "answers_ada.docx is a DOCX file, which isn't supported. Accepted types: PDF, JPEG, PNG, GIF, WebP." (the same shape for each) |
| Switched off, credit estimate | file REFUSED | FILE_TYPE_UNSUPPORTED | (no message on the file) |

## Other checks

- Cloudinary keeps the original .docx: a file parked for credits was read back from Cloudinary: byte-identical to the upload, sha256 matched, it opens (1 table, 1 picture). Accepted items' files were deleted on success, as designed.
- New log lines: `word sandbox: abi=8 netns=yes ready=yes ...` (once) and `word conversion: N bytes in, N bytes out, N s` (10). No file or student name in any of them.
- No conversion work folder left in /tmp (only the empty slot-lock files, which are meant to stay).
- Conversion time and memory: see the 30-file measurement in the commit 4485c678e message.

## Finding (not part of this change)

- LOW, existing: the worker's Celery log line for `classrooms.tasks.student_summary_async` prints the task's whole return value, which holds the student's full name and the AI summary of their work. It is Celery's "Task ... succeeded" INFO line, so it appears wherever the worker logs at INFO.

## Cost and cleanup

- AI: 20 calls, $0.29 (cap $2).
- Cleanup: the one Cloudinary file still kept (a parked item) was deleted by its id after listing the run's folder; the folder is empty. The server and worker were stopped, the local database dropped and Redis database 13 flushed.
