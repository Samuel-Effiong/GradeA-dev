"""D/F2: who may read a lesson, decided here alone (plan §4, P0 rows 1, 2).

S1: a teacher reads their own lessons. Department lessons join in S6, through
`departments.access` (this module never reads the departments models). Any
other lesson, a malformed id and a missing lesson all get the same 404, so
an answer never says that someone else's lesson exists.
"""

import uuid

from django.http import Http404

from .models import Lesson, LessonOwnerType

#: Django's wording; H-296 rewords it for the client ("We couldn't find
#: that item. It may have been deleted.").
NOT_FOUND = "No Lesson matches the given query."


def readable_lessons(user):
    """Every lesson `user` may read."""
    return Lesson.objects.filter(owner_type=LessonOwnerType.TEACHER, teacher=user)


def readable_lesson(user, lesson_id):
    """The lesson, if `user` may read it; else the house 404."""
    try:
        pk = (
            lesson_id if isinstance(lesson_id, uuid.UUID) else uuid.UUID(str(lesson_id))
        )
    except (TypeError, ValueError, AttributeError):
        raise Http404(NOT_FOUND) from None
    lesson = readable_lessons(user).filter(pk=pk).first()
    if lesson is None:
        raise Http404(NOT_FOUND)
    return lesson


def editable_lesson(user, lesson_id):
    """The lesson, if `user` may change it. S1: the same as reading."""
    return readable_lesson(user, lesson_id)
