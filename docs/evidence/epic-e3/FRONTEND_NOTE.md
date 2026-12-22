# Epic E3: editing the AI feedback (frontend note)

For the frontend team. The backend is built (plan: `docs/evidence/epic-e3/PLAN.md`
on `plan/e3`). Full request and reply shapes are in Swagger, tag
"07 Student Submissions".

## Routes (the course's teacher only, no AI credits)

- `GET /api/v1/submissions/{id}/feedback-edits` returns `wording`,
  `can_edit` and `sections`. Each section has `section`, `kind` (`text` or
  `lines`), `original` (the AI's words), `shown` (what the student sees),
  `edited` and `edited_at`. Keep the `ETag` header.
- `PATCH` on the same path, with header `If-Match: <ETag>`. Body:
  `{"edits": [{"section": "...", "text": "..."}, {"section": "...", "lines": ["..."]}]}`.
  It is all or nothing. Sending the AI's own words for a section removes its
  edit. Limits: 5,000 characters per text, 20 lines per list, 1,000
  characters per line.
- `POST .../feedback-edits/revert`, with header `If-Match: <ETag>`. Body:
  `{"sections": ["..."]}` or `{"all": true}`. The AI's words show again. A
  reverted edit can't be brought back.
- Both writes return the GET reply with a new `ETag`.

## Sections

Each question has `question:<n>:narrative`, `question:<n>:feedback_for_student`,
`question:<n>:strengths` and `question:<n>:areas_for_improvement`. The rest
are `overall:performance_narrative`, `overall:grade_tier_context`,
`general:strengths`, `general:areas_for_improvement` and
`recommendations:for_student`. Show the parts in the order the GET lists
them. A part can be left empty.

## Errors (the message is in the error body; show it as is)

| Status | reason_code | When |
|---|---|---|
| 400 | SUBMISSION_NOT_GRADED | not graded |
| 409 | FEEDBACK_NOT_READY | the written feedback isn't ready |
| 409 | FEEDBACK_BEING_REWRITTEN | new feedback is being written (`can_edit` is false) |
| 428 | FEEDBACK_VERSION_REQUIRED | no `If-Match` |
| 412 | FEEDBACK_EDIT_CONFLICT | changed since the page loaded: reload |
| 400 | FEEDBACK_SECTION_NOT_EDITABLE | unknown part |
| 400 | FEEDBACK_EDIT_TOO_LONG | over a limit |

## What the page must do

- **Refresh feedback:** a refresh replaces the edits. When the submission
  has edits, show W9 first: "You've edited this feedback. Refreshing it will
  replace your changes with new AI feedback, and your changes will be lost."
  On confirm, send `POST .../refresh-feedback` with `{"replace_edits": true}`.
  Without it, the request gets 409 FEEDBACK_HAS_EDITS.
- **Re-grade:** a re-grade also replaces the edits. When the submission has
  edits, show W10 before re-grading: "You've edited this feedback.
  Re-grading will replace your changes with new AI feedback, and your
  changes will be lost." The backend doesn't check this one.
- **Edited mark:** on an edited part, show W11, "AI-generated, edited by you".
- **Zero-credit label:** W12, "Editing feedback uses no AI credits."
- **Plain text:** show feedback as text, never as HTML.
- **`feedback_edited`:** the teacher's submission detail has this true or
  false field. Use it to decide whether to show W9 or W10.
- **Re-grade waiting for approval:** the GET says `"wording": "held"`, and
  the edits apply to the waiting feedback. The student keeps seeing the
  current edited text until the teacher approves. On approval the old edits
  are replaced by those made on the waiting feedback.
- **Students:** they receive the edited text in their usual fields
  (`formatted_grade`, `feedback`). Nothing tells them it was edited (owner Q4).
