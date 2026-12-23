"""Epic E3: the teacher-facing sentences of feedback editing, word for word
as the owner approved them on 2026-12-22 (PLAN §11, W1-W9). W10-W12 are
the page's own (the re-grade warning, the "AI-generated, edited by you"
mark and the zero-credit label); the server sends none of them.

No new wording without the SM's or the owner's approval.
"""

#: W1. The paper isn't graded.
NOT_GRADED = "This submission hasn't been graded yet, so there is no feedback to edit."
#: W2. The written feedback isn't ready.
NOT_READY = "The feedback for this submission isn't ready yet. Try again in a moment."
#: W3. New feedback is being written.
BEING_REWRITTEN = (
    "New feedback is being written for this submission. Wait for it to "
    "finish, then make your changes."
)
#: W4. Someone else saved first, or the feedback changed.
EDIT_CONFLICT = (
    "This feedback has changed since you opened it. Reload to see the latest "
    "version, then make your changes again."
)
#: W5. The page didn't say which version it edited.
VERSION_REQUIRED = "This feedback may have changed. Reload it and try again."
#: W6. A part that can't be edited.
SECTION_NOT_EDITABLE = "This part of the feedback can't be edited."
#: W7. Text too long.
TOO_LONG = "This text is too long. Keep it under {limit} characters."
#: W8. Too many lines.
TOO_MANY_LINES = "This list is too long. Keep it to {limit} lines or fewer."
#: W9. Before refreshing edited feedback: the 409 a refresh gets without
#: the teacher's confirmation.
HAS_EDITS = (
    "You've edited this feedback. Refreshing it will replace your changes "
    "with new AI feedback, and your changes will be lost."
)
