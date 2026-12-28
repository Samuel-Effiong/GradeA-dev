# Frontend note: a teacher changes only the overall score (2026-12-28)

## What changed

The student's feedback object has one new, optional field:
`grade_adjustment_note`, a string.

It is present only when both of these are true:
- the teacher set the overall score by hand (an update-grade with `score`
  and no `question_scores`);
- that total doesn't match the sum of the question scores.

When it doesn't apply, the key is absent (not null, not an empty string).

The text is fixed and written by the server, not by the AI. The owner
approved it on 2026-12-28:

> Your teacher adjusted your overall grade to 10 out of 25. The question
> scores show how each answer was marked, so they may not add up to this
> grade.

## Where it appears

Wherever the student already receives the grading result
(`student_safe_feedback`):

- `GET /students/submissions/{id}/`: `feedback.grade_adjustment_note`
- `GET /assignments/{id}/` (as the student): `performance_summary.grade_adjustment_note`
- the student assignments list: inside each item's `feedback`
- grade history entries and the student data export, in the same place

## What to show

Show the note as plain text near the overall score, for example under the
score line. Render it as text, not HTML.

It may appear alongside refreshed AI feedback. That's expected: the
numbers still differ, so the note stays true.

## What doesn't change

- Students still never receive `manual_override` or any override field.
- The note follows the released grade. A teacher's edit to a published
  paper waits for Publish. The note appears, changes or goes away only when
  that edit is published.
- A later per-question edit makes the scores add up again, and the note
  goes away by itself.
- Teacher screens are unchanged. They already show `manual_override` and
  the score-mismatch review reason.

## Feedback refresh (no frontend change)

`POST submissions/{id}/refresh-feedback/` works as before. After an
overall-only adjustment, the AI is now told that the teacher adjusted the
grade, so the new wording says so instead of guessing. It is never told who
made the change or when.
