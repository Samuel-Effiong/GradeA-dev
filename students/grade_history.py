"""Epic I-2 push 1: the grade history (docs/evidence/epic-i2/PLAN.md, owner
answers of 2026-12-23).

Before a grade is replaced, a full copy of it goes into
`GradeHistoryEntry`: scores, per-question scores (inside `feedback`), all
feedback text, the formatted grade, the review details, its label, what
produced it, and the E3 edits that were on its words (owner Q3 A). The
current grade stays on the submission row (owner Q1 A).

Two steps, so a write that can still be refused records nothing:

* `snapshot(row, ...)` copies the values NOW, before the caller changes the
  row in memory (update-grade takes the held result into the row before
  its refusal checks);
* `write(snapshot, ...)` creates the entry, called by the writer after its
  last refusal, in the same transaction as its save and under the row lock
  it already holds. A rolled-back write leaves no entry.

`record_replaced` does both at once, for writers with nothing to refuse.

Every production writer of a result field is one of the call sites listed
in `students/tests_grade_history_guard.py`, or a site that deliberately
records nothing (reading flags, the review queue): the guard fails on any
other.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import held_hand_edits
from .grading_label import LABEL_FIELDS, STRICTNESS_LABEL_FIELDS

#: The result columns copied, by the same name, from the row (or from the
#: held result) into the entry.
COPIED_FIELDS = (
    "score",
    "ai_score",
    "score_percentage",
    "max_points",
    "feedback",
    "formatted_grade",
    "grading_confidence",
    "graded_at",
    "ai_graded_at",
    "needs_review",
    "review_reasons",
    "review_severity",
    "review_tier",
    "was_regraded",
    "regraded_at",
    *LABEL_FIELDS,
    *STRICTNESS_LABEL_FIELDS,
)


@dataclass(frozen=True)
class Snapshot:
    submission_id: object
    values: dict
    source: str
    was_released: bool
    edits: list


def _edits(submission_id, wording) -> list:
    """The E3 edits on one set of words, as plain data. Never who made
    them (the entry's `replaced_by_user` and the audit log say who acted)."""
    from .models import FeedbackEdit

    return [
        {
            "wording": edit.wording,
            "section": edit.section,
            "original": edit.original,
            "edited": edit.edited,
            "edited_at": edit.edited_at.isoformat() if edit.edited_at else None,
        }
        for edit in FeedbackEdit.objects.filter(
            submission_id=submission_id, wording=wording
        ).order_by("section")
    ]


def _has_a_result(values) -> bool:
    return values.get("graded_at") is not None or values.get("feedback") is not None


def snapshot(row, *, held=False):
    """The result `row` holds now: its released result, or (held=True) its
    held re-grade. None when there is no result to keep (a first grading,
    or nothing held)."""
    from .models import FeedbackWording, GradeSource
    from .services import held_view

    if held:
        if row.pending_result is None:
            return None
        view = held_view(row)
        values = {name: getattr(view, name) for name in COPIED_FIELDS}
        # A held hand edit (owner, 2026-12-23) is the teacher's; any other
        # held result is the AI's own, with no hand edit in it.
        by_hand = held_hand_edits.by_hand(row.pending_result)
        values["was_regraded"] = by_hand
        values["regraded_at"] = row.regraded_at if by_hand else None
        values["graded_at"] = row.pending_graded_at or values["graded_at"]
        return Snapshot(
            submission_id=row.pk,
            values=values,
            source=GradeSource.TEACHER_EDIT if by_hand else GradeSource.AI_GRADING,
            was_released=False,
            edits=_edits(row.pk, FeedbackWording.HELD),
        )
    values = {name: getattr(row, name) for name in COPIED_FIELDS}
    if not _has_a_result(values):
        return None
    return Snapshot(
        submission_id=row.pk,
        values=values,
        source=row.result_source,
        was_released=bool(row.is_published),
        edits=_edits(row.pk, FeedbackWording.RELEASED),
    )


def write(taken, *, replaced_by, actor=None, held_outcome=None):
    """Create the entry for `taken` (a Snapshot, or None: nothing to keep)."""
    from .models import GradeHistoryEntry

    if taken is None:
        return None
    user = actor if getattr(actor, "pk", None) is not None else None
    return GradeHistoryEntry.objects.create(
        submission_id=taken.submission_id,
        source=taken.source,
        held_outcome=held_outcome,
        replaced_by=replaced_by,
        replaced_by_user=user,
        was_released=taken.was_released,
        feedback_edits=taken.edits,
        **{
            name: value
            for name, value in taken.values.items()
            if name != "grading_confidence" or value is not None
        },
    )


def record_replaced(row, *, replaced_by, actor=None, held=False, held_outcome=None):
    """snapshot + write, for a writer that refuses nothing after this."""
    return write(
        snapshot(row, held=held),
        replaced_by=replaced_by,
        actor=actor,
        held_outcome=held_outcome,
    )
