"""D/F2: the lesson service, the only code that writes lessons and their tag
links (plan docs/evidence/epic-d-f2/STEP0_PLAN.md §4).

Every write runs inside `zero_credit_scope` (BE-D-06: making, editing,
copying and deleting a lesson never spends credits) and records one audit
event (FR-A-01) with ids, counts and field names only, never a title or
any text, just after the scope closes and inside the same transaction.

A save is a conditional write on `version` (NFR-REL-08, Q9 A): the row is
locked, and a save made from any other version is refused with W6 and
changes nothing. Two saves from one version: the first wins, the second
waits for the lock, then sees the new version and is refused.

The caller has already checked that `actor` may see the lesson
(`lessons.access`). Whether they may change it is checked here, inside the
write's transaction, by `access.check_add` / `access.check_write` (S6: the
membership row is locked there, after the department or lesson row).
"""

import datetime
import uuid

from django.conf import settings
from django.contrib.postgres.search import SearchVector
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from audit.emitter import emit
from audit.enums import AuditAction
from AutoGrader.reason_codes import CodedError
from billing.zero_credit import register_zero_credit_operations, zero_credit_scope
from tags import services as tag_services
from tags.models import OwnerType, Tag

from . import access
from .models import (
    GradeLevel,
    Lesson,
    LessonOwnerType,
    LessonSource,
    LessonStatus,
    LessonTag,
    LessonVersion,
)
from .text import document_text

__all__ = [
    "CodedError",
    "Http404",
    "MAX_CONTENT_TEXT_BYTES",
    "MAX_TAGS_PER_LESSON",
    "ValidationError",
    "copy_lesson",
    "create_lesson",
    "delete_lesson",
    "restore_lesson",
    "update_lesson",
]

#: Q18: 500 KB of text per lesson (the plain text, not the stored JSON).
MAX_CONTENT_TEXT_BYTES = 500 * 1024
#: Lesson.title's max_length.
MAX_TITLE_LENGTH = 255
#: The same bound as an assignment's tags (tags.services).
MAX_TAGS_PER_LESSON = 50
COPY_SUFFIX = " (copy)"
#: S9 (plan §4.3, owner Q5 A): a draft save by the same editor within this
#: long of the start of their last draft version replaces it ...
VERSION_REPLACE_WINDOW = datetime.timedelta(minutes=10)
#: ... and every published version plus this many drafts are kept.
KEPT_DRAFT_VERSIONS = 50

register_zero_credit_operations(
    "lesson.create",
    "lesson.edit",
    "lesson.copy",
    "lesson.delete",
    "lesson.department_move",
)


#: S3 (Q8 B): the title weighs more than the text; `simple` (no stemming, no
#: language guess: lessons are in any language).
SEARCH_VECTOR = SearchVector("title", weight="A", config="simple") + SearchVector(
    "content_text", weight="B", config="simple"
)


def refresh_search_vectors(queryset):
    """Recompute the stored search vector of the given lessons (one UPDATE)."""
    return queryset.update(search_vector=SEARCH_VECTOR)


# --- checks ---------------------------------------------------------------------


def _check_title(title):
    if not isinstance(title, str) or not title.strip():
        raise ValidationError({"title": ["This field may not be blank."]})
    title = title.strip()
    if len(title) > MAX_TITLE_LENGTH:
        raise ValidationError(
            {"title": ["Ensure this field has no more than 255 characters."]}
        )
    return title


def _check_content(content):
    """The content must be a ProseMirror document; returns its text."""
    if not isinstance(content, dict) or content.get("type") != "doc":
        raise ValidationError({"content": ["Expected a document."]})
    text = document_text(content)
    if len(text.encode("utf-8")) > MAX_CONTENT_TEXT_BYTES:
        raise CodedError("LESSON_TOO_LARGE")
    return text


def _check_choice(field, value, choices):
    if value is not None and value not in choices:
        raise ValidationError({field: [f"{value!r} is not a valid choice."]})
    return value


def _owner_fields(owner):
    if tag_services._is_department(owner):
        return {"owner_type": LessonOwnerType.DEPARTMENT, "department": owner}
    return {"owner_type": LessonOwnerType.TEACHER, "teacher": owner}


def _owner_scope(lesson_or_fields):
    """The filter for every lesson of the same owner."""
    if isinstance(lesson_or_fields, Lesson):
        if lesson_or_fields.owner_type == LessonOwnerType.DEPARTMENT:
            return {"department_id": lesson_or_fields.department_id}
        return {"teacher_id": lesson_or_fields.teacher_id}
    if "department" in lesson_or_fields:
        return {"department_id": lesson_or_fields["department"].pk}
    return {"teacher_id": lesson_or_fields["teacher"].pk}


def _check_room(actor, owner, fields):
    """Q18: at most LESSONS_PER_OWNER_LIMIT lessons per owner. The owner's
    row is locked first, so two creates at the limit cannot both pass, and
    before the membership row (F1's lock order: department, membership)."""
    type(owner).objects.select_for_update().filter(pk=owner.pk).exists()
    if "department" in fields:
        access.check_add(actor, owner)
    elif owner.pk != actor.pk:
        raise Http404(access.NOT_FOUND)
    limit = settings.LESSONS_PER_OWNER_LIMIT
    if Lesson.objects.filter(**_owner_scope(fields)).count() >= limit:
        raise CodedError("LESSON_LIMIT_REACHED", params={"limit": limit})


def _tag_scope(fields):
    if "department" in fields:
        return {"owner_type": OwnerType.DEPARTMENT, "department": fields["department"]}
    return {"owner_type": OwnerType.TEACHER, "teacher": fields["teacher"]}


def _parse_tag_ids(tag_ids):
    if tag_ids is None:
        return None
    if isinstance(tag_ids, (str, bytes)) or not hasattr(tag_ids, "__iter__"):
        raise ValidationError({"tag_ids": ["Expected a list of items."]})
    tag_ids = list(tag_ids)
    if len(tag_ids) > MAX_TAGS_PER_LESSON:
        # Before parsing, so a body of 10,000 ids costs nothing.
        raise CodedError("LESSON_TOO_MANY_TAGS")
    ids = []
    for value in tag_ids:
        try:
            tag_id = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except (TypeError, ValueError, AttributeError):
            raise Http404(tag_services.NOT_FOUND) from None
        if tag_id not in ids:
            ids.append(tag_id)
    return ids


def _owner_tags(ids, scope):
    """The tags, locked, all in the owner's own scope, or the house 404
    (another owner's tag is never revealed). Lessons carry Subject and Unit
    tags only: a LESSON tag id is the house 404 too (C3, Q2 A)."""
    found = list(
        Tag.objects.select_for_update()
        .filter(pk__in=ids, tag_type__in=tag_services.NAMED_TYPES, **scope)
        .order_by("pk")
    )
    if len(found) != len(ids):
        raise Http404(tag_services.NOT_FOUND)
    return found


def _set_links(lesson, ids):
    current = set(
        LessonTag.objects.filter(lesson=lesson).values_list("tag_id", flat=True)
    )
    LessonTag.objects.filter(lesson=lesson).exclude(tag_id__in=ids).delete()
    LessonTag.objects.bulk_create(
        LessonTag(lesson=lesson, tag_id=tag_id)
        for tag_id in ids
        if tag_id not in current
    )
    return current != set(ids)


def _name(user):
    return f"{user.first_name} {user.last_name}".strip()


def _audit(action, lesson, actor, metadata):
    fields = {}
    if lesson.department_id is not None:
        fields = {
            "department_id": lesson.department_id,
            "school_id": lesson.department.school_id,
        }
    emit(
        action,
        actor=actor,
        target_type="Lesson",
        target_id=lesson.pk,
        metadata=metadata,
        **fields,
    )


# --- versions (S9) ---------------------------------------------------------------


def _keep_version(row, actor, now, *, replaceable=True):
    """Keep the saved `row` as version `row.version`. Called with the lesson
    row locked (or just created), so numbers cannot race. Append-only except
    the 10-minute draft replace (LessonVersion's docstring)."""
    last = LessonVersion.objects.filter(lesson_id=row.pk).order_by("-number").first()
    if (
        replaceable
        and last is not None
        and last.replaceable
        and last.status == LessonStatus.DRAFT
        and row.status == LessonStatus.DRAFT
        and last.editor_id == actor.pk
        and now - last.created_at < VERSION_REPLACE_WINDOW
    ):
        last.number = row.version
        last.title, last.content = row.title, row.content
        last.editor_name = _name(actor)
        last.saved_at = now
        last.save()
        return
    LessonVersion.objects.create(
        lesson=row,
        number=row.version,
        status=row.status,
        title=row.title,
        content=row.content,
        editor=actor,
        editor_name=_name(actor),
        created_at=now,
        saved_at=now,
        replaceable=replaceable,
    )
    drafts = LessonVersion.objects.filter(lesson_id=row.pk, status=LessonStatus.DRAFT)
    kept = list(drafts.order_by("-number").values_list("pk", flat=True))
    if len(kept) > KEPT_DRAFT_VERSIONS:
        drafts.filter(pk__in=kept[KEPT_DRAFT_VERSIONS:]).delete()


# --- create ---------------------------------------------------------------------


def _create(actor, owner, *, title, content, source, status, grade_level, tag_ids):
    title = _check_title(title)
    text = _check_content(content)
    _check_choice("grade_level", grade_level, GradeLevel.values)
    ids = _parse_tag_ids(tag_ids) or []
    fields = _owner_fields(owner)
    now = timezone.now()
    lesson = Lesson(
        **fields,
        title=title,
        content=content,
        content_text=text,
        source=source,
        status=status,
        grade_level=grade_level,
        created_by_id=actor.pk,
        created_by_name=_name(actor),
        last_edited_by_id=actor.pk,
        last_edited_by_name=_name(actor),
        last_edited_at=now,
    )
    _check_room(actor, owner, fields)
    _owner_tags(ids, _tag_scope(fields))
    lesson.save()
    refresh_search_vectors(Lesson.objects.filter(pk=lesson.pk))
    _set_links(lesson, ids)
    _keep_version(lesson, actor, now, replaceable=False)
    return lesson


def create_lesson(
    actor,
    *,
    title,
    content,
    source,
    owner=None,
    tag_ids=(),
    grade_level=None,
    ai_job=None,
):
    """A new draft lesson (BE-D-02, BE-D-07): the upload (S2) and AI (S4)
    paths both end here, and differ only in `source`. `owner` is the
    teacher (the default, `actor`) or a Department (S6)."""
    _check_choice("source", source, LessonSource.values)
    with transaction.atomic():
        with zero_credit_scope("lesson.create"):
            lesson = _create(
                actor,
                owner if owner is not None else actor,
                title=title,
                content=content,
                source=source,
                status=LessonStatus.DRAFT,
                grade_level=grade_level,
                tag_ids=tag_ids,
            )
            if ai_job is not None:
                lesson.ai_job = ai_job
                lesson.save(update_fields=["ai_job"])
        _audit(
            AuditAction.LESSON_CREATE,
            lesson,
            actor,
            {"source": lesson.source, "version": lesson.version},
        )
    return lesson


# --- save -----------------------------------------------------------------------


_UNSET = object()

#: W6's time (owner answer B, 2026-11-30): "3:05 PM UTC on Nov 30, 2026".
EDIT_TIME_FORMAT = "%-I:%M %p UTC on %b %-d, %Y"


def edit_time_display(when):
    """`when` as W6 shows it, in UTC. Shared with the library's W6 (LB1)."""
    return when.astimezone(datetime.timezone.utc).strftime(EDIT_TIME_FORMAT)


def _conflict(row):
    when = row.last_edited_at
    return CodedError(
        "LESSON_EDIT_CONFLICT",
        params={
            "name": row.last_edited_by_name,
            "time": when.isoformat(),
            "version": row.version,
        },
        display={"time": edit_time_display(when)},
    )


def update_lesson(
    lesson,
    actor,
    *,
    expected_version,
    title=_UNSET,
    content=_UNSET,
    status=_UNSET,
    grade_level=_UNSET,
    tag_ids=None,
    restored_from=None,
):
    """Save the given fields if the lesson is still at `expected_version`,
    else refuse with W6 (who saved last, and when). Every save adds one to
    the version and records who saved it, in the same statement. Returns
    the saved lesson (a fresh row; `lesson` itself is not changed).

    A save that changes the title, content or status keeps a version (S9).
    `restored_from` (restore_lesson) takes the title and content of that
    kept version, read under the lock, and always keeps a new version."""
    with transaction.atomic():
        with zero_credit_scope("lesson.edit"):
            row = Lesson.objects.select_for_update().get(pk=lesson.pk)
            access.check_write(actor, row)
            if row.version != expected_version:
                raise _conflict(row)
            if restored_from is not None:
                source = LessonVersion.objects.filter(
                    lesson_id=row.pk, number=restored_from
                ).first()
                if source is None:
                    raise Http404(access.NOT_FOUND)
                title, content = source.title, source.content
            changed = []
            if title is not _UNSET:
                title = _check_title(title)
                if title != row.title:
                    row.title = title
                    changed.append("title")
            if content is not _UNSET:
                text = _check_content(content)
                if content != row.content:
                    row.content, row.content_text = content, text
                    changed.append("content")
            if status is not _UNSET:
                _check_choice("status", status, LessonStatus.values)
                if status != row.status:
                    row.status = status
                    changed.append("status")
            if grade_level is not _UNSET:
                _check_choice("grade_level", grade_level, GradeLevel.values)
                if grade_level != row.grade_level:
                    row.grade_level = grade_level
                    changed.append("grade_level")
            ids = _parse_tag_ids(tag_ids)
            if ids is not None:
                scope: dict = {"owner_type": OwnerType(row.owner_type)}
                if row.department_id is not None:
                    scope["department_id"] = row.department_id
                else:
                    scope["teacher_id"] = row.teacher_id
                _owner_tags(ids, scope)
                if _set_links(row, ids):
                    changed.append("tags")
            row.version += 1
            row.last_edited_by_id = actor.pk
            row.last_edited_by_name = _name(actor)
            row.last_edited_at = timezone.now()
            row.save()
            if "title" in changed or "content" in changed:
                refresh_search_vectors(Lesson.objects.filter(pk=row.pk))
            if restored_from is not None or {"title", "content", "status"} & set(
                changed
            ):
                _keep_version(
                    row, actor, row.last_edited_at, replaceable=restored_from is None
                )
            if {"title", "status"} & set(changed):
                # C3: the LESSON tags of owners who can read it now follow
                # the title; the others keep the last title they saw.
                tag_services.sync_lesson_title(row)
                if row.department_id is not None:
                    _refresh_school_reports(row)
        metadata = {"version": row.version, "fields": sorted(changed)}
        if restored_from is not None:
            metadata["restored_from"] = restored_from
        _audit(AuditAction.LESSON_UPDATE, row, actor, metadata)
    return row


def _refresh_school_reports(lesson):
    """A department lesson renamed, published or unpublished: the school's
    tag report names it or not, so the school's cached reports go (tag
    reports, plan §6). A teacher's own lesson is never named there."""
    from AutoGrader.cache_generation import SCOPE_SCHOOL, bump_many

    bump_many([(SCOPE_SCHOOL, lesson.department.school_id)])


def restore_lesson(lesson, actor, number, *, expected_version):
    """Restore version `number` (S9): its title and content become a new
    version through the normal save (If-Match, attribution, W6); history is
    never rewritten and the status stays. Unknown number: the house 404."""
    return update_lesson(
        lesson, actor, expected_version=expected_version, restored_from=number
    )


# --- copy, delete -----------------------------------------------------------------


def copy_lesson(lesson, actor, *, owner=None):
    """A deep copy (BE-D-06, Q10 A): a new draft at version 1 for `owner`
    (the actor by default), holding no reference to the source. Tags come
    along, each resolved into the new owner's scope by type and name."""
    target = owner if owner is not None else actor
    with transaction.atomic():
        source = Lesson.objects.get(pk=lesson.pk)
        resolved = [
            tag_services.resolve_in_scope(tag, target, actor=actor)
            for tag in source.tags()
        ]
        # Lessons carry no LESSON tags (C3), so nothing is ever dropped here.
        tags = [tag for tag in resolved if tag is not None]
        title = source.title
        room = MAX_TITLE_LENGTH - len(COPY_SUFFIX)
        with zero_credit_scope("lesson.copy"):
            copy = _create(
                actor,
                target,
                title=f"{title[:room]}{COPY_SUFFIX}",
                content=source.content,
                source=source.source,
                status=LessonStatus.DRAFT,
                grade_level=source.grade_level,
                tag_ids=[tag.pk for tag in tags],
            )
        _audit(
            AuditAction.LESSON_COPY,
            copy,
            actor,
            {"source_lesson_id": str(source.pk)},
        )
    return copy


def delete_lesson(lesson, actor, *, expected_tag_count=None):
    """Delete the lesson and its tag links; never a Subject or Unit tag.

    C3 (FR-C-03, Q3 A): the LESSON tags pointing at the lesson, in every
    scope, go with it, with their links (the items stay). While they are on
    items, the delete needs `expected_tag_count`, the count the deleter was
    shown: without it, LESSON_IN_USE (409, the count only, W1); with a count
    that no longer matches, TAG_CHANGED_SINCE_CHECK. Lock order: the lesson
    row, then its tags (lesson_tag_link_count), as an attach takes the tags
    after the assignment and never the lesson."""
    with transaction.atomic():
        with zero_credit_scope("lesson.delete"):
            row = Lesson.objects.select_for_update().get(pk=lesson.pk)
            access.check_write(actor, row, delete=True)
        count = tag_services.lesson_tag_link_count([row.pk])
        if count and expected_tag_count is None:
            raise CodedError("LESSON_IN_USE", params={"affected_count": count})
        if expected_tag_count is not None and count != expected_tag_count:
            raise CodedError("TAG_CHANGED_SINCE_CHECK")
        tag_services.unlink_lessons([row.pk])
        with zero_credit_scope("lesson.delete"):
            version = row.version
            row_for_event = Lesson(
                pk=row.pk, department_id=row.department_id, version=version
            )
            row_for_event.department = row.department
            row.delete()
        metadata = {"version": version}
        if count:
            metadata["tag_links_removed"] = count
        _audit(AuditAction.LESSON_DELETE, row_for_event, actor, metadata)


# --- department delete (BE-F-12, F1's registry) ----------------------------------


def count_department_lessons(department):
    return Lesson.objects.filter(department=department).count()


def move_department_lessons(department, target):
    """The "reassign" choice: the lessons go to `target` (the same school,
    checked by the department delete), versions and attribution unchanged.
    Runs before the tags kind, which then moves their tag links."""
    with zero_credit_scope("lesson.department_move"):
        return Lesson.objects.filter(department=department).update(department=target)


def delete_department_lessons(department):
    """The "delete" choice: the lessons and their tag links, never a Subject
    or Unit tag. C3: first the LESSON tags pointing at these lessons, in
    every scope, with their links (Fixer point 3). Here, not in a caller, so
    the department delete and the school hard delete
    (departments.service.delete_school_content) are both covered; without
    it RESTRICT would refuse the lesson delete."""
    lesson_ids = list(
        Lesson.objects.filter(department=department).values_list("pk", flat=True)
    )
    tag_services.unlink_lessons(lesson_ids)
    with zero_credit_scope("lesson.delete"):
        _, per_model = Lesson.objects.filter(department=department).delete()
    return per_model.get(Lesson._meta.label, 0)


def count_department_lesson_tag_links(department):
    """How many items carry a LESSON tag of the department's lessons: the
    department delete records it (`tag_links_removed`), counted before the
    "delete" choice removes them."""
    lesson_ids = Lesson.objects.filter(department=department).values_list(
        "pk", flat=True
    )
    return tag_services.lesson_tag_link_count(list(lesson_ids))
