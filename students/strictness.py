"""Which strictness level a grading run uses (Epic I-2 push 2; BE-I-03;
owner Q7 A, 2026-12-23).

The most specific setting wins:

1. the request: an optional `strictness` on a grade route, for that run;
2. the assignment (`Assignment.strictness`);
3. the course (`Course.strictness`);
4. the course teacher's default (`users.Settings.default_strictness`);

and then the system default, Standard.

Whose settings: always the teacher of the assignment's course, whoever
starts the run (grade-all, a scheduled run, a school admin or the super
admin). Decided once, at the run's start; a scheduled run keeps a request
level from when it was scheduled and decides the rest when it runs.
"""

from __future__ import annotations

from rest_framework import serializers

from ai_processor.strictness import SYSTEM_DEFAULT, Resolved, StrictnessSource, is_level
from audit.enums import ReasonCode
from AutoGrader.reason_codes import NO_REMEDIATION, CodedError


def requested_level(data):
    """The optional `strictness` of a grade request's body: None when not
    given, the level when it is one, else a coded 400."""
    value = data.get("strictness") if hasattr(data, "get") else None
    if value is None or value == "":
        return None
    if not is_level(value):
        raise CodedError(ReasonCode.INVALID_STRICTNESS, remediation=NO_REMEDIATION)
    return value


def _teacher_default(assignment):
    from users.models import Settings

    course = getattr(assignment, "course", None)
    teacher_id = getattr(course, "teacher_id", None)
    if teacher_id is None:
        return None
    return (
        Settings.objects.filter(user_id=teacher_id)
        .values_list("default_strictness", flat=True)
        .first()
    )


def resolve(assignment, requested=None) -> Resolved:
    """The run's level and where it came from."""
    if is_level(requested):
        return Resolved(requested, StrictnessSource.REQUEST.value)
    level = getattr(assignment, "strictness", None)
    if is_level(level):
        return Resolved(level, StrictnessSource.ASSIGNMENT.value)
    level = getattr(getattr(assignment, "course", None), "strictness", None)
    if is_level(level):
        return Resolved(level, StrictnessSource.COURSE.value)
    level = _teacher_default(assignment)
    if is_level(level):
        return Resolved(level, StrictnessSource.TEACHER_DEFAULT.value)
    return Resolved(SYSTEM_DEFAULT.value, StrictnessSource.SYSTEM_DEFAULT.value)


class StrictnessField(serializers.CharField):
    """A writable level setting (assignment, course, teacher default):
    lenient, standard or strict; null clears it. Anything else is the
    coded 400 INVALID_STRICTNESS, as on the grade routes."""

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_null", True)
        kwargs.setdefault("help_text", SETTING_HELP)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if data is None or data == "":
            return None
        if not is_level(data):
            raise CodedError(ReasonCode.INVALID_STRICTNESS, remediation=NO_REMEDIATION)
        return data


SETTING_HELP = (
    "Optional: lenient, standard or strict; null clears it. How strictly "
    "papers are marked when nothing more specific is set (a grade request's "
    "level, then the assignment's, the course's, the teacher's default; "
    "else standard). Anything else is refused with 400 INVALID_STRICTNESS."
)
