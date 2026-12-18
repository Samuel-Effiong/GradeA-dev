"""D/F2 S7: the library service, the only code that writes library entries
and their tag links (plan docs/evidence/epic-d-f2/STEP0_PLAN.md §8.3).

Every write runs inside a zero-credit scope (BE-D-06 / BE-F: adding,
editing, copying and removing never spend credits) and records one audit
event (FR-A-01) with ids, counts and field names only, never a title or any
text. The content is copied with `assignments.copy.content_values`, the one
field list E2 copy uses (§8.4); nothing from a course or from grading is
ever read or written here.

The caller (`library.views`) has already decided who the caller is and that
they may see the department (`library.access`). Rights to change are checked
here, under the membership row's lock where the plan asks for it (§8.3, P0
row 10): a restricted member's write is 403 DEPARTMENT_EDIT_RESTRICTED (W10).
"""

import hashlib

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from assignments import copy as copying
from assignments.models import Assignment, AssignmentStatus
from assignments.serializers import AssignmentQuestionChecks
from audit.emitter import emit
from audit.enums import AuditAction
from AutoGrader.reason_codes import CodedError
from billing.zero_credit import register_zero_credit_operations, zero_credit_scope
from lessons.service import edit_time_display
from tags import services as tag_services
from tags.models import AssignmentTag, OwnerType, Tag, TagType

from . import access
from .models import LibraryEntry, LibraryEntryTag

ADD = "library.add"
EDIT = "library.edit"
COPY_OUT = "library.copy_out"
DELETE = "library.delete"
MOVE = "library.department_move"
register_zero_credit_operations(ADD, EDIT, COPY_OUT, DELETE, MOVE)

BULK_LIMIT = copying.BULK_LIMIT
MAX_TITLE_LENGTH = 255
#: Q18: up to 2,000 library assignments per department.
DEFAULT_LIMIT = 2000
EDITABLE_FIELDS = ("title",) + tuple(
    name for name in copying.CONTENT_FIELDS if name != "raw_input_hash"
)

_UNSET = object()


def _limit():
    return getattr(settings, "LIBRARY_ENTRIES_PER_DEPARTMENT_LIMIT", DEFAULT_LIMIT)


def _name(user):
    return f"{user.first_name} {user.last_name}".strip()


def _hash(raw_input):
    if not raw_input:
        return None
    return hashlib.sha256(raw_input.encode("utf-8")).hexdigest()


def _check_title(title):
    if not isinstance(title, str) or not title.strip():
        raise ValidationError({"title": ["This field may not be blank."]})
    title = title.strip()
    if len(title) > MAX_TITLE_LENGTH:
        raise ValidationError(
            {"title": ["Ensure this field has no more than 255 characters."]}
        )
    return title


def _audit(action, entry, actor, metadata, *, department, request=None):
    emit(
        action,
        actor=actor,
        request=request,
        target_type="LibraryEntry",
        target_id=entry.pk,
        department_id=department.pk,
        school_id=department.school_id,
        metadata=metadata,
    )


# --- rights ---------------------------------------------------------------------


def require_member_edit(actor, department):
    """Inside a transaction: lock the membership row and refuse a restricted
    member (W10). Only called for a live member (access already said so)."""
    if not access.member_may_edit(actor, department, lock=True):
        # P0 row 10: a member removed since the view's check is no longer a
        # member: the house 404, as for any non-member (lessons do the same).
        if not access.is_live_member(actor, department):
            raise Http404(access.DEPARTMENT_NOT_FOUND)
        raise CodedError("DEPARTMENT_EDIT_RESTRICTED")


#: The fields the question checks read (owner 2026-12-18, 1A/2A): a save
#: that sends none of them is not checked.
QUESTION_FIELDS = ("questions", "total_points", "question_count", "assignment_type")


def check_questions(values):
    """The course assignment save's question checks (one implementation,
    assignments.serializers.QuestionChecksMixin) on `values`, a mapping of
    QUESTION_FIELDS; a field with no value is left out, as a course save
    that does not send it. Refuses with the assignment save's messages."""
    data = {
        name: values[name] for name in QUESTION_FIELDS if values.get(name) is not None
    }
    AssignmentQuestionChecks(data=data).is_valid(raise_exception=True)


def require_admin_author(actor, department):
    if not access.can_author_library(actor, department):
        raise CodedError("LIBRARY_ADMIN_MAY_NOT_ADD")


# --- titles, room, tags -----------------------------------------------------------


def _free_title(department, title, raw_input_hash, *, exclude_pk=None):
    """`title`, or W14's "(copy)" forms when the department already holds an
    entry with that title and the same content (the unique rule)."""
    taken = LibraryEntry.objects.filter(
        department_id=department.pk, raw_input_hash=raw_input_hash
    )
    if exclude_pk is not None:
        taken = taken.exclude(pk=exclude_pk)
    names = set(taken.values_list("title", flat=True))
    for candidate in copying._titles(title):
        if candidate not in names:
            return candidate
    raise CodedError("LIBRARY_LIMIT_REACHED", params={"limit": _limit()})


def _check_room(department):
    """Q18: at most the limit per department. The department row is locked
    first, so two adds at the limit cannot both pass."""
    type(department).objects.select_for_update().filter(pk=department.pk).exists()
    limit = _limit()
    if LibraryEntry.objects.filter(department_id=department.pk).count() >= limit:
        raise CodedError("LIBRARY_LIMIT_REACHED", params={"limit": limit})


#: The tag types a member may set on an entry: the department's own Subject,
#: Unit and Lesson tags.
SETTABLE_TYPES = (TagType.SUBJECT, TagType.UNIT, TagType.LESSON)


def _parse_tag_ids(tag_ids):
    """`tag_ids` as a list of distinct ids, None when not given. Over the
    cap is TOO_MANY_TAGS (an assignment's cap, checked before parsing); a
    malformed id is the house 404, as an unknown one."""
    if tag_ids is None:
        return None
    if isinstance(tag_ids, (str, bytes)) or not hasattr(tag_ids, "__iter__"):
        raise ValidationError({"tag_ids": ["Expected a list of items."]})
    tag_ids = list(tag_ids)
    if len(tag_ids) > tag_services.MAX_TAGS_PER_ASSIGNMENT:
        raise CodedError("TOO_MANY_TAGS")
    return tag_services._as_ids(tag_ids)


def _department_tags(department, ids, actor, current=frozenset()):
    """The tags named by `ids`, locked (by pk), in that order: each one of
    the department's own Subject, Unit or Lesson tags, else the house 404
    (another owner's tag is never revealed). A Lesson tag being added must
    point at a published lesson of the department and be visible to
    `actor`; a link already in `current` is kept even if its tag is hidden
    now (as set_assignment_tags). Run after the entry row is locked."""
    found = {
        tag.pk: tag
        for tag in Tag.objects.select_for_update()
        .filter(
            pk__in=ids,
            owner_type=OwnerType.DEPARTMENT,
            department_id=department.pk,
            tag_type__in=SETTABLE_TYPES,
        )
        .order_by("pk")
    }
    if len(found) != len(ids):
        raise Http404(tag_services.NOT_FOUND)
    adding = [
        found[tag_id]
        for tag_id in ids
        if found[tag_id].tag_type == TagType.LESSON and tag_id not in current
    ]
    if adding:
        _, lessons, _, _ = tag_services._lessons()
        by_pk = lessons.objects.in_bulk([tag.lesson_id for tag in adding])
        visible = set(
            tag_services.visible_to(
                Tag.objects.filter(pk__in=[tag.pk for tag in adding]), actor
            ).values_list("pk", flat=True)
        )
        for tag in adding:
            lesson = by_pk.get(tag.lesson_id)
            if (
                lesson is None
                or tag.pk not in visible
                or not tag_services._department_may_point_at(department, lesson)
            ):
                raise Http404(tag_services.NOT_FOUND)
    return [found[tag_id] for tag_id in ids]


def _set_tags(entry, tags):
    wanted = {tag.pk for tag in tags}
    current = set(
        LibraryEntryTag.objects.filter(entry=entry).values_list("tag_id", flat=True)
    )
    LibraryEntryTag.objects.filter(entry=entry).exclude(tag_id__in=wanted).delete()
    LibraryEntryTag.objects.bulk_create(
        LibraryEntryTag(entry=entry, tag_id=tag_id)
        for tag_id in wanted
        if tag_id not in current
    )
    return current != wanted


# --- add: new, or copied in from the teacher's own assignment ---------------------


def _create(actor, department, *, title, content, tags, room_checked=False):
    if not room_checked:
        _check_room(department)
    title = _check_title(title)
    now = timezone.now()
    entry = LibraryEntry.objects.create(
        department=department,
        title=_free_title(department, title, content.get("raw_input_hash")),
        **content,
        added_by_id=actor.pk,
        added_by_name=_name(actor),
        last_edited_by_id=actor.pk,
        last_edited_by_name=_name(actor),
        last_edited_at=now,
    )
    _set_tags(entry, tags)
    return entry


def create_entry(actor, department, *, title, fields, tag_ids=None, request=None):
    """A new entry from the given content: the school admin only, while
    `library_admin_may_author` is on (members add by copy-in, owner
    2026-12-18). The question checks run on `fields` after the rights.
    `fields` holds content field values; the hash is derived from
    `raw_input`. `tag_ids`: the department's own tags to set (see
    _department_tags)."""
    ids = _parse_tag_ids(tag_ids) or []
    content = {
        name: fields.get(name)
        for name in copying.CONTENT_FIELDS
        if name in fields and name != "raw_input_hash"
    }
    content["raw_input_hash"] = _hash(content.get("raw_input"))
    with transaction.atomic():
        require_admin_author(actor, department)
        check_questions(content)
        with zero_credit_scope(ADD):
            # The department row (_check_room), then the tags, then the new
            # entry.
            _check_room(department)
            tags = _department_tags(department, ids, actor)
            entry = _create(
                actor,
                department,
                title=title,
                content=content,
                tags=tags,
                room_checked=True,
            )
        _audit(
            AuditAction.LIBRARY_ADD,
            entry,
            actor,
            {"version": entry.version, "tag_count": len(tags)},
            department=department,
            request=request,
        )
    return entry


def _copy_in_one(actor, department, source_id, request):
    source = copying.reachable_source(actor, source_id)  # row 26
    if not source.questions:
        # Owner B, 2026-12-18: nothing to share yet (still being read).
        raise CodedError("ASSIGNMENT_NOT_READY_TO_COPY")
    with transaction.atomic():
        with zero_credit_scope(ADD):
            resolved = [
                tag_services.resolve_in_scope(link.tag, department, actor=actor)
                for link in AssignmentTag.objects.filter(
                    assignment=source
                ).select_related("tag")
            ]
            # C3, Q4 A: a LESSON tag the department may not point at (a
            # private lesson, another member's draft) is dropped and counted.
            tags = [tag for tag in resolved if tag is not None]
            entry = _create(
                actor,
                department,
                title=source.title or "",
                content=copying.content_values(source),
                tags=tags,
            )
        _audit(
            AuditAction.LIBRARY_ADD,
            entry,
            actor,
            {
                "assignment_id": str(source.pk),
                "version": entry.version,
                "lesson_tags_dropped": len(resolved) - len(tags),
            },
            department=department,
            request=request,
        )
    setattr(entry, tag_services.LESSON_TAGS_DROPPED, len(resolved) - len(tags))
    return entry


def copy_in(actor, department, assignment_ids, *, request=None):
    """Copy each of the teacher's own assignments into the library; one
    failure never stops the rest (E2 semantics). Refused as a whole, before
    any item, when the member may not edit (W10)."""
    with transaction.atomic():
        require_member_edit(actor, department)
    results = []
    with zero_credit_scope(ADD):
        for source_id in dict.fromkeys(assignment_ids):
            try:
                for _ in range(3):
                    try:
                        entry = _copy_in_one(actor, department, source_id, request)
                        break
                    except IntegrityError:
                        continue  # a concurrent add took the title
                else:
                    raise copying.CopyRefused(
                        copying.SOURCE_UNAVAILABLE, copying.W8_SOURCE_UNAVAILABLE
                    )
            except copying.CopyRefused as refusal:
                results.append(_failed(source_id, refusal.reason_code, refusal.message))
                continue
            except CodedError as refusal:
                results.append(
                    _failed(source_id, str(refusal.reason_code), refusal.message)
                )
                continue
            except ValidationError:
                # A source with no title: nothing to name the entry by.
                results.append(
                    _failed(
                        source_id,
                        copying.SOURCE_UNAVAILABLE,
                        copying.W8_SOURCE_UNAVAILABLE,
                    )
                )
                continue
            results.append(
                {
                    "source_id": str(source_id),
                    "ok": True,
                    "entry_id": str(entry.pk),
                    "title": entry.title,
                    "lesson_tags_dropped": getattr(
                        entry, tag_services.LESSON_TAGS_DROPPED, 0
                    ),
                }
            )
    return results


def _failed(source_id, reason_code, message):
    return {
        "source_id": str(source_id),
        "ok": False,
        "reason_code": reason_code,
        "error": message,
    }


# --- edit -------------------------------------------------------------------------


def _conflict(row):
    when = row.last_edited_at
    return CodedError(
        "LIBRARY_EDIT_CONFLICT",
        params={
            "name": row.last_edited_by_name,
            "time": when.isoformat(),
            "version": row.version,
        },
        display={"time": edit_time_display(when)},
    )


def update_entry(entry, actor, *, expected_version, fields, tag_ids=None, request=None):
    """Save the given fields if the entry is still at `expected_version`,
    else refuse with LB1. Members who may edit only (the admin never, Q12
    A: the view refuses first). `tag_ids`, when given, is the entry's full
    new set of tags ([] clears; see _department_tags). Returns the saved
    row."""
    ids = _parse_tag_ids(tag_ids)
    with transaction.atomic():
        department = entry.department
        require_member_edit(actor, department)
        with zero_credit_scope(EDIT):
            row = LibraryEntry.objects.select_for_update().get(pk=entry.pk)
            if row.version != expected_version:
                raise _conflict(row)
            if any(name in fields for name in QUESTION_FIELDS):
                # A save is partial: check the stored values with the body
                # laid over them.
                check_questions(
                    {
                        name: fields[name] if name in fields else getattr(row, name)
                        for name in QUESTION_FIELDS
                    }
                )
            changed = []
            for name in EDITABLE_FIELDS:
                if name not in fields:
                    continue
                value = fields[name]
                if name == "title":
                    value = _check_title(value)
                if value != getattr(row, name):
                    setattr(row, name, value)
                    changed.append(name)
            if ids is not None:
                # Lock order: the entry row (above), then the tags.
                current = set(
                    LibraryEntryTag.objects.filter(entry=row).values_list(
                        "tag_id", flat=True
                    )
                )
                tags = _department_tags(department, ids, actor, current)
                if _set_tags(row, tags):
                    changed.append("tags")
            if "raw_input" in changed:
                row.raw_input_hash = _hash(row.raw_input)
            row.version += 1
            row.last_edited_by_id = actor.pk
            row.last_edited_by_name = _name(actor)
            row.last_edited_at = timezone.now()
            try:
                with transaction.atomic():
                    row.save()
            except IntegrityError:
                raise ValidationError(
                    {
                        "title": [
                            "The fields department, title, raw_input_hash must "
                            "make a unique set."
                        ]
                    }
                ) from None
        _audit(
            AuditAction.LIBRARY_EDIT,
            row,
            actor,
            {"version": row.version, "fields": sorted(changed)}
            | ({} if ids is None else {"tag_count": len(ids)}),
            department=department,
            request=request,
        )
    return row


# --- remove -----------------------------------------------------------------------


def delete_entry(entry, actor, *, request=None):
    """Q11 B: the teacher who added it (while they may edit) or the school
    admin. Removes the entry and its tag links; never a tag."""
    with transaction.atomic():
        department = entry.department
        if access.dept_access.admin_school_id(actor) is None:
            require_member_edit(actor, department)
            if entry.added_by_id != actor.pk:
                raise CodedError("LIBRARY_DELETE_NOT_ALLOWED")
        with zero_credit_scope(DELETE):
            row = LibraryEntry.objects.select_for_update().get(pk=entry.pk)
            version = row.version
            gone = LibraryEntry(pk=row.pk)
            row.delete()
        _audit(
            AuditAction.LIBRARY_DELETE,
            gone,
            actor,
            {"version": version},
            department=department,
            request=request,
        )


# --- copy out to a course ---------------------------------------------------------


def _copy_out_one(actor, entry_id, destination, request):
    entry = (
        access.copyable_entries(actor)
        .select_related("department")
        .filter(pk=entry_id)
        .first()
    )
    if entry is None:
        raise copying.CopyRefused(
            copying.SOURCE_UNAVAILABLE, copying.W8_SOURCE_UNAVAILABLE
        )
    for _ in range(3):
        try:
            with transaction.atomic():
                new = Assignment.objects.create(
                    course=destination,
                    title=copying._free_title(destination, entry),
                    **copying.content_values(entry),
                    status=AssignmentStatus.DRAFT,
                    due_date=None,
                    auto_grade_on_due_date=False,
                )
                dropped = 0
                for tag in entry.tags():
                    resolved = tag_services.resolve_in_scope(tag, actor)
                    if resolved is None:
                        dropped += 1  # C3, Q4 A
                        continue
                    AssignmentTag.objects.get_or_create(assignment=new, tag=resolved)
                setattr(new, tag_services.LESSON_TAGS_DROPPED, dropped)
                _audit(
                    AuditAction.LIBRARY_COPY,
                    entry,
                    actor,
                    {
                        "direction": "OUT",
                        "assignment_id": str(new.pk),
                        "course_id": str(destination.pk),
                        "lesson_tags_dropped": dropped,
                    },
                    department=entry.department,
                    request=request,
                )
                return new
        except IntegrityError:
            continue  # a concurrent copy took the title
    raise copying.CopyRefused(copying.SOURCE_UNAVAILABLE, copying.W8_SOURCE_UNAVAILABLE)


def copy_out(actor, entry_ids, course_id, *, request=None):
    """Copy each entry into the teacher's course as a DRAFT with no due date
    (as E2 copy does); one failure never stops the rest. Any live member may
    copy out (read is enough, FR-F-07)."""
    results = []
    with zero_credit_scope(COPY_OUT):
        try:
            destination = copying.reachable_destination(actor, course_id)
            refusal = None
        except copying.CopyRefused as exc:
            destination, refusal = None, exc
        for entry_id in dict.fromkeys(entry_ids):
            try:
                if refusal is not None:
                    raise refusal
                new = _copy_out_one(actor, entry_id, destination, request)
            except copying.CopyRefused as exc:
                results.append(_failed(entry_id, exc.reason_code, exc.message))
                continue
            results.append(
                {
                    "source_id": str(entry_id),
                    "ok": True,
                    "assignment_id": str(new.pk),
                    "title": new.title,
                    "lesson_tags_dropped": getattr(
                        new, tag_services.LESSON_TAGS_DROPPED, 0
                    ),
                }
            )
    return results


# --- the department registry (BE-F-12, W17) ---------------------------------------


def count_department_entries(department):
    return LibraryEntry.objects.filter(department_id=department.pk).count()


def move_department_entries(department, target):
    """The "reassign" choice: entries move to `target` (same school, checked
    by the delete flow). A title the target already holds with the same
    content gets W14's "(copy)" form, as an add would."""
    moved = 0
    with zero_credit_scope(MOVE):
        rows = LibraryEntry.objects.select_for_update().filter(
            department_id=department.pk
        )
        for row in rows.order_by("added_at", "id"):
            row.title = _free_title(target, row.title, row.raw_input_hash)
            row.department = target
            row.save(update_fields=["title", "department"])
            moved += 1
    return moved


def delete_department_entries(department):
    with zero_credit_scope(DELETE):
        _, per_model = LibraryEntry.objects.filter(department_id=department.pk).delete()
    return per_model.get(LibraryEntry._meta.label, 0)
