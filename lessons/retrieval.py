"""D/F2 S3: the retrieval interface (BE-D-05, FR-D-05, D-02; plan §7.3).

`retrieve(scope, query=None, tags=None, limit=5)` returns at most MAX_LIMIT
`Snippet`s, each a lesson's id, title, tag names and a plain-text excerpt.
It never returns a whole lesson: each excerpt is cut to EXCERPT_CHARS, and
the excerpts of one result share TOTAL_EXCERPT_CHARS between them, so what
a later prompt can receive is bounded however many lessons match.

The scope is an explicit object the caller builds (`TeacherScope(user)`,
`DepartmentScope(user, department)`), never request input or prompt text.
Who may read what is still `lessons.access`, checked when `retrieve` runs:
a teacher whose membership ended since the scope was built gets nothing.

E4 and H call this later; D builds and tests it and wires neither. A second
corpus (District Standards, D-02) implements `Corpus.search` and is passed
as `corpus=`; the same caps apply to whatever it returns.
"""

import re
from dataclasses import dataclass
from typing import Protocol, Sequence

from django.db.models.functions import Substr

from tags import services as tag_services

from . import access
from .search import TEXT_HEAD_CHARS, text_filter

MAX_LIMIT = 10
EXCERPT_CHARS = 600
TOTAL_EXCERPT_CHARS = 3000
#: The reference lesson's bound, about 1,500 tokens: lesson generation
#: (BE-D-05) and lesson-grounded assignment generation (E4, BE-E-09) share
#: it, through `reference_excerpt`.
REFERENCE_CHARS = 6_000

_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"\w+")


def excerpt(text, query=None, size=EXCERPT_CHARS):
    """Plain text of at most `size` characters, starting a little before the
    first query word found, else at the start."""
    text = _SPACE.sub(" ", text or "").strip()
    if size <= 0:
        return ""
    start = 0
    lowered = text.lower()
    for word in _WORD.findall((query or "").lower()):
        found = lowered.find(word)
        if found >= 0:
            start = max(0, found - size // 4)
            break
    return text[start : start + size].strip()


def reference_excerpt(user, lesson_id):
    """(title, excerpt) of a reference lesson, read as `user` may read it
    (the house 404 otherwise), the excerpt bounded at REFERENCE_CHARS from
    the top of the lesson: its overview, objectives and vocabulary. Lesson
    generation and E4 both call this (BE-E-09: "the same retrieval interface
    as BE-D-05")."""
    lesson = access.readable_lesson(user, lesson_id)
    return lesson.title, excerpt(lesson.content_text, size=REFERENCE_CHARS)


@dataclass(frozen=True)
class TeacherScope:
    """The teacher's own lessons."""

    user: object

    def __post_init__(self):
        if not getattr(self.user, "pk", None):
            raise TypeError("TeacherScope needs a user")


@dataclass(frozen=True)
class DepartmentScope:
    """One department's lessons, as `user` (a live member or the school's
    admin) may see them."""

    user: object
    department: object

    def __post_init__(self):
        if not getattr(self.user, "pk", None):
            raise TypeError("DepartmentScope needs a user")
        if not tag_services._is_department(self.department):
            raise TypeError("DepartmentScope needs a Department")


@dataclass(frozen=True)
class Snippet:
    lesson_id: object
    title: str
    tags: tuple
    excerpt: str


class Corpus(Protocol):
    def search(
        self, scope, query: str | None, tags: Sequence | None, limit: int
    ) -> list[Snippet]:
        """At most `limit` snippets in `scope`; excerpts may be long, since
        `retrieve` cuts them."""


class LessonCorpus:
    """Lessons, the first corpus."""

    def search(self, scope, query, tags, limit):
        if isinstance(scope, TeacherScope):
            lessons = access.own_lessons(scope.user)
        elif access.can_read_department(scope.user, scope.department):
            lessons = access.department_lessons(scope.user, scope.department)
        else:
            return []
        lessons, ranked = text_filter(lessons, query)
        for tag_id in tags or ():
            lessons = lessons.filter(tag_links__tag_id=tag_id)
        order = (
            ("-rank", "-last_edited_at", "id") if ranked else ("-last_edited_at", "id")
        )
        rows = (
            lessons.only("id", "title", "last_edited_at")
            .annotate(text_head=Substr("content_text", 1, TEXT_HEAD_CHARS))
            .order_by(*order)[:limit]
        )
        return [
            Snippet(
                lesson.pk,
                lesson.title,
                tuple(tag.name for tag in lesson.tags()),
                lesson.text_head,
            )
            for lesson in rows
        ]


LESSONS = LessonCorpus()


def retrieve(scope, query=None, tags=None, limit=5, corpus=None):
    """Bounded snippets for `scope` (see the module docstring)."""
    if not isinstance(scope, (TeacherScope, DepartmentScope)):
        raise TypeError("retrieve needs a TeacherScope or a DepartmentScope")
    limit = max(0, min(int(limit), MAX_LIMIT))
    if not limit:
        return []
    found = list((corpus or LESSONS).search(scope, query, tags, limit))[:limit]
    if not found:
        return []
    size = min(EXCERPT_CHARS, TOTAL_EXCERPT_CHARS // len(found))
    return [
        Snippet(s.lesson_id, s.title, tuple(s.tags), excerpt(s.excerpt, query, size))
        for s in found
    ]
