"""Epic C1: the tag service, the only code that writes tags and their links
(plan 11 §3.3). D/F2 C2 adds department tags (FR-C-02, A3) and merge
(BE-C-05).

Every read and write of tags and links runs inside `zero_credit_scope`
(FR-B-10). Each change records its own audit event (FR-A-01), with ids,
counts and the type label only, never a tag's name (audit/metadata.py),
just after the scope closes and inside the same transaction (see _audit).
An event on a department tag also carries the department and its school.

A tag's scope is its owner: one teacher, or one department. Rename, merge
and the name rules work inside one scope; nothing crosses scopes except
`resolve_in_scope`, which copies by type and name (by lesson for a LESSON
tag).

C3 LESSON tags (plan team/PLAN_C3_E4_2026-12-03.md §3.1-§3.4): one per scope
per lesson, made by `get_or_create_lesson_tag`, named after the lesson
(`sync_lesson_title`), never renamed by hand, removed with the lesson
(`unlink_lessons`). A department's points at one of its published lessons
only, and `visible_to` hides one whose lesson went back to draft from all but
the lesson's creator.

Races (plan 11 §5.3, Gate 3):
* Two callers creating the same tag: the database's unique key decides,
  and the loser re-reads the winner's row (one row, one id for everyone).
* A delete or merge racing an attach: both lock the tag row first. If the
  delete or merge goes first, the attach finds no tag ("not found"); if the
  attach goes first, the count no longer matches the preview and is
  refused (TAG_CHANGED_SINCE_CHECK). A link to a deleted tag can't happen.
"""

import logging
import uuid
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404

from assignments.models import Assignment
from audit.emitter import emit
from audit.enums import AuditAction
from AutoGrader.reason_codes import CodedError
from billing.zero_credit import register_zero_credit_operations, zero_credit_scope
from classrooms.models import Course

from .models import AssignmentTag, LinkSource, OwnerType, Tag, TagType
from .normalize import clean_lesson_tag_name, clean_tag_name

logger = logging.getLogger(__name__)

#: Django's own wording, which H-296 rewords for the client as "We couldn't
#: find that item. It may have been deleted." (users/exceptions.py): the same
#: text whether the tag never existed or is another teacher's.
NOT_FOUND = "No Tag matches the given query."

#: FR-C-04 allows several tags per assignment; this bounds one set.
MAX_TAGS_PER_ASSIGNMENT = 50

register_zero_credit_operations(
    "tag.get_or_create",
    "tag.rename",
    "tag.impact",
    "tag.delete",
    "tag.merge",
    "tag.set_assignment_tags",
    "tag.resolve_in_scope",
    "tag.department_move",
    "tag.lesson_get_or_create",
    "tag.lesson_title_sync",
    "tag.lesson_unlink",
    "tag.course_subject",
)

#: C3, Q4 A: the attribute a copy path sets on the item it made, and the
#: reply and event key: how many LESSON tags it dropped.
LESSON_TAGS_DROPPED = "lesson_tags_dropped"

#: The tag types a teacher names by typing (C1). LESSON tags are named by
#: their lesson.
NAMED_TYPES = (TagType.SUBJECT, TagType.UNIT)


# --- the kinds of item a tag is linked to ------------------------------------


@dataclass(frozen=True)
class LinkKind:
    """A link table: its model (with a `tag` foreign key) and the column
    naming the item it links."""

    model: type
    item_field: str


#: One entry per link table. Lessons (S1) and library entries (S7) add theirs
#: with `register_link`; impact, merge and the department move then cover
#: them with no other change.
_LINKS: dict[str, LinkKind] = {"assignment": LinkKind(AssignmentTag, "assignment_id")}


def register_link(key, model, item_field):
    if key in _LINKS:
        raise ValueError(f"tag link {key!r} is already registered")
    _LINKS[key] = LinkKind(model, item_field)


def _link_kinds():
    return [_LINKS[key] for key in sorted(_LINKS)]


def _link_count(tag_id):
    return sum(
        kind.model.objects.filter(tag_id=tag_id).count() for kind in _link_kinds()
    )


def with_usage_count(queryset):
    """Annotate `usage_count`: how many items carry each tag, every link
    table counted (one subquery each, no query per row)."""
    terms = []
    for kind in _link_kinds():
        per_tag = (
            kind.model.objects.filter(tag_id=OuterRef("pk"))
            .order_by()
            .values("tag_id")
            .annotate(n=Count("pk"))
            .values("n")
        )
        terms.append(Coalesce(Subquery(per_tag, output_field=IntegerField()), 0))
    return queryset.annotate(usage_count=sum(terms[1:], terms[0]))


def _has_source(model):
    return any(field.name == "source" for field in model._meta.fields)


def _move_links(old, kept):
    """Point every link of `old` at `kept`. An item carrying both keeps one
    link; if either was USER it is USER, so `backfill_topic_tags --reverse`
    never strips a tag the teacher chose."""
    for kind in _link_kinds():
        model, item = kind.model, kind.item_field
        on_kept = model.objects.filter(tag_id=kept.pk).values(item)
        shared = model.objects.filter(tag_id=old.pk, **{f"{item}__in": on_kept})
        if _has_source(model):
            chosen = shared.filter(source=LinkSource.USER).values(item)
            model.objects.filter(tag_id=kept.pk, **{f"{item}__in": chosen}).update(
                source=LinkSource.USER
            )
        shared.delete()
        model.objects.filter(tag_id=old.pk).update(tag_id=kept.pk)
    # Not links, so never counted: the courses whose subject is `old`. Before
    # `old` is deleted, or SET_NULL would empty them.
    Course.objects.filter(subject_tag_id=old.pk).update(subject_tag_id=kept.pk)


# --- scopes, events and refusals ----------------------------------------------


def _is_department(owner):
    """Is `owner` a Department? By label: tags never import the departments
    models (departments.tests_guards: only departments.access reads them)."""
    return (
        getattr(getattr(owner, "_meta", None), "label", "") == "departments.Department"
    )


def _scope_of(tag):
    return (tag.owner_type, tag.teacher_id, tag.department_id)


def _scope_filter(tag):
    return {
        "owner_type": tag.owner_type,
        "teacher_id": tag.teacher_id,
        "department_id": tag.department_id,
    }


def _department_fields(tag):
    """The event fields that place a department tag's event."""
    if tag.department_id is None:
        return {}
    return {"department_id": tag.department_id, "school_id": tag.department.school_id}


def _audit(action, tag, actor, **fields):
    """Record the event after the operation's zero-credit scope has closed,
    inside the same transaction (a rollback removes both). This placement is
    a choice: the scope covers the tag work alone. Since H-299, billing's
    append-only guard exempts AuditEvent, so an event written inside a scope
    is stored as well (it was dropped before that fix)."""
    emit(
        action,
        actor=actor,
        target_type="Tag",
        target_id=tag.pk,
        **_department_fields(tag),
        **fields,
    )


def _check_type(tag_type):
    if tag_type not in NAMED_TYPES:
        raise ValueError(f"not a C1 tag type: {tag_type!r}")
    return TagType(tag_type)


def _name_taken(existing):
    """D6, SM ruling (i): the existing tag's type label and stored spelling.
    A department's clash says so (T3)."""
    tag_type = TagType(existing.tag_type)
    code = (
        "DEPARTMENT_TAG_NAME_TAKEN"
        if existing.owner_type == OwnerType.DEPARTMENT
        else "TAG_NAME_TAKEN"
    )
    return CodedError(
        code,
        params={"tag_type": tag_type.value, "name": existing.name},
        display={"tag_type": tag_type.label},
    )


# --- create -------------------------------------------------------------------


def _get_or_create(owner, actor, tag_type, name):
    with zero_credit_scope("tag.get_or_create"):
        tag_type = _check_type(tag_type)
        display, key = clean_tag_name(name)
        if _is_department(owner):
            scope = {"owner_type": OwnerType.DEPARTMENT, "department": owner}
        else:
            scope = {"owner_type": OwnerType.TEACHER, "teacher": owner}
        scope.update(tag_type=tag_type, normalized_name=key)
        existing = Tag.objects.filter(**scope).first()
    if existing is not None:
        return existing, False
    try:
        with transaction.atomic():
            with zero_credit_scope("tag.get_or_create"):
                tag = Tag.objects.create(
                    **scope,
                    name=display,
                    created_by_id=actor.pk if actor is not None else None,
                )
            _audit(
                AuditAction.TAG_CREATE,
                tag,
                actor,
                metadata={"tag_type": tag_type.value},
            )
    except IntegrityError:
        # Another caller created it first: theirs is the tag.
        with zero_credit_scope("tag.get_or_create"):
            return Tag.objects.get(**scope), False
    return tag, True


def get_or_create_tag(teacher, tag_type, name):
    """Return `(tag, created)`. A name that normalizes to one of the
    teacher's tags of this type reuses it (the first spelling wins)."""
    return _get_or_create(teacher, teacher, tag_type, name)


def get_or_create_department_tag(actor, department, tag_type, name):
    """The department's tag of this type and name, made if needed. The
    caller has checked that `actor` may change the department's tags."""
    return _get_or_create(department, actor, tag_type, name)


# --- LESSON tags (C3) ------------------------------------------------------------


def _lessons():
    # Lazily: lessons import the tag models and this service.
    from lessons import access as lesson_access
    from lessons.models import Lesson, LessonOwnerType, LessonStatus

    return lesson_access, Lesson, LessonOwnerType, LessonStatus


def _department_may_point_at(department, lesson):
    """A department's LESSON tag points at a published lesson of that
    department only, never at a member's draft (§3.1, Fixer point 4)."""
    _, _, owner_types, statuses = _lessons()
    return (
        lesson.owner_type == owner_types.DEPARTMENT
        and lesson.department_id == department.pk
        and lesson.status == statuses.PUBLISHED
    )


def _teacher_may_read(teacher, lesson_id):
    lesson_access, *_ = _lessons()
    return lesson_access.readable_lessons(teacher).filter(pk=lesson_id).exists()


def _lesson_for(owner, actor, lesson_id):
    """The lesson `owner` may point a new LESSON tag at, else the house 404:
    for a teacher, a lesson they can read; for a department, one of its own
    published lessons (the caller has reached the department)."""
    lesson_access, lessons, _, _ = _lessons()
    if _is_department(owner):
        lesson = lessons.objects.filter(pk=lesson_access._parse(lesson_id)).first()
        if lesson is None or not _department_may_point_at(owner, lesson):
            raise Http404(NOT_FOUND)
        return lesson
    return lesson_access.readable_lesson(owner, lesson_id)


def get_or_create_lesson_tag(owner, actor, lesson_id):
    """Return `(tag, created)`: `owner`'s LESSON tag for the lesson (a
    teacher or a Department), made if needed. `actor` is who asked (for a
    department, the caller has checked they may change its tags)."""
    with zero_credit_scope("tag.lesson_get_or_create"):
        lesson = _lesson_for(owner, actor, lesson_id)
        if _is_department(owner):
            scope = {"owner_type": OwnerType.DEPARTMENT, "department": owner}
        else:
            scope = {"owner_type": OwnerType.TEACHER, "teacher": owner}
        scope.update(tag_type=TagType.LESSON, lesson=lesson)
        existing = Tag.objects.filter(**scope).first()
    if existing is not None:
        return existing, False
    display, key = clean_lesson_tag_name(lesson.title, lesson.pk)
    try:
        with transaction.atomic():
            with zero_credit_scope("tag.lesson_get_or_create"):
                tag = Tag.objects.create(
                    **scope,
                    name=display,
                    normalized_name=key,
                    created_by_id=actor.pk if actor is not None else None,
                )
            _audit(
                AuditAction.TAG_CREATE,
                tag,
                actor,
                metadata={
                    "tag_type": TagType.LESSON.value,
                    "lesson_id": str(lesson.pk),
                },
            )
    except IntegrityError:
        with zero_credit_scope("tag.lesson_get_or_create"):
            return Tag.objects.get(**scope), False
    return tag, True


def visible_to(queryset, user):
    """`queryset` of tags without the department LESSON tags `user` may not
    see: one whose lesson is no longer published, unless `user` created
    that lesson (§3.1 read rule; the lesson can go back to draft)."""
    _, _, _, statuses = _lessons()
    hidden = (
        Q(owner_type=OwnerType.DEPARTMENT, tag_type=TagType.LESSON)
        & ~Q(lesson__status=statuses.PUBLISHED)
        & ~Q(lesson__created_by_id=getattr(user, "pk", None))
    )
    return queryset.exclude(hidden)


def sync_lesson_title(lesson):
    """After a lesson's title or status changes (inside its save): the
    LESSON tags whose owner can read the lesson now take its title; any
    other keeps the last title its owner saw (§3.1, Q5 note)."""
    _, _, _, statuses = _lessons()
    display, key = clean_lesson_tag_name(lesson.title, lesson.pk)
    with zero_credit_scope("tag.lesson_title_sync"):
        tags = list(
            Tag.objects.select_for_update()
            .filter(lesson_id=lesson.pk)
            .exclude(name=display, normalized_name=key)
            .order_by("pk")
        )
        changed = []
        for tag in tags:
            if tag.owner_type == OwnerType.DEPARTMENT:
                reads = lesson.status == statuses.PUBLISHED
            else:
                reads = _teacher_may_read(tag.teacher, lesson.pk)
            if reads:
                changed.append(tag.pk)
        if changed:
            course_ids = list(
                AssignmentTag.objects.filter(tag_id__in=changed)
                .values_list("assignment__course_id", flat=True)
                .distinct()
            )
            Tag.objects.filter(pk__in=changed).update(name=display, normalized_name=key)
    if changed:
        _refresh_assignment_lists(course_ids=course_ids)
    return len(changed)


def lesson_tag_link_count(lesson_ids):
    """How many items carry a LESSON tag of these lessons, every scope and
    link table counted, with those tags locked (the delete's count)."""
    with zero_credit_scope("tag.lesson_unlink"):
        ids = list(
            Tag.objects.select_for_update()
            .filter(lesson_id__in=list(lesson_ids))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        return sum(
            kind.model.objects.filter(tag_id__in=ids).count() for kind in _link_kinds()
        )


def unlink_lessons(lesson_ids):
    """Remove every LESSON tag of these lessons, in every scope, with their
    links; never an item. Returns how many links went."""
    with zero_credit_scope("tag.lesson_unlink"):
        tags = Tag.objects.select_for_update().filter(lesson_id__in=list(lesson_ids))
        ids = list(tags.order_by("pk").values_list("pk", flat=True))
        if not ids:
            return 0
        count = sum(
            kind.model.objects.filter(tag_id__in=ids).count() for kind in _link_kinds()
        )
        course_ids = list(
            AssignmentTag.objects.filter(tag_id__in=ids)
            .values_list("assignment__course_id", flat=True)
            .distinct()
        )
        Tag.objects.filter(pk__in=ids).delete()
    _refresh_assignment_lists(course_ids=course_ids)
    return count


# --- rename, impact, delete, merge --------------------------------------------


def _refresh_assignment_lists(*, tag_id=None, course_ids=None):
    """The teacher's cached assignment lists and details carry each
    assignment's tags and answer ?tags=, so a tag change must bump the same
    scopes an assignment save does (S15). One query for the courses (or none
    when the caller already has them) and one pipelined bump, whatever the
    number of assignments. bump_many repeats the bump after the commit."""
    from assignments.signals import bump_assignment_course_scopes_bulk

    if course_ids is None:
        course_ids = _course_ids(tag_id)
    bump_assignment_course_scopes_bulk(list(course_ids))


def _course_ids(tag_id):
    """The courses whose cached pages show the tag: on one of their
    assignments, or as their subject."""
    carrying = AssignmentTag.objects.filter(tag_id=tag_id).values_list(
        "assignment__course_id", flat=True
    )
    using = Course.objects.filter(subject_tag_id=tag_id).order_by()
    return list(carrying.union(using.values_list("pk", flat=True)))


def rename_tag(tag, name, *, actor=None):
    """Rename the tag. A name that normalizes to another tag of this type in
    the same scope is refused, never merged (TAG_NAME_TAKEN, or
    DEPARTMENT_TAG_NAME_TAKEN). `actor` defaults to the owning teacher."""
    if tag.tag_type == TagType.LESSON:
        raise CodedError("LESSON_TAG_RENAME_NOT_ALLOWED")  # W2
    display, key = clean_tag_name(name)
    with transaction.atomic():
        with zero_credit_scope("tag.rename"):
            locked = Tag.objects.select_for_update().get(pk=tag.pk)
            same_key = Tag.objects.filter(
                **_scope_filter(locked),
                tag_type=locked.tag_type,
                normalized_name=key,
            ).exclude(pk=locked.pk)
            other = same_key.first()
            if other is not None:
                raise _name_taken(other)
            locked.name, locked.normalized_name = display, key
            try:
                with transaction.atomic():
                    locked.save(update_fields=["name", "normalized_name"])
            except IntegrityError:
                # Created under the same key since the check above.
                raise _name_taken(same_key.get()) from None
        _audit(
            AuditAction.TAG_RENAME,
            locked,
            actor or locked.teacher,
            metadata={"tag_type": locked.tag_type},
        )
        _refresh_assignment_lists(tag_id=locked.pk)
    tag.name, tag.normalized_name = display, key
    return tag


def tag_impact(tag):
    """How many items carry the tag: the preview for delete and for merge
    (FR-C-05: the count shown is the count of links that change)."""
    with zero_credit_scope("tag.impact"):
        return _link_count(tag.pk)


def delete_tag(tag, expected_count, *, actor=None):
    """Delete the tag and its links, never an item, if it is still on
    `expected_count` items (the count the teacher was shown). Otherwise
    refuse with TAG_CHANGED_SINCE_CHECK and change nothing. Returns the
    number of links removed."""
    with transaction.atomic():
        with zero_credit_scope("tag.delete"):
            locked = Tag.objects.select_for_update().filter(pk=tag.pk).first()
            if locked is None:
                raise Http404(NOT_FOUND)
            count = _link_count(locked.pk)
            if count != expected_count:
                raise CodedError("TAG_CHANGED_SINCE_CHECK")
            # Before the delete: the links go with the tag.
            course_ids = _course_ids(locked.pk)
            event_actor = actor or locked.teacher
            event = {"tag_type": locked.tag_type, "affected_count": count}
            gone = Tag(
                pk=locked.pk,
                owner_type=locked.owner_type,
                department_id=locked.department_id,
            )
            locked.delete()
        _audit(AuditAction.TAG_DELETE, gone, event_actor, metadata=event)
        _refresh_assignment_lists(course_ids=course_ids)
    return count


def merge_tags(tag, into, expected_count, *, actor=None):
    """Merge `tag` into `into` (BE-C-05): every item on `tag` moves to
    `into`, an item carrying both keeps one link (USER wins), and `tag` is
    removed, if `tag` is still on `expected_count` items (the impact count
    the teacher was shown). Both must be of one type in one scope. Returns
    the number of items that moved."""
    if tag.pk == into.pk:
        raise CodedError("TAG_MERGE_SAME")
    with transaction.atomic():
        with zero_credit_scope("tag.merge"):
            rows = {
                row.pk: row
                for row in Tag.objects.select_for_update()
                .filter(pk__in=[tag.pk, into.pk])
                .order_by("pk")
            }
            old, kept = rows.get(tag.pk), rows.get(into.pk)
            if old is None or kept is None or _scope_of(old) != _scope_of(kept):
                raise Http404(NOT_FOUND)
            if old.tag_type != kept.tag_type:
                raise CodedError("TAG_MERGE_TYPE_MISMATCH")
            count = _link_count(old.pk)
            if count != expected_count:
                raise CodedError("TAG_CHANGED_SINCE_CHECK")
            course_ids = _course_ids(old.pk)
            event_actor = actor or old.teacher
            _move_links(old, kept)
            gone = Tag(
                pk=old.pk, owner_type=old.owner_type, department_id=old.department_id
            )
            old.delete()
        _audit(
            AuditAction.TAG_MERGE,
            gone,
            event_actor,
            metadata={
                "tag_type": kept.tag_type,
                "affected_count": count,
                "kept_tag_id": str(kept.pk),
            },
        )
        _refresh_assignment_lists(course_ids=course_ids)
    return count


# --- assignment links -----------------------------------------------------------


def _as_ids(tag_ids):
    ids = []
    for value in tag_ids:
        try:
            tag_id = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except (TypeError, ValueError, AttributeError):
            raise Http404(NOT_FOUND) from None
        if tag_id not in ids:
            ids.append(tag_id)
    return ids


def set_assignment_tags(assignment, tag_ids, *, teacher):
    """Replace the assignment's tags with exactly `tag_ids` (duplicates
    count once) and return the tags in that order.

    Every id must be one of `teacher`'s own tags, or nothing changes and
    the answer is "not found" (an id from another teacher, or a department
    tag, is not revealed: department tags go on department content only).
    A link that stays keeps its source, so a backfilled link the teacher
    keeps is still removed by `backfill_topic_tags --reverse` (SM, C1 (ii));
    a link added here is USER. The caller checks access to the assignment.
    """
    if len(tag_ids) > MAX_TAGS_PER_ASSIGNMENT:
        # Before parsing: a body of 10,000 ids is refused cheaply.
        raise CodedError("TOO_MANY_TAGS")
    ids = _as_ids(tag_ids)
    with transaction.atomic():
        with zero_credit_scope("tag.set_assignment_tags"):
            # Lock the assignment (one set at a time per assignment) and the
            # tags (a racing delete either sees these links or makes these
            # tags disappear before we look).
            Assignment.objects.select_for_update().filter(pk=assignment.pk).exists()
            found = {
                tag.pk: tag
                for tag in Tag.objects.select_for_update()
                .filter(pk__in=ids, owner_type=OwnerType.TEACHER, teacher=teacher)
                .order_by("pk")
            }
            if len(found) != len(ids):
                raise Http404(NOT_FOUND)
            current = set(
                AssignmentTag.objects.filter(assignment_id=assignment.pk).values_list(
                    "tag_id", flat=True
                )
            )
            # C3: a LESSON tag being added needs its lesson readable now; a
            # link already there is kept (Q5 A).
            for tag_id in ids:
                tag = found[tag_id]
                if (
                    tag.tag_type == TagType.LESSON
                    and tag_id not in current
                    and not _teacher_may_read(teacher, tag.lesson_id)
                ):
                    raise Http404(NOT_FOUND)
            wanted = set(ids)
            AssignmentTag.objects.filter(
                assignment_id=assignment.pk, tag_id__in=current - wanted
            ).delete()
            AssignmentTag.objects.bulk_create(
                AssignmentTag(
                    assignment_id=assignment.pk, tag_id=tag_id, source=LinkSource.USER
                )
                for tag_id in ids
                if tag_id not in current
            )
        emit(
            AuditAction.ASSIGNMENT_TAGS_SET,
            actor=teacher,
            target_type="Assignment",
            target_id=assignment.pk,
            before={"tag_ids": sorted(str(i) for i in current)},
            after={"tag_ids": sorted(str(i) for i in wanted)},
            metadata={"course_id": str(assignment.course_id)},
        )
        _refresh_assignment_lists(course_ids=[assignment.course_id])
    return [found[tag_id] for tag_id in ids]


# --- a course's subject (owner 2026-12-13) ------------------------------------


def own_subject_tags(teacher):
    """The tags `teacher` may pick as a course's subject: their own SUBJECT
    tags. Department tags go on department content only."""
    return Tag.objects.filter(
        tag_type=TagType.SUBJECT, owner_type=OwnerType.TEACHER, teacher=teacher
    )


def lock_course_subject(teacher, tag_id):
    """Lock the tag about to become a course's subject, inside the caller's
    transaction, so a racing delete or merge either moves the course too or
    leaves nothing to pick. None when it is gone."""
    with zero_credit_scope("tag.course_subject"):
        return own_subject_tags(teacher).select_for_update().filter(pk=tag_id).first()


def course_subject(course):
    """The course's subject tag, or None: only while it is a subject of the
    course's own teacher (Django admin can change a course's teacher)."""
    tag = course.subject_tag
    if (
        tag is None
        or tag.tag_type != TagType.SUBJECT
        or tag.owner_type != OwnerType.TEACHER
        or tag.teacher_id != course.teacher_id
    ):
        return None
    return tag


def add_course_subject(assignment_id):
    """Add the course's subject to an assignment just created in it
    (tags.signals calls this once, after the create has committed).

    The assignment is saved by now, so nothing here may fail it: an error is
    logged, with ids only. The subject is the course's now, not the one it had
    when the work began; after a merge a moment ago, that is the kept tag.
    Nothing is added when the assignment already carries it or is full."""
    try:
        with transaction.atomic():
            _add_course_subject(assignment_id)
    except Exception as exc:
        logger.error(
            "The course's subject was not added to assignment %s (%s)",
            assignment_id,
            type(exc).__name__,
        )


def _add_course_subject(assignment_id):
    with zero_credit_scope("tag.course_subject"):
        with_subject = Course.objects.select_related("teacher").filter(
            assignments=assignment_id, subject_tag__isnull=False
        )
        course = with_subject.first()
        if course is None:
            return
        # The same order as set_assignment_tags: the assignment, then the tag.
        Assignment.objects.select_for_update().filter(pk=assignment_id).exists()
        tag = lock_course_subject(course.teacher, course.subject_tag_id)
        if tag is None:
            # Merged away or deleted since the read. A merge has given the
            # course the kept tag: look again, once.
            course = with_subject.first()
            if course is None:
                return
            tag = lock_course_subject(course.teacher, course.subject_tag_id)
        if tag is None:
            return
        current = set(
            AssignmentTag.objects.filter(assignment_id=assignment_id).values_list(
                "tag_id", flat=True
            )
        )
        if tag.pk in current or len(current) >= MAX_TAGS_PER_ASSIGNMENT:
            return
        AssignmentTag.objects.create(
            assignment_id=assignment_id, tag=tag, source=LinkSource.USER
        )
    emit(
        AuditAction.ASSIGNMENT_TAGS_SET,
        actor=course.teacher,
        target_type="Assignment",
        target_id=assignment_id,
        before={"tag_ids": sorted(str(i) for i in current)},
        after={"tag_ids": sorted(str(i) for i in {*current, tag.pk})},
        metadata={"course_id": str(course.pk), "automatic": True},
    )
    _refresh_assignment_lists(course_ids=[course.pk])


def resolve_in_scope(tag, owner, *, actor=None):
    """The same tag in `owner`'s scope (a teacher or a Department), for
    copying (E2, plan 11 §0.3; BE-C-06): the tag itself if it is already
    `owner`'s, else `owner`'s tag of that type and name, made if needed (by
    get_or_create, inside its own scope). `actor` is who made it, for a
    department; a teacher owner makes their own.

    A LESSON tag resolves by lesson, never by name (C3, Q4 A): `owner`'s
    LESSON tag for the same lesson, if `owner` may point at it; otherwise
    None, and the caller drops it and counts it (`lesson_tags_dropped`)."""
    with zero_credit_scope("tag.resolve_in_scope"):
        if _is_department(owner):
            if tag.owner_type == OwnerType.DEPARTMENT and tag.department_id == owner.pk:
                return tag
        elif tag.owner_type == OwnerType.TEACHER and tag.teacher_id == owner.pk:
            return tag
        tag_type, name = tag.tag_type, tag.name
    if tag_type == TagType.LESSON:
        try:
            resolved, _ = get_or_create_lesson_tag(owner, actor or owner, tag.lesson_id)
        except Http404:
            return None
        return resolved
    if _is_department(owner):
        resolved, _ = get_or_create_department_tag(actor, owner, tag_type, name)
    else:
        resolved, _ = get_or_create_tag(owner, tag_type, name)
    return resolved


# --- department delete (departments.registry kind "tags") ------------------------


def move_department_tags(department, target):
    """Move `department`'s tags to `target` (the "reassign" choice of a
    department delete). A tag whose type and name `target` already has
    joins that tag, as a merge does. Runs inside the delete's transaction,
    after the content kinds have moved, so their links come along."""
    moved = 0
    with zero_credit_scope("tag.department_move"):
        tags = (
            Tag.objects.select_for_update().filter(department=department).order_by("pk")
        )
        for tag in tags:
            # C3: a LESSON tag joins only the target's tag for the same
            # lesson, never one with the same title (Fixer point 2).
            match: dict = (
                {"lesson_id": tag.lesson_id}
                if tag.tag_type == TagType.LESSON
                else {"normalized_name": tag.normalized_name}
            )
            same = (
                Tag.objects.select_for_update()
                .filter(
                    owner_type=OwnerType.DEPARTMENT,
                    department=target,
                    tag_type=tag.tag_type,
                    **match,
                )
                .first()
            )
            if same is None:
                tag.department = target
                tag.save(update_fields=["department"])
            else:
                _move_links(tag, same)
                tag.delete()
            moved += 1
    return moved


def delete_department_tags(department):
    """Remove `department`'s tags and their links, never an item (the
    "delete" choice of a department delete, or an empty department)."""
    with zero_credit_scope("tag.delete"):
        _, per_model = Tag.objects.filter(department=department).delete()
    return per_model.get(Tag._meta.label, 0)


def _never_counted(department):
    """Tags are not content the admin chooses about (W17 counts lessons and
    library assignments only); they follow the content."""
    return 0
