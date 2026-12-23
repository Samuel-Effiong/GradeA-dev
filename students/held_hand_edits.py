"""A hand grade edit of a published paper waits for Publish (owner,
2026-12-23), as an AI re-grade does (H-279).

students/views.py update_grade makes the edit on a copy of the paper's
result (the held one if one waits, else the released one) and saves it as
the held result, through the same `pending_result` an AI re-grade uses.
This module holds the pieces that write nothing to the paper's row: the
held payload, the "same numbers as released" test (SM Q2) and the audit
event. The write itself stays in update_grade, the recorder the grade
history guard knows (students/tests_grade_history_guard.py).
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from django.core.serializers.json import DjangoJSONEncoder

#: The audit event's `source` for a hand edit saved as the held result, and
#: for one that brought a hand-only hold back to the released numbers.
HELD_EDITED = "held_grade_edited"
HELD_CLEARED = "held_grade_cleared"


def by_hand(pending_result) -> bool:
    """Whether the held result carries a teacher's hand edit."""
    from .models import GradeSource

    return isinstance(pending_result, dict) and (
        pending_result.get("result_source") == GradeSource.TEACHER_EDIT
    )


def on_ai_regrade(pending_result) -> bool:
    """Whether an AI re-grade lies under the held result: one is held and
    no hand edit made it, or the hand edit was made on one."""
    if pending_result is None:
        return False
    if not by_hand(pending_result):
        return True
    return bool(pending_result.get("on_ai_regrade", True))


def payload(edited, *, on_ai: bool) -> dict:
    """The held result for `edited` (the in-memory copy update_grade
    changed), as JSON, as _hold_if_released stores an AI one, marked as the
    teacher's (owner ruling 2)."""
    from .models import GradeSource
    from .services import HELD_RESULT_FIELDS

    values = {name: getattr(edited, name) for name in HELD_RESULT_FIELDS}
    values["result_source"] = GradeSource.TEACHER_EDIT
    values["on_ai_regrade"] = on_ai
    return json.loads(json.dumps(values, cls=DjangoJSONEncoder))


def _number(value):
    try:
        return None if value is None else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _question_scores(feedback) -> dict:
    evaluations = (
        feedback.get("question_evaluations") if isinstance(feedback, dict) else None
    )
    if not isinstance(evaluations, list):
        return {}
    return {
        str(evaluation.get("question_number")): _number(
            evaluation.get("score_awarded", evaluation.get("points_awarded"))
        )
        for evaluation in evaluations
        if isinstance(evaluation, dict)
    }


def numbers(row) -> tuple:
    """The grade's numbers: total, percentage, maximum and each question's
    score. What "back to the released values" compares (owner ruling 6)."""
    return (
        _number(row.score),
        _number(row.score_percentage),
        _number(row.max_points),
        _question_scores(row.feedback),
    )


def question_changes(released, held) -> tuple[dict, dict]:
    """(before, after) of the questions whose score differs between the
    released row and the held one being released, keyed and written as
    update-grade's audit writes them (owner 2026-12-02, Q4 = B): numbers
    only. Publish of a held hand edit records them on its GRADE_CHANGE, the
    save that changes the grade."""
    from .question_scores import _key, _stored_score, number

    def scores(feedback):
        evaluations = (
            feedback.get("question_evaluations") if isinstance(feedback, dict) else None
        )
        return {
            _key(evaluation.get("question_number")): _stored_score(evaluation)
            for evaluation in evaluations or []
            if isinstance(evaluation, dict)
        }

    old, new = scores(released.feedback), scores(held.feedback)
    before, after = {}, {}
    for key, score in new.items():
        if score is None or old.get(key) is None or old[key] == score:
            continue
        before[str(key)] = number(old[key])
        after[str(key)] = number(score)
    return before, after


def emit(row, actor, source) -> None:
    """One GRADE_CHANGE, ids only, as discard_pending writes: the released
    grade did not change, the held one did."""
    from audit.emitter import emit as emit_event
    from audit.enums import AuditAction, AuditOutcome

    emit_event(
        AuditAction.GRADE_CHANGE,
        actor=actor,
        target_type="StudentSubmission",
        target_id=row.pk,
        outcome=AuditOutcome.SUCCESS,
        metadata={
            "assignment_id": str(row.assignment_id),
            "student_id": str(row.student_id),
            "source": source,
        },
        touches_student_record=True,
    )
