from __future__ import annotations

import logging
from contextlib import contextmanager

from celery import current_task
from celery.result import AsyncResult
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from audit.emitter import resolve_trace_id
from AutoGrader.celery import app as celery_app
from AutoGrader.dispatch import (
    BROKER_UNAVAILABLE_ERRORS,
    ProcessingTemporarilyUnavailable,
)
from AutoGrader.error_messages import (
    DEFAULT_ERROR_MESSAGE,
    describe_background_task_error,
)
from AutoGrader.reason_codes import (
    CodedError,
    credit_refusal_variant,
    is_user_error,
    reason_of,
)
from AutoGrader.request_context import reset_request_id, set_request_id
from AutoGrader.safe_logging import describe_error_for_log
from billing import cancel_charge
from billing.errors import InsufficientCreditsError
from billing.refusals import is_permanent_refusal, log_refusal

from .exceptions import InsufficientCreditsMidBatchError, TaskCancelledError
from .models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    BatchUploadSession,
)

logger = logging.getLogger(__name__)

TERMINAL_TASK_STATUSES = {
    BackgroundTaskStatus.CANCELLED,
    BackgroundTaskStatus.SUCCESS,
    BackgroundTaskStatus.FAILURE,
}

# Kept as aliases (rather than importing AutoGrader.error_messages directly
# at every call site) so existing imports of these two names keep working.
DEFAULT_TASK_FAILURE_MESSAGE = DEFAULT_ERROR_MESSAGE
TASK_STOPPED_MESSAGE = (
    "This task stopped unexpectedly before it could finish. "
    "Please try again, or contact support if this continues."
)
describe_task_error = describe_background_task_error


def create_processing_task(
    *,
    requested_by,
    task_type,
    batch_session=None,
    assignment=None,
    submission=None,
    file_name=None,
    meta=None,
    item_index=None,
):
    """A tracked item. `item_index` is its 1-based position in its batch
    (upload order). Its trace_id is the dispatching request's server trace
    (resolve_trace_id), so the item's `reference` resolves to its audit
    events (FR-A-07 S7a, QA-ERR-04)."""
    return BackgroundProcessingTask.objects.create(
        requested_by=requested_by,
        batch_session=batch_session,
        assignment=assignment,
        submission=submission,
        item_index=item_index,
        trace_id=resolve_trace_id(),
        task_type=task_type,
        file_name=file_name,
        meta=meta or {},
    )


def attach_celery_task(processing_task_id, celery_task_id):
    if not processing_task_id or not celery_task_id:
        return

    BackgroundProcessingTask.objects.filter(id=processing_task_id).update(
        celery_task_id=str(celery_task_id), updated_at=timezone.now()
    )


@contextmanager
def sent_under_its_trace(processing_task):
    """Error reference (owner OK, 2026-12-26): send the message under the
    item's stored trace_id, so the worker runs under it (celery_signals
    stamps the current request id on the message) and its audit events and
    logs carry the `reference` the item shows. Inside the request that made
    the item the two are the same; a queue promotion or a beat task has its
    own id, or none. An old row with no trace keeps the current id."""
    trace_id = getattr(processing_task, "trace_id", None)
    if not trace_id:
        yield
        return
    token = set_request_id(str(trace_id))
    try:
        yield
    finally:
        reset_request_id(token)


def launch_processing_task(
    task_callable, processing_task, *args, _celery_task_id=None, **kwargs
):
    """Dispatch the task for `processing_task`.

    `_celery_task_id` (Epic B1a, flag-on door launches only) is the Celery id
    the door already wrote on the row and returned to the client; it goes to
    apply_async, never into the task's kwargs. Without it the dispatch is
    today's delay()."""
    kwargs["processing_task_id"] = str(processing_task.id)
    try:
        with sent_under_its_trace(processing_task):
            if _celery_task_id is None:
                async_result = task_callable.delay(*args, **kwargs)
            else:
                async_result = task_callable.apply_async(
                    args=args, kwargs=kwargs, task_id=_celery_task_id
                )
    except BROKER_UNAVAILABLE_ERRORS as exc:
        # The broker (Redis) is unreachable. This is not the task failing -
        # it never got dispatched - so the caller gets a clean, typed error
        # instead of a raw connection traceback surfacing as a generic 500.
        mark_processing_task_failure(processing_task.id, exc)
        if _celery_task_id is not None:
            _return_door_hold(processing_task.id)
        raise ProcessingTemporarilyUnavailable() from exc
    except Exception as exc:
        mark_processing_task_failure(processing_task.id, exc)
        if _celery_task_id is not None:
            _return_door_hold(processing_task.id)
        raise
    attach_celery_task(processing_task.id, async_result.id)
    return async_result


def _return_door_hold(processing_task_id):
    """Epic B1a (NOTES §15g): a door file whose message never went out gives
    its hold back; no sweep or backstop covers an unstarted item yet."""
    from billing import holds as credit_holds
    from billing.models import HoldState

    row = (
        BackgroundProcessingTask.objects.filter(
            pk=processing_task_id, hold_state=HoldState.HELD, job__isnull=False
        )
        .select_related("job")
        .first()
    )
    if row is not None:
        credit_holds.fail_item(row.job, item=row)


def get_processing_task(task_id, requested_by=None):
    queryset = BackgroundProcessingTask.objects.select_related(
        "assignment",
        "submission",
        "batch_session",
        "submission__assignment",
        "assignment__course",
        "submission__student",
    )
    if requested_by is not None:
        queryset = queryset.filter(requested_by=requested_by)
    return queryset.filter(celery_task_id=str(task_id)).first()


def get_processing_task_by_id(processing_task_id):
    if not processing_task_id:
        return None
    return BackgroundProcessingTask.objects.filter(id=processing_task_id).first()


def merge_task_meta(current_meta, new_meta):
    merged = dict(current_meta or {})
    merged.update(new_meta or {})
    return merged


def update_processing_task(
    processing_task_id,
    *,
    status=None,
    meta=None,
    error=None,
    started=False,
    finished=False,
    reason_code=None,
):
    if not processing_task_id:
        return None

    with transaction.atomic():
        task = (
            BackgroundProcessingTask.objects.select_for_update()
            .filter(id=processing_task_id)
            .first()
        )

        if not task:
            return None

        if (
            task.status == BackgroundTaskStatus.CANCELLED
            and status in TERMINAL_TASK_STATUSES
        ):
            # The worker is done with it: what the cancel cost is known.
            ended = cancel_charge.at_worker_end(task)
            if ended is not None:
                meta = merge_task_meta(meta, {cancel_charge.META_KEY: ended})

        if task.status in TERMINAL_TASK_STATUSES and status not in {
            None,
            task.status,
        }:
            if meta:
                task.meta = merge_task_meta(task.meta, meta)
                task.save(update_fields=["meta", "updated_at"])
            return task

        update_fields = ["updated_at"]

        if status and task.status != status:
            task.status = status
            update_fields.append("status")

        if meta:
            task.meta = merge_task_meta(task.meta, meta)
            update_fields.append("meta")

        if error is not None:
            task.error = error
            update_fields.append("error")

        if reason_code is not None:
            task.reason_code = reason_code
            update_fields.append("reason_code")

        if started and not task.started_at:
            task.started_at = timezone.now()
            update_fields.append("started_at")

        if finished and not task.finished_at:
            task.finished_at = timezone.now()
            update_fields.append("finished_at")

        task.save(update_fields=update_fields)
        _drop_pending_assignment(task)
        return task


def _drop_pending_assignment(task):
    """Owner, 2026-12-13: an assignment whose create failed or was cancelled
    never appears. Its pending row goes in the transaction that ends the
    task. No query for any other task or status."""
    if (
        task.task_type != BackgroundTaskType.ASSIGNMENT_EXTRACTION
        or task.status
        not in (BackgroundTaskStatus.FAILURE, BackgroundTaskStatus.CANCELLED)
    ):
        return
    from assignments.pending import drop

    drop(task)


def claim_processing_task_start(processing_task_id, *, stale_after, meta=None):
    """
    Idempotency claim for tasks that have no domain-level claim of their
    own (answer extraction, unlike grading, has no RUNNING state on the
    row it writes). One conditional UPDATE: PENDING → STARTED, or a STARTED
    row whose started_at is older than `stale_after` (a worker that died
    holding it) → STARTED again with a fresh started_at. Returns True when
    this execution won. A Redis redelivery of the same message while the
    original is still running loses, and must skip the billed work rather
    than run it a second time.

    Without a processing_task_id there is nothing to claim; the caller
    proceeds (untracked flows keep today's behaviour).
    """
    if not processing_task_id:
        return True

    now = timezone.now()
    with transaction.atomic():
        won = (
            BackgroundProcessingTask.objects.filter(id=processing_task_id)
            .filter(
                Q(status=BackgroundTaskStatus.PENDING)
                | Q(
                    status=BackgroundTaskStatus.STARTED,
                    started_at__lt=now - stale_after,
                )
            )
            .update(status=BackgroundTaskStatus.STARTED, started_at=now, updated_at=now)
        )
        if won and meta:
            task = BackgroundProcessingTask.objects.get(id=processing_task_id)
            task.meta = merge_task_meta(task.meta, meta)
            task.save(update_fields=["meta", "updated_at"])
    if won:
        _note_begun_here(processing_task_id)
    return bool(won)


def already_succeeded(processing_task_id):
    """Whether this is a second delivery of a task that already finished well.
    The caller returns at once: the row, its result and the charge stay as they
    are. Only SUCCESS counts: no rerun (a Celery retry, a user's retry, a parked
    or queued item) starts from it, and a FAILURE row may still be run again."""
    if not processing_task_id:
        return False
    done = BackgroundProcessingTask.objects.filter(
        id=processing_task_id, status=BackgroundTaskStatus.SUCCESS
    ).exists()
    if done:
        logger.info("Task %s already succeeded: redelivery skipped", processing_task_id)
    return done


def metered_task_id(processing_task_id):
    """The task row a metered unit may bill through, or None for a unit of its
    own. A FAILURE row's job is closed and the entry rule refuses it, but the
    row can be run again, so that run opens a fresh unit."""
    if (
        not processing_task_id
        or BackgroundProcessingTask.objects.filter(
            id=processing_task_id, status=BackgroundTaskStatus.FAILURE
        ).exists()
    ):
        return None
    return processing_task_id


def mark_processing_task_started(processing_task_id, meta=None):
    task = update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.STARTED,
        meta=meta,
        started=True,
    )
    if task is not None and task.status == BackgroundTaskStatus.STARTED:
        _note_begun_here(processing_task_id)
    return task


def wait_processing_task(processing_task_id):
    """Back to PENDING: the worker did nothing yet and will ask again later,
    so a cancel meanwhile is one before the start. A row cancelled just now is
    left as it is; the next delivery finds it."""
    if processing_task_id:
        BackgroundProcessingTask.objects.filter(
            pk=processing_task_id, status=BackgroundTaskStatus.STARTED
        ).update(
            status=BackgroundTaskStatus.PENDING,
            started_at=None,
            updated_at=timezone.now(),
        )


#: Our own attribute on Celery's request, which lives as long as a delivery.
_BEGUN = "begun_processing_task"


def _note_begun_here(processing_task_id):
    """Remember, for this delivery of the message only, that it is the one
    that works on the task."""
    if current_task:
        setattr(current_task.request, _BEGUN, str(processing_task_id))


def _another_worker_may_have_it(processing_task_id):
    """Whether this is a second delivery of a cancelled task whose first
    worker may still be at its AI call. That worker settles the hold and says
    what the cancel cost. A try Celery planned itself (retries > 0) follows
    one that ended."""
    if not current_task or current_task.request.retries:
        return False
    begun = getattr(current_task.request, _BEGUN, None)
    if begun == str(processing_task_id):
        return False
    task = get_processing_task_by_id(processing_task_id)
    return task is not None and cancel_charge.of(task)[0]


def _discard_kept_file(processing_task):
    """Epic B1b-5 (Q3b, Q5): an upload item that succeeded or was cancelled
    no longer needs its kept file. Upload task types only: no query for any
    other task."""
    from .kept_uploads import discard

    discard(processing_task)


def _release_unused_hold(processing_task):
    """Epic B1b-6 (D6-c, NOTES §6.3): a held batch paper that ends before its
    metered unit returns its hold once. No query unless the row is HELD."""
    from billing.models import HoldState

    if (
        processing_task is None
        or processing_task.job_id is None
        or processing_task.hold_state != HoldState.HELD
    ):
        return
    from billing.batch_queue import release_unused_item_hold

    release_unused_item_hold(processing_task)


def _close_cancelled_queue(processing_task):
    """Epic B1b-8 (SM Q8-6): a cancel that leaves a queued batch with nothing
    to run closes it, so no expiry email is sent for it. No query unless the
    row has a job."""
    if processing_task is None or processing_task.job_id is None:
        return
    from billing.batch_queue import close_if_nothing_waits

    close_if_nothing_waits(processing_task)


def reopen_failed_task(processing_task):
    """Clear a failure recorded while the task's worker was still running, so
    the worker can end it as finished. Call it with the row locked, in the
    transaction that saves the task's result. True if there was one; a
    cancelled row is never reopened."""
    return bool(
        BackgroundProcessingTask.objects.filter(
            pk=processing_task.pk, status=BackgroundTaskStatus.FAILURE
        ).update(
            status=BackgroundTaskStatus.STARTED,
            error="",
            reason_code="",
            finished_at=None,
            dismissed_at=None,
            updated_at=timezone.now(),
        )
    )


def mark_processing_task_success(processing_task_id, meta=None):
    processing_task = update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.SUCCESS,
        meta=meta,
        finished=True,
        error="",
    )
    _discard_kept_file(processing_task)
    _release_unused_hold(processing_task)
    return processing_task


def mark_processing_task_failure(
    processing_task_id, error, meta=None, *, fallback_message=None, parked=False
):
    # FR-A-07 (S7c): a credit refusal after part of the batch already ran is
    # the mid-batch code, and it stops the rest of the batch. N1 (owner,
    # 2026-11-19): not for a file parked at the door (`parked`), including
    # one whose door hold lost the race for the free balance. Only that file
    # is affected; its siblings hold their own credits.
    if not parked:
        error = batch_credit_refusal(processing_task_id, error)
    # H-281: session-results re-derives the remediation from the stored code
    # alone, so an individual teacher's credit refusal stores its variant.
    variant = credit_refusal_variant(error)
    if variant is not None:
        meta = merge_task_meta(meta, {"message_variant": variant})
    if is_permanent_refusal(error):
        log_refusal(logger, f"Background task {processing_task_id}", error)
    elif is_user_error(error):
        # E2E F8: the user's error (an unreadable or unsupported file and
        # the like) is an expected outcome: a warning, class only.
        logger.warning(
            "Background task %s failed (user error): %s",
            processing_task_id,
            describe_error_for_log(error),
        )
    elif isinstance(error, BaseException):
        # H-208: the error's class (and, for a fault that is not a broker
        # outage, its frames), never its text or a traceback.
        logger.error(
            "Background task %s failed: %s",
            processing_task_id,
            describe_error_for_log(error),
        )

    processing_task = update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.FAILURE,
        meta=meta,
        error=describe_task_error(error, fallback_message),
        finished=True,
        # FR-A-07 (S7a): the failure's own code. An unclassified fault
        # stores none and reads as error_class SYSTEM (session-results).
        reason_code=failure_reason_code(error),
    )
    _discard_refused_kept_file(processing_task)
    _release_unused_hold(processing_task)
    return processing_task


def _discard_refused_kept_file(processing_task):
    """Epic B1b-6a (SM, NOTES §6.0): a refused upload can never be retried,
    so its kept file goes, as on cancel. A code a kept file can retry
    keeps it, and so does an unclassified failure (code "")."""
    from .kept_uploads import KEEPABLE_TYPES

    if (
        processing_task is None
        or processing_task.task_type not in KEEPABLE_TYPES
        or not processing_task.reason_code
    ):
        return
    from .item_retry import upload_code_retryable

    if not upload_code_retryable(processing_task.reason_code):
        _discard_kept_file(processing_task)


def failure_reason_code(error):
    """The FR-A-06 code a failure carries (a CodedError or one of the two
    refusals), or "" for an unclassified fault."""
    reason = reason_of(error) if isinstance(error, BaseException) else None
    return reason[0].value if reason else ""


def record_refused_item(*, requested_by, task_type, error, **fields):
    """An item refused before anything was dispatched for it (a file too
    large for its batch): a tracked FAILURE with the refusal's code and
    message, and no Celery task, so the rest of the batch still runs."""
    item = create_processing_task(
        requested_by=requested_by, task_type=task_type, **fields
    )
    mark_processing_task_failure(item.id, error)
    item.refresh_from_db()
    return item


def record_parked_item(
    *, requested_by, task_type, error, uploaded_file, relaunch=None, **fields
):
    """H-223: a batch file parked at the door for lack of credits. Its file
    is kept like an accepted file's (owner, 2026-11-18): the KeptUpload row
    is written with the refused item, in one transaction, so the teacher can
    retry it by hand after a top-up with no re-upload. No hold and no charge.
    Storage down: DoorFile's fallback (not kept, counted), and the item is
    still recorded."""
    from .kept_uploads import DoorFile

    door_file = DoorFile(uploaded_file)
    try:
        with transaction.atomic():
            item = create_processing_task(
                requested_by=requested_by,
                task_type=task_type,
                file_name=uploaded_file.name,
                **fields,
            )
            door_file.attach(item, relaunch=relaunch)
            # The credit refusal is retryable from a kept file, so
            # _discard_refused_kept_file leaves the file in place.
            mark_processing_task_failure(item.id, error, parked=True)
    except BaseException:
        door_file.discard()
        raise
    item.refresh_from_db()
    return item


def mark_processing_task_cancelled(processing_task_id, meta=None):
    if _another_worker_may_have_it(processing_task_id):
        return get_processing_task_by_id(processing_task_id)
    processing_task = update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.CANCELLED,
        meta=meta,
        finished=True,
    )
    _discard_kept_file(processing_task)
    _release_unused_hold(processing_task)
    return processing_task


def ensure_task_not_cancelled(processing_task_id, *, message=None):
    if not processing_task_id:
        return

    task = (
        BackgroundProcessingTask.objects.only("status")
        .filter(id=processing_task_id)
        .first()
    )

    if task and task.status == BackgroundTaskStatus.CANCELLED:
        raise TaskCancelledError(message or "Task cancelled by user.")


def lock_processing_task_for_final_save(processing_task_id, *, message=None):
    """
    Lock the tracked task while committing a cancellable task's final artifact.

    This closes the race where a worker checks for cancellation, a user cancels,
    and the worker then saves an assignment anyway using stale in-memory data.
    """
    if not processing_task_id:
        return None

    task = (
        BackgroundProcessingTask.objects.select_for_update()
        .filter(id=processing_task_id)
        .first()
    )

    if task and task.status == BackgroundTaskStatus.CANCELLED:
        raise TaskCancelledError(message or "Task cancelled by user.")

    return task


class TaskAlreadyFinishedError(Exception):
    """Another delivery of the same task saved its work first."""


def finish_saved_task(processing_task_id, meta):
    """End a task as SUCCESS in the transaction that saves its work: call it
    last there (owner, 2026-12-13). A cancel before it stops the save, and one
    after it finds a finished task. Raises TaskCancelledError, or
    TaskAlreadyFinishedError for a second delivery; both undo the save.

    A row marked failed while this worker was still running (a status check
    can do that) ends as finished too: the work is there."""
    from billing.holds import note_saved_after_failure

    task = lock_processing_task_for_final_save(processing_task_id)
    if task and task.status == BackgroundTaskStatus.SUCCESS:
        raise TaskAlreadyFinishedError()
    if task and reopen_failed_task(task):
        note_saved_after_failure()
    update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.SUCCESS,
        meta=meta,
        finished=True,
        error="",
    )


def log_error_after_save(processing_task_id, saved, error):
    """Whether `error` came once the task's work was saved and the task had
    finished: it is logged, by its type, for us to look at. It is neither a
    failed task nor a reason to run, and charge, it again."""
    if not saved or (processing_task_id and not already_succeeded(processing_task_id)):
        return False
    logger.error(
        "Background task %s: an error after its work was saved: %s",
        processing_task_id,
        describe_error_for_log(error),
    )
    return True


@contextmanager
def cancellable_final_save(processing_task_id, *, message=None):
    """
    Wrap a cancellable task's final DB write in the same lock+atomic pattern
    used for assignment creation, so a cancellation observed after the last
    cooperative check can't be raced by a save using stale in-memory data.

    Usage:
        with cancellable_final_save(processing_task_id):
            submission.save()
    """
    with transaction.atomic():
        task = lock_processing_task_for_final_save(processing_task_id, message=message)
        yield task


def _is_cancellable_assignment_artifact(processing_task):
    return processing_task.task_type == BackgroundTaskType.ASSIGNMENT_EXTRACTION


def cleanup_cancelled_task_artifacts(processing_task):
    """
    Remove assignment rows that exist only because a cancellable create task
    had already persisted them before cancellation was observed.

    An upload's assignment is never removed: it is saved only once the AI has
    read the file, and from then on it is the teacher's (owner, 2026-12-13).

    Re-extraction/update tasks are intentionally excluded: those operate on real,
    pre-existing assignments and cancellation must leave the previous assignment
    intact.
    """
    if not processing_task or not _is_cancellable_assignment_artifact(processing_task):
        return None

    if not processing_task.assignment_id:
        return None

    # The assignment row belongs to the assignments app; asking its service
    # layer (rather than locking and deleting its model from here) keeps
    # the app boundary intact. Imported lazily because assignments.services
    # imports this module.
    from assignments.services import lock_placeholder_assignment_for_cleanup

    assignment = lock_placeholder_assignment_for_cleanup(processing_task.assignment_id)
    if assignment is None:
        logger.warning(
            "Skipping cleanup for cancelled task %s: assignment %s is missing "
            "or already has submissions.",
            processing_task.id,
            processing_task.assignment_id,
        )
        return None

    if (
        processing_task.task_type == BackgroundTaskType.ASSIGNMENT_EXTRACTION
        and assignment.questions
    ):
        # Typed text that was processed is the teacher's, however it ended.
        return None

    assignment_id = str(assignment.id)

    # Detach tracked tasks first; deleting the assignment would otherwise cascade
    # and erase the cancellation record the frontend still needs to poll.
    BackgroundProcessingTask.objects.filter(assignment_id=assignment.id).update(
        assignment=None
    )
    assignment.delete()

    processing_task.assignment = None
    processing_task.assignment_id = None
    processing_task.meta = merge_task_meta(
        processing_task.meta,
        {
            "cancelled_assignment_deleted": True,
            "deleted_assignment_id": assignment_id,
        },
    )
    processing_task.save(update_fields=["meta", "updated_at"])
    return assignment_id


class _JobChanged(Exception):
    """The task's credit job changed before its row was locked."""

    def __init__(self, job_id):
        super().__init__("the task's credit job changed")
        self.job_id = job_id


def cancel_processing_task(processing_task):
    task_id, job_id = processing_task.id, processing_task.job_id
    while True:
        try:
            processing_task, cancelled = _cancel_locked(task_id, job_id)
            break
        except _JobChanged as changed:
            # Its locks went with its transaction: again, with the new job.
            job_id = changed.job_id
    if not cancelled:
        return processing_task

    if processing_task.celery_task_id and not cancel_charge.was_started(
        processing_task
    ):
        # It only drops a message no worker has taken yet. A started task is
        # never stopped in the middle: its running AI call is paid for and its
        # cost is known only from the reply (owner, 2026-12-13).
        # The revoke is an accelerator, not the cancellation itself: the
        # CANCELLED row above is already committed, and every task observes
        # it cooperatively through ensure_task_not_cancelled /
        # cancellable_final_save. So an unreachable broker here must not
        # turn an already-recorded cancellation into a 500 for the user.
        try:
            # One broadcast. AsyncResult.revoke() is literally
            # app.control.revoke(id, ...) - this used to send both.
            celery_app.control.revoke(processing_task.celery_task_id)
        except BROKER_UNAVAILABLE_ERRORS as exc:
            logger.error(
                "Could not revoke celery task %s for cancelled processing task %s "
                "- broker unavailable (%s); the worker will observe the "
                "cancellation at its next cooperative check",
                processing_task.celery_task_id,
                processing_task.id,
                describe_error_for_log(exc),
            )

    return processing_task


def _cancel_locked(task_id, job_id):
    """Cancel the task in one transaction: (the task, whether this call
    cancelled it). Billing's lock order, so a cancel and the worker's charge
    wait for each other instead of deadlocking: the wallet of the task's
    job, then the task row. `job_id` is the job the caller read."""
    from billing.batch_queue import lock_wallet_before_item

    with transaction.atomic():
        lock_wallet_before_item(job_id)
        processing_task = BackgroundProcessingTask.objects.select_for_update().get(
            id=task_id
        )
        if processing_task.job_id != job_id:
            raise _JobChanged(processing_task.job_id)

        if processing_task.status in TERMINAL_TASK_STATUSES:
            return processing_task, False

        now = timezone.now()
        update_fields = ["status", "cancel_requested_at", "meta", "updated_at"]
        processing_task.meta = merge_task_meta(
            processing_task.meta,
            {cancel_charge.META_KEY: cancel_charge.at_cancel(processing_task)},
        )
        processing_task.status = BackgroundTaskStatus.CANCELLED
        processing_task.cancel_requested_at = now

        if not processing_task.finished_at:
            processing_task.finished_at = now
            update_fields.append("finished_at")

        processing_task.save(update_fields=update_fields)
        _drop_pending_assignment(processing_task)
        cleanup_cancelled_task_artifacts(processing_task)
        if not cancel_charge.was_started(processing_task):
            # A started one's worker pays from it, or gives it back.
            _release_unused_hold(processing_task)
        _close_cancelled_queue(processing_task)
    return processing_task, True


def normalize_processing_task_status(processing_task):
    if processing_task.status in TERMINAL_TASK_STATUSES:
        return processing_task.status

    if not processing_task.celery_task_id:
        return processing_task.status

    # This runs inside status-poll GET views. The result backend is Redis,
    # so a broker outage here used to surface as a raw connection traceback
    # (a 500) on every poll, even though the DB row still holds a perfectly
    # good answer. The tracked status is the source of truth; the Celery
    # state is only consulted to notice a worker that died without
    # reporting back, so when it can't be read we fall back to the row.
    try:
        state = AsyncResult(processing_task.celery_task_id, app=celery_app).state
    except BROKER_UNAVAILABLE_ERRORS as exc:
        logger.warning(
            "Could not read celery state for processing task %s (celery id %s) "
            "- result backend unavailable (%s); reporting tracked status %s",
            processing_task.id,
            processing_task.celery_task_id,
            describe_error_for_log(exc),
            processing_task.status,
        )
        return processing_task.status

    if state == "REVOKED":
        processing_task = mark_processing_task_cancelled(
            processing_task.id, meta={"celery_state": state}
        )
        return processing_task.status

    if state == "FAILURE":
        processing_task = mark_processing_task_failure(
            processing_task.id,
            error=None,
            meta={"celery_state": state},
            fallback_message=TASK_STOPPED_MESSAGE,
        )
        return processing_task.status

    if state == "SUCCESS":
        processing_task = mark_processing_task_success(
            processing_task.id, meta={"celery_state": state}
        )
        return processing_task.status

    return processing_task.status


# -- FR-A-07 S7c: credits running out mid-batch (08a §4.5) -------------------


def _mid_batch_error(session_id):
    items = BackgroundProcessingTask.objects.filter(batch_session_id=session_id)
    total = (
        BatchUploadSession.objects.filter(pk=session_id)
        .values_list("total_files", flat=True)
        .first()
    )
    completed = items.filter(status=BackgroundTaskStatus.SUCCESS).count()
    return InsufficientCreditsMidBatchError(
        params={"completed": completed, "total": total or items.count()},
    )


def batch_credit_refusal(processing_task_id, error):
    """`error` itself, unless it is a plain credit refusal inside a batch in
    which another item has already started or finished. That is the
    mid-batch refusal (not the pre-flight one): the session is marked, so
    the items still to run stop before any provider call."""
    if not isinstance(error, InsufficientCreditsError) or isinstance(error, CodedError):
        return error
    session_id = (
        BackgroundProcessingTask.objects.filter(pk=processing_task_id)
        .values_list("batch_session_id", flat=True)
        .first()
    )
    if not session_id:
        return error
    went_ahead = (
        BackgroundProcessingTask.objects.filter(
            batch_session_id=session_id,
            status__in=(BackgroundTaskStatus.STARTED, BackgroundTaskStatus.SUCCESS),
        )
        .exclude(pk=processing_task_id)
        .exists()
    )
    if not went_ahead:
        return error
    BatchUploadSession.objects.filter(
        pk=session_id, credits_exhausted_at__isnull=True
    ).update(credits_exhausted_at=timezone.now())
    mid_batch = _mid_batch_error(session_id)
    mid_batch.__cause__ = error
    return mid_batch


def ensure_batch_has_credits(processing_task_id):
    """Stop an item whose batch already ran out of credits, BEFORE any
    provider call (so it is never charged): it fails with the same
    INSUFFICIENT_CREDITS_MID_BATCH as the item that ran out."""
    session_id = (
        BackgroundProcessingTask.objects.filter(pk=processing_task_id)
        .values_list("batch_session_id", flat=True)
        .first()
    )
    if (
        session_id
        and BatchUploadSession.objects.filter(
            pk=session_id, credits_exhausted_at__isnull=False
        ).exists()
    ):
        raise _mid_batch_error(session_id)


def clear_batch_credit_stop(session_id):
    """A resume (a retry after a top-up) lets the batch run again."""
    BatchUploadSession.objects.filter(pk=session_id).update(credits_exhausted_at=None)
