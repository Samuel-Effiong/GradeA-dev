# Frontend note: a hand grade change on a published paper waits for Publish

Owner ruling of 2026-12-23. Backend branch `task/held-manual-edits`.

## What changed

`PATCH submissions/{id}/update-grade/` (total `score`, `question_scores`, or both):

| Paper | What happens |
|---|---|
| Not published | As before: the change is the grade at once. |
| Published | The change is saved as a change **waiting for Publish**. The student does not see it, and is not emailed, until the teacher publishes. |

This is the same "waiting" state an AI re-grade of a published paper already uses (H-279). The page can show both the same way.

## Reading the reply (and the submission detail)

| Field | Meaning while a change waits |
|---|---|
| `score`, `score_percentage`, `max_points` | The **previous** (released) grade: what the student sees now. |
| `question_breakdown[].score_awarded` | The **previous** score of each question. |
| `pending_result` | The **waiting** grade. Not null while a change waits. |
| `pending_result.score`, `pending_result.score_percentage` | The waiting total and percentage. |
| `pending_result.feedback.question_evaluations[].score_awarded` | The waiting score of each question. |
| `pending_result.result_source` | `"teacher_edit"` when the waiting grade has a teacher's hand change in it. Absent for an unedited AI re-grade. |
| `pending_result.on_ai_regrade` | `true` when the hand change was made on a waiting AI re-grade (its new AI words are in it too). |
| `pending_graded_at` | Not null while a change waits. |
| `has_pending_regrade` (assignment lists) | `true` while a change waits, whether AI or hand. |

To show "what changed", compare `score` with `pending_result.score`, and each `question_breakdown[]` score with the same question in `pending_result.feedback.question_evaluations[]`.

## What the teacher can do next

- **Publish** (`POST submissions/{id}/publish/`, or publish-all on the assignment) releases the waiting grade. The student gets the "Updated grade" email once. The grade then shows `result_source: "teacher_edit"`.
- **Discard** (`POST submissions/{id}/discard-held-result/`) throws the waiting change away; the previous grade stays.
- **Change it again**: another update-grade changes the waiting grade; it still waits.
- **Change it back**: if a hand-only change is set back to exactly the previous numbers, the waiting change is cleared (`pending_result` becomes null). No email.

While a change waits, `refresh-feedback` answers 409 `REGRADE_AWAITING_APPROVAL`: "This submission has a re-grade waiting for your approval." / "Publish it or discard it, then refresh the feedback."

## Unchanged

- A hand change is free (no credits) and runs no AI. The AI's feedback wording and the teacher's feedback edits are kept and carry over at Publish.
- The student's page, averages, reports and summaries keep the previous grade until Publish.
- Refusals (400s) are as before; a refused change creates no waiting change.

## Suggested UI (wording is the frontend's, with owner approval)

- After a hand change on a published paper, show the paper as waiting for Publish, with the previous and new score side by side, and the existing Publish and Discard actions.
