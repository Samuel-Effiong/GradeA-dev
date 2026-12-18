"""The measure of an upload quote's files (plan rev 3 sections 4 and 7;
BE-B-03/04/09).

`measure_quote_file` (students.tasks) is a ZERO-CREDIT task: it loads a quote
file's kept bytes, checks their sha256, runs the door's own preparation
(`AssignmentProcessingService.prepare_ai_content`, what `_estimate_for` runs)
and keeps the per-page image tokens (`page_tokens_of`). The figure is then
`estimate_from_page_tokens` against the live text part, so it is the door's
number for these bytes at that moment. It makes no AI call, takes no hold and
writes no ledger row.

It runs on its own queue `quote_measure`, consumed by the existing worker
service (declared in CELERY_TASK_QUEUES, so any worker started without -Q
consumes it; SM ruling 2026-11-19: no second worker service in v1). One Celery worker has one
concurrency for all its queues, so "low concurrency" is enforced here: a cache
counter lets at most UPLOAD_QUOTE_MEASURE_CONCURRENCY measures run at once, so
measures never take more than that many worker slots from grading.

A freed slot starts the next waiting file at once (F5, owner Q20 A,
2026-11-23; before, a file that found every slot taken retried on a 15-second
countdown). `run`: a task that finds no slot ends; the waiting file is taken
by a run that holds one. A run takes the oldest STORED file of an open quote
(FIFO, so teachers are served in upload order) until none is left or
RUN_SECONDS pass, then lets its slot go and hands the oldest file still
waiting to a new task. Why no file waits on a free slot: a task refused a
slot was refused because a run held one (the oldest increment still on the
counter is a holder's), and that run looks for waiting files after it lets
its slot go. Why no file is measured twice: a run claims a file by moving it
STORED -> MEASURING under a row lock that other runs skip (`skip_locked`), so
two runs, replicas or greenlets never claim the same row; a task's own file
is taken directly only when it is a MEASURING row left stale by a run that
died (`requeue_stuck`).

`requeue_stuck` (beat, every 5 minutes) asks again for files stored and
unmeasured for over 10 minutes, up to 3 attempts; after that the file is left
out of the figure as a file the door cannot estimate ("cannot estimate" is not
"certainly refused"), and counted. No file name is logged here.
"""

import logging
import time
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from ai_processor.call_estimates import page_tokens_of
from assignments.services import AssignmentProcessingService
from assignments.upload_prompts import BATCH_UPLOAD_PROMPT
from audit import metrics as audit_metrics
from AutoGrader.reason_codes import reason_of
from AutoGrader.word_files import WordConversionBusy
from students import kept_files
from students.models import UploadQuote, UploadQuoteFile
from students.upload_quotes import restart_clock

logger = logging.getLogger(__name__)

QUEUE = "quote_measure"
SLOTS_KEY = "upload_quote_measure_slots"
SLOTS_TTL = 2 * 60 * 60
#: A run lets its slot go and hands on after this, so one task stays short.
RUN_SECONDS = 240
STORAGE_RETRY_COUNTDOWN = 60
STALE_AFTER = timedelta(minutes=10)
ALARM_AFTER = timedelta(minutes=30)
MAX_ATTEMPTS = 3

State = UploadQuoteFile.State


def acquire():
    """Take one measure slot; False when UPLOAD_QUOTE_MEASURE_CONCURRENCY are
    already taken."""
    cache.add(SLOTS_KEY, 0, timeout=SLOTS_TTL)
    taken = cache.incr(SLOTS_KEY)
    if taken > settings.UPLOAD_QUOTE_MEASURE_CONCURRENCY:
        cache.decr(SLOTS_KEY)
        return False
    return True


def release():
    try:
        if cache.decr(SLOTS_KEY) < 0:
            cache.set(SLOTS_KEY, 0, timeout=SLOTS_TTL)
    except ValueError:
        cache.set(SLOTS_KEY, 0, timeout=SLOTS_TTL)


def enqueue(file_ids):
    """Ask for the measure of each file, on the measure queue."""
    from students.tasks import measure_quote_file

    for file_id in file_ids:
        measure_quote_file.apply_async(args=(str(file_id),), queue=QUEUE)


def _give_up(row_id, state, **fields):
    UploadQuoteFile.objects.filter(pk=row_id).update(state=state, **fields)


def _not_kept(row):
    """The file cannot be used: delete its asset, then null the key, as the add
    does when the store fails. A delete that fails leaves the key, and the
    purge clears it when the quote ends."""
    deleted = True
    key = row.storage_key
    try:
        kept_files.delete(key)
    except kept_files.KeptFileError:
        deleted = False
    audit_metrics.count("upload_quote_not_kept")
    fields = {"storage_key": None} if deleted else {}
    _give_up(row.pk, State.NOT_KEPT, reason_code="QUOTE_FILE_NOT_KEPT", **fields)


def run(file_id):
    """The measure task's body. With a slot: the file itself if a dead run
    left it stale, then the waiting files oldest first. Without one: nothing
    (a run holding a slot takes the file). Raises KeptFileUnavailable when the
    storage did not answer, and WordConversionBusy when no Word converter came
    free; the task retries later and hands nothing on, so neither is met with
    a burst of tasks."""
    if not acquire():
        return
    started = time.monotonic()
    hand_over = True
    try:
        row = _claim(_stale(file_id)) or _claim(_waiting())
        while row is not None:
            do_measure(row.pk, row=row)
            if time.monotonic() - started >= RUN_SECONDS:
                break
            row = _claim(_waiting())
    except (kept_files.KeptFileUnavailable, WordConversionBusy):
        hand_over = False
        raise
    finally:
        release()
        if hand_over:
            _hand_over()


def _waiting():
    """STORED files of open quotes, oldest first."""
    return UploadQuoteFile.objects.filter(
        state=State.STORED, quote__state=UploadQuote.State.OPEN
    ).order_by("created_at", "position", "pk")


def _stale(file_id):
    """This file, when a run that died left it MEASURING (requeue_stuck)."""
    return UploadQuoteFile.objects.filter(
        pk=file_id,
        state=State.MEASURING,
        measured_at__lt=timezone.now() - STALE_AFTER,
        quote__state=UploadQuote.State.OPEN,
    )


def _claim(rows):
    """The first of `rows` no other run holds, moved to MEASURING; None when
    there is none. The row lock is skipped by other runs, so one row is
    claimed once."""
    with transaction.atomic():
        row = (
            rows.select_for_update(of=("self",), skip_locked=True)
            .select_related("quote")
            .first()
        )
        if row is None:
            return None
        row.state = State.MEASURING
        row.measure_attempts += 1
        row.measured_at = timezone.now()
        row.save(update_fields=["state", "measure_attempts", "measured_at"])
    return row


def _hand_over():
    """After a run lets its slot go: a task for the oldest file still waiting.
    Never raises (it runs in a `finally`); requeue_stuck is the net."""
    try:
        with transaction.atomic():
            first = (
                _waiting()
                .select_for_update(of=("self",), skip_locked=True)
                .values_list("pk", flat=True)
                .first()
            )
        if first is not None:
            enqueue([first])
    except Exception as exc:  # noqa: BLE001 - logged; the beat net remains
        logger.error("Upload quote measure hand-over failed (%s).", type(exc).__name__)


def do_measure(file_id, row=None):
    """Measure one file (`row`: already claimed by `run`), then restart the
    quote's clock if this call settled it and that was the last file the quote
    was waiting for. A late or duplicate call that settled nothing leaves the
    clock alone."""
    settled = _measure(file_id) if row is None else _work(row)
    if settled:
        quote_id = (
            UploadQuoteFile.objects.filter(pk=file_id)
            .values_list("quote_id", flat=True)
            .first()
        )
        if quote_id is not None:
            restart_clock(quote_id)


def _measure(file_id):
    """Measure one file; True when this call settled it. Raises KeptFileUnavailable (the file goes back to
    STORED for the next try) when the storage did not answer."""
    with transaction.atomic():
        row = (
            UploadQuoteFile.objects.select_for_update(of=("self",))
            .select_related("quote")
            .filter(pk=file_id)
            .first()
        )
        if (
            row is None
            or row.quote.state != UploadQuote.State.OPEN
            or row.state not in (State.STORED, State.MEASURING)
        ):
            return False
        row.state = State.MEASURING
        row.measure_attempts += 1
        row.measured_at = timezone.now()
        row.save(update_fields=["state", "measure_attempts", "measured_at"])
    return _work(row)


def _work(row):
    """Measure a claimed (MEASURING) row; True when settled. Raises
    KeptFileUnavailable (the row goes back to STORED)."""
    try:
        content = kept_files.load(row.storage_key)
    except kept_files.KeptFileMissing:
        _not_kept(row)
        return True
    except kept_files.KeptFileUnavailable:
        _give_up(row.pk, State.STORED)
        raise
    import hashlib

    if hashlib.sha256(content).hexdigest() != row.sha256:
        _not_kept(row)
        return True

    uploaded = SimpleUploadedFile(
        name=row.original_name, content=content, content_type=row.content_type
    )
    try:
        prepared = AssignmentProcessingService.prepare_ai_content(
            uploaded, BATCH_UPLOAD_PROMPT
        )
        tokens = page_tokens_of(prepared)
    except WordConversionBusy:
        # No Word conversion slot came free: not the file's fault. The row
        # goes back to STORED and the task tries again (students.tasks), up to
        # MAX_ATTEMPTS; then the file is left out of the figure, as
        # requeue_stuck does, so the teacher's quote never waits forever.
        if row.measure_attempts < MAX_ATTEMPTS:
            _give_up(row.pk, State.STORED)
            raise
        audit_metrics.count("upload_quote_measure_gave_up")
        _give_up(
            row.pk,
            State.MEASURED,
            readable=None,
            reason_code="",
            measured_at=timezone.now(),
        )
        return True
    except Exception as exc:  # noqa: BLE001 - any failure is "cannot say"
        reason = reason_of(exc)
        logger.info(
            "Upload quote file %s cannot be estimated (%s).",
            row.pk,
            type(exc).__name__,
        )
        _give_up(
            row.pk,
            State.MEASURED,
            readable=None,
            reason_code=reason[0].value if reason else "",
            measured_at=timezone.now(),
        )
        return True
    UploadQuoteFile.objects.filter(pk=row.pk).update(
        state=State.MEASURED,
        readable=True,
        pages=len(tokens),
        page_tokens=tokens,
        reason_code="",
        measured_at=timezone.now(),
    )
    return True


def requeue_stuck(now=None):
    """Beat, every 5 minutes. Returns {"requeued", "gave_up"}."""
    now = now or timezone.now()
    cut = now - STALE_AFTER
    # A file's clock runs from when its bytes were stored (stored_at), not
    # from its row, which the request writes before the store task runs.
    stuck = (
        UploadQuoteFile.objects.filter(quote__state=UploadQuote.State.OPEN)
        .annotate(since=Coalesce("stored_at", "created_at"))
        .filter(
            Q(state=State.STORED, since__lt=cut)
            | Q(state=State.MEASURING, measured_at__lt=cut)
        )
    )
    requeued = gave_up = 0
    ids = []
    for row_id, attempts, quote_id in stuck.values_list(
        "pk", "measure_attempts", "quote_id"
    ):
        if attempts >= MAX_ATTEMPTS:
            _give_up(
                row_id, State.MEASURED, readable=None, measured_at=now, reason_code=""
            )
            audit_metrics.count("upload_quote_measure_gave_up")
            restart_clock(quote_id)
            gave_up += 1
        else:
            ids.append(row_id)
            requeued += 1
    if ids:
        enqueue(ids)
    alarm_cut = now - ALARM_AFTER
    late = (
        UploadQuoteFile.objects.filter(
            quote__state=UploadQuote.State.OPEN,
            state__in=[State.STORED, State.MEASURING],
        )
        .annotate(since=Coalesce("stored_at", "created_at"))
        .filter(since__lt=alarm_cut)
        .values("quote_id")
        .distinct()
        .count()
    )
    if late:
        audit_metrics.count("upload_quote_measure_overdue", late)
        logger.error("Upload quotes: %s still measuring after 30 minutes.", late)
    return {"requeued": requeued, "gave_up": gave_up}
