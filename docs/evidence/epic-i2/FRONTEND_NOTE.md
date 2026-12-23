# Grade history: frontend note (Epic I-2 push 1)

Written for: the frontend developer. Backend plan:
[PLAN.md](PLAN.md). All three routes are on the submissions API, tag
"07 Student Submissions" in Swagger.

## What changed

Before a grade is replaced, the backend now keeps a full copy of it. A grade
is replaced by:
- an AI re-grade;
- a teacher's hand edit (update-grade);
- approving a re-grade that was waiting;
- new feedback words (refresh feedback);
- an admin change;
- restoring an earlier grade.

The teacher can look at earlier grades, restore one, and throw away a
re-grade that is waiting for approval.

Nothing else changes. A re-grade of a released grade still waits for
approval, and update-grade still applies at once.

## New field on the submission (teacher responses only)

`result_source`: what produced the current grade. One of:
- `ai_grading`
- `ai_regrade_approved`
- `teacher_edit`
- `admin_edit`
- `restored`
- `unrecorded`: graded before the history existed.

`was_regraded` is unchanged.

## GET `submissions/{id}/grade-history/`

Who can call it:
- the course's teacher;
- the super admin.

Anyone else (a student, a school admin, another teacher) gets 404.

The response is paginated (`count`, `next`, `previous`, `results`), newest
first. Each item is one earlier grade:

- `id`: used to restore it.
- `source`: what produced it. Same values as `result_source`.
- `replaced_by`: what replaced it. One of:
  - `ai_grading`
  - `ai_regrade_held`: a newer re-grade replaced a waiting one
  - `ai_regrade_approved`
  - `teacher_edit`
  - `admin_edit`
  - `feedback_reworded`
  - `discarded`
  - `restored`
- `held_outcome`: `null` unless the grade was a re-grade that waited for
  approval. Otherwise one of:
  - `approved`
  - `replaced_while_held`
  - `discarded`
  - `words_rewritten_while_held`
- `replaced_at`, `replaced_by_user` (an id) and `replaced_by_user_name`. The
  user is null for a scheduled or system run.
- The grade itself, as it was:
  - `score`, `ai_score`, `score_percentage`, `max_points`;
  - `feedback`: the grading result, including per-question scores;
  - `formatted_grade`;
  - `grading_confidence`;
  - `graded_at`, `ai_graded_at`;
  - `needs_review`, `review_reasons`, `review_severity`, `review_tier`;
  - `was_regraded`, `regraded_at`.
- `was_released`: whether the student could see this grade.
- `feedback_edits`: the teacher's feedback edits that were on these words.
  Each has `wording`, `section`, `original`, `edited` and `edited_at`.

All values are codes. The frontend words them. Suggested labels from the
owner's answers:
- "AI grading"
- "Approved AI re-grade"
- "Teacher edit"
- "Admin edit"
- "Restored earlier grade"
- "Before history"
- "Feedback reworded"

## POST `submissions/{id}/grade-history/{entry_id}/restore`

Who can call it: the course's teacher only. No body.

What it does:
- It makes the earlier grade the current one, at once, like a hand edit.
- The current grade and its edits are kept in the history first.
- The earlier grade's own edits come back.
- A released grade's student gets the usual "updated grade" notice.

It returns 200 with the submission, the same shape as update-grade.

Refusals:
- 409 `REGRADE_AWAITING_APPROVAL`: a re-grade is waiting. Publish it or
  discard it first.
- 400 `SUBMISSION_NOT_GRADED`.
- 404: the entry does not belong to this submission, the id is not a
  valid id, or the caller is not the course's teacher.

The restored grade keeps its own `max_points`, the maximum it was marked
out of (shown on each history item). If the assignment's total has changed
since, the restored grade still shows the old maximum; the page may want to
show both before the teacher restores.

No AI call and no credits.

## POST `submissions/{id}/discard-held-result`

Who can call it: the course's teacher only. No body.

What it does:
- It throws away the re-grade waiting for approval and keeps the current
  grade.
- The student sees no change.
- The discarded re-grade is kept in the history with
  `held_outcome=discarded`.

It returns 200 with the submission.

Refusals:
- 409 `NO_HELD_REGRADE` when nothing is waiting.
- 404: the caller is not the course's teacher.

No AI call and no credits.

## New reason code

`NO_HELD_REGRADE` (409). `REGRADE_AWAITING_APPROVAL` gets one more
remediation sentence, for restore. Messages come in the usual coded body.
