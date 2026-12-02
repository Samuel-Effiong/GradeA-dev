"""D/F2: who may read or change a lesson, decided here alone (plan §4, §9).

A teacher reads and changes their own lessons. Department lessons (S6) are
read by the department's live members and the school's admin, through
`departments.access` (this module never reads the departments models), and
only while DEPARTMENTS_ENABLED is on. Q16 B: a department draft is seen by
its author alone, the admin included. Any other lesson, a malformed id and
a missing lesson all get the same 404, so an answer never says that someone
else's lesson exists.

Writes: `check_write` runs inside the write's transaction, after the lesson
row is locked, and takes the membership row's lock (F1's
`can_member_edit(..., lock=True)`), so an admin switching editing off cannot
interleave with the save. A visible lesson the caller may not change is 403
(W10, or L3 for a delete by someone who did not add it, Q11 B); a caller who
has meanwhile lost the department gets the house 404.
"""

import uuid

from django.conf import settings
from django.db.models import Q
from django.http import Http404

from AutoGrader.reason_codes import CodedError
from departments.access import (
    admin_department,
    admin_school_id,
    can_member_edit,
    visible_departments,
)

from .models import Lesson, LessonOwnerType, LessonStatus

#: Django's wording; H-296 rewords it for the client ("We couldn't find
#: that item. It may have been deleted.").
NOT_FOUND = "No Lesson matches the given query."

SURFACE = "lessons"


def _departments_on():
    return bool(getattr(settings, "DEPARTMENTS_ENABLED", False))


def _parse(lesson_id):
    try:
        return (
            lesson_id if isinstance(lesson_id, uuid.UUID) else uuid.UUID(str(lesson_id))
        )
    except (TypeError, ValueError, AttributeError):
        raise Http404(NOT_FOUND) from None


def _seen_drafts(user):
    """Q16 B: published lessons, or the user's own drafts."""
    return Q(status=LessonStatus.PUBLISHED) | Q(created_by_id=user.pk)


def own_lessons(user):
    """The teacher's own lessons (GET /lessons)."""
    return Lesson.objects.filter(owner_type=LessonOwnerType.TEACHER, teacher=user)


def department_lessons(user, department):
    """The lessons of `department` that `user` may see; `department` came
    from `member_department` or `admin_lesson_department`."""
    return Lesson.objects.filter(
        owner_type=LessonOwnerType.DEPARTMENT, department=department
    ).filter(_seen_drafts(user))


def readable_lessons(user):
    """Every lesson `user` may read."""
    mine = Q(owner_type=LessonOwnerType.TEACHER, teacher_id=user.pk)
    if not _departments_on():
        return Lesson.objects.filter(mine)
    shared = Q(
        owner_type=LessonOwnerType.DEPARTMENT,
        department_id__in=visible_departments(user).values("pk"),
    ) & _seen_drafts(user)
    return Lesson.objects.filter(mine | shared)


def readable_lesson(user, lesson_id):
    """The lesson, if `user` may read it; else the house 404."""
    lesson = readable_lessons(user).filter(pk=_parse(lesson_id)).first()
    if lesson is None:
        raise Http404(NOT_FOUND)
    return lesson


def editable_lesson(user, lesson_id):
    """The lesson, if `user` may see it for a change. Whether they may
    actually change it is `check_write`, inside the write."""
    return readable_lesson(user, lesson_id)


def can_read_department(user, department):
    """Is `user` a live member of `department` or its school's admin, right
    now? (The retrieval interface re-checks a scope with this.)"""
    return (
        _departments_on()
        and visible_departments(user).filter(pk=department.pk).exists()
    )


def member_department(user, department_id):
    """A department `user` is a live member of, else the house 404."""
    found = (
        visible_departments(user).filter(pk=_parse(department_id)).first()
        if _departments_on() and admin_school_id(user) is None
        else None
    )
    if found is None:
        raise Http404(NOT_FOUND)
    return found


def reachable_department(user, department_id):
    """A department `user` still reaches (a live member, or the school's
    admin) when a generation task saves into it, else the house 404."""
    found = (
        visible_departments(user).filter(pk=_parse(department_id)).first()
        if _departments_on()
        else None
    )
    if found is None:
        raise Http404(NOT_FOUND)
    return found


def admin_lesson_department(user, department_id):
    """A department of the admin's own school, else the house 404."""
    found = admin_department(user, _parse(department_id)) if _departments_on() else None
    if found is None:
        raise Http404(NOT_FOUND)
    return found


def _may_change(user, department):
    """True for the school's admin; a live member's can_edit (membership
    row locked); 404 for anyone else."""
    if admin_school_id(user) == department.school_id:
        return True
    if (
        not _departments_on()
        or not visible_departments(user).filter(pk=department.pk).exists()
    ):
        raise Http404(NOT_FOUND)
    return can_member_edit(user, department, SURFACE, lock=True)


def check_add(user, department):
    """May `user` add a lesson to `department` (create, upload, copy in)?
    Call inside the write's transaction."""
    if not _may_change(user, department):
        raise CodedError("DEPARTMENT_EDIT_RESTRICTED")


def check_write(user, lesson, *, delete=False):
    """May `user` change (or delete) the locked `lesson`? Call inside the
    write's transaction, after the lesson row is locked."""
    if lesson.owner_type == LessonOwnerType.TEACHER:
        if lesson.teacher_id != user.pk:
            raise Http404(NOT_FOUND)
        return
    if lesson.status != LessonStatus.PUBLISHED and lesson.created_by_id != user.pk:
        raise Http404(NOT_FOUND)  # Q16 B, under the lock
    department = lesson.department
    if not _may_change(user, department):
        raise CodedError("DEPARTMENT_EDIT_RESTRICTED")
    if (
        delete
        and admin_school_id(user) != department.school_id
        and lesson.created_by_id != user.pk
    ):
        raise CodedError("LESSON_DELETE_NOT_ALLOWED")  # Q11 B, draft L3
