"""What a cancelled task costs (owner, 2026-12-13). THE ONE PLACE that decides.

* Cancelled before any AI call: nothing, and the hold goes back.
* Cancelled while the AI works: the real cost of every call that finished,
  with the one running at that moment. It is left to finish, its result isn't
  used, and no new call starts.
* Cancelled after the save: the task had finished, so it is charged as usual.
* A failure that isn't a cancel: nothing (NFR-CRD-04). So a run that failed
  before the cancel arrived costs nothing.
* A worker that dies after the cancel, before it could settle: with holds on,
  nothing (owner, 2026-12-14).

The teacher pays, also when a student cancels their own upload.

The unit of work that ends (billing.holds.metered_unit, and with holds off
billing.refunds.billing_refund_scope) asks `ended_by_cancel`, and keeps the
charge instead of dropping it. What became of it is noted on the task row,
under META_KEY: `pending` until the worker is done, then `credits` (raw units).
META_KEY is for the server only; `client_meta` takes it out of every reply.
"""

import contextlib
import contextvars
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q, Sum
from django.utils import timezone

from students.exceptions import TaskCancelledError
from students.models import BackgroundProcessingTask, BackgroundTaskStatus

from .models import CONVERSION_FACTOR, CreditUsageLog

META_KEY = "cancel_charge"
#: No task runs this long (the longest limit is 50 minutes): a worker that has
#: not reported back by then is gone.
WORKER_GONE_AFTER = timedelta(hours=1)

_running_task: contextvars.ContextVar = contextvars.ContextVar(
    "billing_running_task", default=None
)


@contextlib.contextmanager
def running_task(processing_task_id):
    """The tracked task whose AI work runs inside this block. A block with no
    task of its own (a nested unit) keeps the one around it."""
    if not processing_task_id:
        yield
        return
    token = _running_task.set(processing_task_id)
    try:
        yield
    finally:
        _running_task.reset(token)


def _is_cancelled(processing_task_id):
    return BackgroundProcessingTask.objects.filter(
        pk=processing_task_id, status=BackgroundTaskStatus.CANCELLED
    ).exists()


def stop_if_cancelled():
    """Raise TaskCancelledError if the running task was cancelled: asked
    before the provider is tried again."""
    task_id = _running_task.get()
    if task_id and _is_cancelled(task_id):
        raise TaskCancelledError("Task cancelled by user.")


def ended_by_cancel(error):
    """Whether the block that `error` ends was cancelled. Asked the moment the
    error arrives: a cancel already there came first, whatever the run then
    raised (a reply it could not use, a failed last call)."""
    if isinstance(error, TaskCancelledError):
        return True
    task_id = _running_task.get()
    return bool(task_id) and _is_cancelled(task_id)


def as_cancelled(error):
    """The error a cancelled block ends with: a TaskCancelledError, so every
    task ends as cancelled, not failed, and no retry starts. Signals to the
    process itself (a kill, a shutdown) stay as they are."""
    if isinstance(error, TaskCancelledError) or not isinstance(error, Exception):
        return error
    return TaskCancelledError("Task cancelled by user.")


# --------------------------------------------------------------------------
# What the task row says about it
# --------------------------------------------------------------------------


def has_started(task):
    """Whether a worker has taken the task's message."""
    return task.started_at is not None or task.status == BackgroundTaskStatus.STARTED


def at_cancel(task):
    """The note for a task being cancelled now. A worker that started it still
    has to say what the AI used; nothing else runs it."""
    return {"pending": True} if has_started(task) else {"pending": False, "credits": 0}


def was_started(task):
    """has_started, asked of a task just cancelled: its note remembers."""
    return bool(task.meta[META_KEY]["pending"])


def note_credits(raw):
    """What the running task's cancelled work was charged (raw units)."""
    task_id = _running_task.get()
    if not task_id:
        return
    with transaction.atomic():
        row = (
            BackgroundProcessingTask.objects.select_for_update()
            .filter(pk=task_id, status=BackgroundTaskStatus.CANCELLED)
            .first()
        )
        if row is None:
            return
        note = {**(row.meta or {}).get(META_KEY, {}), "credits": int(raw or 0)}
        row.meta = {**(row.meta or {}), META_KEY: note}
        row.save(update_fields=["meta", "updated_at"])


def note_charges(billing_task_ids):
    """note_credits for charges made call by call (holds off)."""
    if _running_task.get():
        note_credits(_standing(billing_task_ids))


def at_worker_end(task):
    """The note once the worker is done with a cancelled task, or None if the
    task has none. A run that ended before it could note its charge (a killed
    worker, then a second delivery) is read from the books."""
    note = (task.meta or {}).get(META_KEY)
    if note is None:
        return None
    credits = note.get("credits")
    return {
        "pending": False,
        "credits": credits_in_books(task) if credits is None else credits,
    }


def credits_in_books(task):
    """What the task's AI calls were charged and not given back, raw units."""
    from ai_processor.models import AICallRecord

    return _standing(
        list(
            AICallRecord.objects.filter(
                processing_task_id=task.pk, task_id__isnull=False
            ).values_list("task_id", flat=True)
        )
    )


def _standing(billing_task_ids):
    if not billing_task_ids:
        return 0
    return (
        CreditUsageLog.objects.filter(
            task_id__in=[str(task_id) for task_id in set(billing_task_ids)],
            is_refunded=False,
        ).aggregate(total=Sum("amount"))["total"]
        or 0
    )


def client_meta(meta):
    """The task's meta as a reply may carry it."""
    return {key: value for key, value in (meta or {}).items() if key != META_KEY}


def of(task):
    """(charge_pending, raw credits charged or None) of a cancelled task;
    (False, None) for any other, and for one cancelled before this rule. No
    query, unless its worker died before it could say."""
    note = (task.meta or {}).get(META_KEY)
    if task.status != BackgroundTaskStatus.CANCELLED or note is None:
        return False, None
    if not note.get("pending"):
        return False, note.get("credits", 0)
    cancelled_at = task.cancel_requested_at or task.updated_at
    if timezone.now() - cancelled_at < WORKER_GONE_AFTER:
        return True, None
    credits = note.get("credits")
    return False, credits_in_books(task) if credits is None else credits


# --------------------------------------------------------------------------
# What the teacher reads (owner-approved, 2026-12-13; change only with a new
# approval). Students never see any of it: the views leave it out.
# --------------------------------------------------------------------------

COST_NOT_KNOWN = (
    "Cancelled. You'll be charged only for the work the AI had already done."
)
COST_KNOWN = (
    "Cancelled. You were charged {credits} for the work the AI had already done."
)
NOT_CHARGED = "Cancelled. You weren't charged."
USAGE_NOTE = (
    "Cancelled while the AI was working. You were charged for the work it had "
    "already done."
)

#: The keys a student's reply never has.
REPLY_KEYS = ("charge_pending", "credits_charged", "charge_message")


def ai_credits(raw):
    """Raw units as AI credits, exactly: a Decimal with no trailing zeros. One
    raw unit is 0.001, so a charge never reads as 0."""
    value = (Decimal(raw) / CONVERSION_FACTOR).normalize()
    return value.quantize(Decimal(1)) if value == value.to_integral() else value


def message(pending, raw):
    if pending:
        return COST_NOT_KNOWN
    if not raw:
        return NOT_CHARGED
    amount = ai_credits(raw)
    unit = "AI credit" if amount == 1 else "AI credits"
    return COST_KNOWN.format(credits=f"{amount:,} {unit}")


def reply(task):
    """REPLY_KEYS for one task: nulls for one that isn't cancelled, or was
    cancelled before this rule."""
    pending, raw = of(task)
    known = pending or raw is not None
    return {
        "charge_pending": pending,
        "credits_charged": None if raw is None else float(ai_credits(raw)),
        "charge_message": message(pending, raw) if known else None,
    }


def batch_reply(cancelled, others_finished):
    """REPLY_KEYS for a batch cancelled now. `cancelled`: every cancelled task
    of the batch, also one cancelled on its own before. "You weren't charged"
    only if that is true of the whole batch; no sentence when nothing is
    running but a file of it was charged (finished, or cancelled halfway)."""
    costs = [of(task) for task in cancelled]
    pending = any(running for running, _ in costs)
    free = bool(costs) and not others_finished and not any(raw for _, raw in costs)
    return {
        "charge_pending": pending,
        "credits_charged": 0.0 if free and not pending else None,
        "charge_message": message(pending, 0) if free or pending else None,
    }


def with_usage_note(logs):
    """CreditUsageLog rows with `for_cancelled_task`: whether the charge is
    for a task cancelled while the AI worked. Part of the same query. A charge
    given back (an earlier try that failed) isn't."""
    from ai_processor.models import AICallRecord

    return logs.annotate(
        for_cancelled_task=ExpressionWrapper(
            Q(is_refunded=False)
            & Exists(
                AICallRecord.objects.filter(
                    task_id=OuterRef("task_id"),
                    processing_task_id__in=BackgroundProcessingTask.objects.filter(
                        status=BackgroundTaskStatus.CANCELLED
                    ).values("pk"),
                )
            ),
            output_field=BooleanField(),
        )
    )
