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
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Case, DateTimeField, F, When
from django.db.models.fields.json import KT
from django.db.models.functions import Cast

#: The audit event's `source` for a hand edit saved as the held result, and
#: for one that brought a hand-only hold back to the released numbers.
HELD_EDITED = "held_grade_edited"
HELD_CLEARED = "held_grade_cleared"

#: Where a held hand edit keeps the `regraded_at` the row had before it
#: (null: none). The row's own is the edit's time while it is held, for the
#: formatting task's guard (H-145); the released grade's is this one (owner,
#: 2026-12-31: a held edit does not make the AI summary out of date). A hold
#: made before that day, or by an AI re-grade, has no such key. Internal:
#: never sent (students/serializers.py TeacherPendingResultField).
RELEASED_REGRADED_AT = "released_regraded_at"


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


def keeps_released_time(pending_result) -> bool:
    """Whether the held result carries the released grade's regrade time. A
    saved null counts: that grade was never changed by hand."""
    return isinstance(pending_result, dict) and RELEASED_REGRADED_AT in pending_result


def released_regraded_at(row):
    """When the grade `row` has released was last changed by hand, or None.
    released_regraded_at_sql is the same rule in a query."""
    if not keeps_released_time(row.pending_result):
        return row.regraded_at
    saved = row.pending_result[RELEASED_REGRADED_AT]
    return None if saved is None else datetime.fromisoformat(saved)


def released_regraded_at_sql():
    """released_regraded_at of a submission, in SQL."""
    return Case(
        When(
            pending_result__has_key=RELEASED_REGRADED_AT,
            then=Cast(KT(f"pending_result__{RELEASED_REGRADED_AT}"), DateTimeField()),
        ),
        default=F("regraded_at"),
        output_field=DateTimeField(),
    )


def payload(edited, *, on_ai: bool, regraded_at) -> dict:
    """The held result for `edited` (the in-memory copy update_grade
    changed), as JSON, as _hold_if_released stores an AI one, marked as the
    teacher's (owner ruling 2). `regraded_at`: the released grade's, kept."""
    from .models import GradeSource
    from .services import HELD_RESULT_FIELDS

    values = {name: getattr(edited, name) for name in HELD_RESULT_FIELDS}
    values["result_source"] = GradeSource.TEACHER_EDIT
    values["on_ai_regrade"] = on_ai
    # As text, whole: the encoder cuts a time to milliseconds, and the time
    # put back must be the released stamp's exactly (services.take_held_result).
    values[RELEASED_REGRADED_AT] = regraded_at.isoformat() if regraded_at else None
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
