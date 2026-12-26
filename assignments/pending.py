"""An assignment made from typed text in the background exists only once it
is ready (owner, 2026-12-13).

create-async used to save a DRAFT before the AI had read the text: it showed
everywhere with no questions, and stayed when processing failed. Now:

* `claim` (the request) saves a PendingAssignment with its tracked task. Its
  id is the id the 202 promises.
* `load` (the worker) gives the Assignment to fill in, not yet saved.
* `lock_for_save` and `finish` run in the transaction that saves it: the
  Assignment appears, the pending row goes and the task is SUCCESS, together.
* `drop` removes the pending row in the transaction that fails or cancels
  the task (students.task_tracking), so it never appears and the same text
  can be sent again.
* `sweep` (Beat) ends what stopped without saying so.

Lock order: the task row, then the pending row. Work queued by code from
before this change has a saved Assignment and no pending row, and still runs.
"""

import logging
from contextlib import nullcontext
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from audit.context import trace_context
from audit.emitter import emit
from audit.enums import AuditAction, AuditOutcome, ErrorClass
from AutoGrader.reason_codes import REASON_CODES
from classrooms.models import teacher_can_reach_course, teacher_course_access_q
from students.exceptions import CourseNotReachableError
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
)
from students.task_tracking import (
    TASK_STOPPED_MESSAGE,
    TERMINAL_TASK_STATUSES,
    create_processing_task,
    mark_processing_task_failure,
    update_processing_task,
)
from users.models import CustomUser, UserTypes

from .duplicates import already_exists, clean_title, constraint_of
from .exceptions import AssignmentAlreadyExistsError, AssignmentStillProcessingError
from .models import Assignment, PendingAssignment
from .publishing import is_processed

logger = logging.getLogger(__name__)

CONSTRAINT = "unique_pending_assignment_per_course"

#: A task that has not moved for this long is not coming back. Well past a
#: broker redelivery (an hour) and the longest extraction.
STALE_AFTER = timedelta(hours=6)
SWEEP_BATCH = 200

ENDED = Q(processing_task__status__in=TERMINAL_TASK_STATUSES)

#: What the teacher chose, carried from the request to the Assignment.
#: `category` is read again at the save: it may be deleted while the AI
#: works.
CARRIED = (
    "course",
    "category",
    "relative_weight",
    "title",
    "raw_input",
    "raw_input_hash",
    "due_date",
    "auto_grade_on_due_date",
    "status",
    "requested_status",
)


class NothingToDo(Exception):
    """This run has no assignment to make: it was made already, or its task
    has ended. No AI call, and the task's result stands."""


# -- the request -------------------------------------------------------------


def _same_one(assignment):
    if assignment.title is None:
        return PendingAssignment.objects.none()
    return PendingAssignment.objects.filter(
        course=assignment.course,
        title=clean_title(assignment.title),
        raw_input_hash=assignment.raw_input_hash,
    )


def refuse_if_processing(assignment, user):
    """Raise AssignmentStillProcessingError when the course has the same
    title and text in progress. One whose task has ended is not in the way,
    and is cleared."""
    row = _same_one(assignment).select_related("processing_task").first()
    if row is None or _clear_if_ended(row.processing_task_id):
        return
    # The task is named only to the teacher who can open it.
    task = row.processing_task
    mine = task.requested_by_id == user.pk and task.celery_task_id
    raise AssignmentStillProcessingError(
        params={"task_id": task.celery_task_id} if mine else None
    )


def claim(assignment, *, requested_by):
    """Save the unsaved `assignment` as pending, with its tracked task, and
    return the task. Refuses a duplicate of one that exists or is still
    processing. The caller dispatches the task after this has committed."""
    with transaction.atomic():
        task = create_processing_task(
            requested_by=requested_by,
            task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
            meta={"step": "Queued for assignment extraction"},
        )
        row = PendingAssignment(
            id=assignment.id,
            processing_task=task,
            **{field: getattr(assignment, field) for field in CARRIED},
        )
        row.title = clean_title(row.title)
        for last_try in (False, True):
            try:
                with transaction.atomic():
                    row.save(force_insert=True)
                break
            except IntegrityError as error:
                if constraint_of(error) != CONSTRAINT:
                    raise
                # Returns when the one in the way has ended: try once more.
                refuse_if_processing(assignment, requested_by)
                if last_try:
                    raise AssignmentStillProcessingError() from error
        # After the insert, so one that finished meanwhile is seen: the
        # insert waits for the transaction that replaces its pending row.
        if already_exists(assignment):
            raise AssignmentAlreadyExistsError()
    return task


def readable(user, pk):
    """The assignment `user` is waiting for, as GET /assignments/{id} shows
    it while the AI works (an unsaved Assignment), or None."""
    if user.user_type != UserTypes.TEACHER:
        return None
    row = (
        PendingAssignment.objects.filter(
            teacher_course_access_q(user, prefix="course__"), pk=pk
        )
        .exclude(ENDED)
        .select_related("course", "category")
        .first()
    )
    return _as_assignment(row) if row is not None else None


def _as_assignment(row):
    assignment = Assignment(
        id=row.id, **{field: getattr(row, field) for field in CARRIED}
    )
    assignment.created_at = row.created_at
    return assignment


# -- the worker --------------------------------------------------------------


def load(assignment_id, user, processing_task_id):
    """The assignment an extraction run fills in: the pending one (unsaved),
    or the saved one that older code queued. Raises NothingToDo, or
    CourseNotReachableError before any AI call."""
    row = (
        PendingAssignment.objects.filter(pk=assignment_id)
        .exclude(ENDED)
        .select_related("course__session", "category")
        .first()
    )
    if row is not None:
        if not teacher_can_reach_course(user, row.course):
            raise CourseNotReachableError()
        return _as_assignment(row)

    task = BackgroundProcessingTask.objects.filter(pk=processing_task_id).first()
    assignment = Assignment.objects.filter(pk=assignment_id).first()
    if assignment is None:
        if task is not None and task.status in TERMINAL_TASK_STATUSES:
            raise NothingToDo()
        # The pending row went with its course.
        raise CourseNotReachableError()
    if task is not None and is_processed(assignment):
        # Saved by a run that stopped before it could say so.
        update_processing_task(
            task.pk, status=BackgroundTaskStatus.SUCCESS, finished=True, error=""
        )
        raise NothingToDo()
    return assignment


def lock_for_save(assignment, data, user, processing_task_id):
    """Inside the final save, with the task row locked: hold the pending row
    and take what may have changed while the AI worked."""
    row = (
        PendingAssignment.objects.select_for_update(of=("self",))
        .filter(pk=assignment.pk, processing_task_id=processing_task_id)
        .exclude(ENDED)
        .select_related("course__session")
        .first()
    )
    if row is None:
        task = BackgroundProcessingTask.objects.filter(pk=processing_task_id).first()
        if task is not None and task.status in TERMINAL_TASK_STATUSES:
            raise NothingToDo()
        raise CourseNotReachableError()
    if not teacher_can_reach_course(CustomUser.objects.get(pk=user.pk), row.course):
        raise CourseNotReachableError()
    assignment.category_id = row.category_id


def finish(assignment, user, processing_task_id):
    """Still inside it, with the Assignment saved: the pending row goes and
    the task succeeds."""
    PendingAssignment.objects.filter(pk=assignment.pk).delete()
    BackgroundProcessingTask.objects.filter(pk=processing_task_id).update(
        assignment=assignment
    )
    update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.SUCCESS,
        finished=True,
        error="",
    )
    emit(
        AuditAction.ASSIGNMENT_CREATE,
        actor=user,
        target_type="Assignment",
        target_id=assignment.pk,
        metadata={"course_id": str(assignment.course_id)},
    )


# -- the end without an assignment -------------------------------------------


def drop(task):
    """Remove the pending row of a task that has just ended without making
    its assignment. The caller holds the task's lock. A failure is audited
    with ids and its code, never the text."""
    row = PendingAssignment.objects.filter(processing_task=task).first()
    if row is None:
        return
    assignment_id, course_id = row.pk, row.course_id
    row.delete()
    if task.status != BackgroundTaskStatus.FAILURE:
        return
    spec = REASON_CODES.get(task.reason_code)
    # Error reference (owner OK, 2026-12-26): under the task's stored trace,
    # the `reference` tasks/status gives, whichever worker or sweep ends it.
    with trace_context(task.trace_id) if task.trace_id else nullcontext():
        emit(
            AuditAction.ASSIGNMENT_CREATE,
            actor=task.requested_by,
            target_type="Assignment",
            target_id=assignment_id,
            outcome=AuditOutcome.FAILURE,
            error_class=spec.error_class if spec else ErrorClass.SYSTEM,
            reason_code=task.reason_code or None,
            metadata={"course_id": str(course_id)},
        )


def _locked(task_id):
    return BackgroundProcessingTask.objects.select_for_update().filter(pk=task_id)


def _clear_if_ended(task_id):
    with transaction.atomic():
        task = _locked(task_id).first()
        if task is not None and task.status not in TERMINAL_TASK_STATUSES:
            return False
        if task is not None:
            drop(task)
    return True


def _stale_ids(cutoff):
    return list(
        PendingAssignment.objects.filter(
            ENDED | Q(processing_task__updated_at__lt=cutoff)
        )
        .order_by("created_at")
        .values_list("processing_task_id", flat=True)[:SWEEP_BATCH]
    )


def sweep(now=None):
    """End what stopped without saying so: a pending row whose task has
    ended (the credit-hold sweep fails a task on its own), or whose task has
    not moved for STALE_AFTER. Each is checked again under its task's lock."""
    cutoff = (now or timezone.now()) - STALE_AFTER
    stopped = cleared = 0
    for task_id in _stale_ids(cutoff):
        with transaction.atomic():
            task = _locked(task_id).first()
            if task is None:
                continue
            if task.status in TERMINAL_TASK_STATUSES:
                drop(task)
                cleared += 1
            elif task.updated_at < cutoff:
                mark_processing_task_failure(
                    task.pk, None, fallback_message=TASK_STOPPED_MESSAGE
                )
                stopped += 1
    if stopped or cleared:
        logger.warning("Pending assignments: %s stopped, %s cleared", stopped, cleared)
    return {"stopped": stopped, "cleared": cleared}
