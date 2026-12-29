"""One writer per AI student summary (owner, 2026-12-29).

For one student in one course at most one summary is written at a time,
whoever started it: a teacher's click (classrooms.views student_summary, a
tracking row), the daily refresh (classrooms/summary_refresh.py, run in its
own task with no row) or the refresh after a grade (students/services.py,
.delay with no row). Each run of classrooms.tasks.student_summary_async takes
this lease before its AI call and lets it go in `finally`.

The lease is a Redis key holding the run's random token, set only if absent
and expiring after summary_guard.run_limit(), so a worker that dies mid-run
blocks for that long at most. It is let go with compare-and-delete in Lua
(the AutoGrader.beat_locks pattern): a run that outlives its key never
deletes the key of the run after it.

The automatic runs get no tracking row on purpose: rows feed the task list,
notifications, cancel and the task timing and adoption figures
(billing/task_timing.py), and none of that is to change.

A cache fault fails open: the run goes ahead as before the lease, and the
flags are worked out without it. It is logged once per process.
"""

import logging
import math
import uuid
from dataclasses import dataclass

from classrooms import summary_guard

logger = logging.getLogger(__name__)

#: Seconds between two tries of a run that waits for the writer. A wait is a
#: Celery retry: the message waits in the broker, not in a worker slot.
WAIT_SECONDS = 15

KEY_ROOT = "summary-writing"

_RELEASE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) end return 0"
)

_fault_logged = False


class SummaryBeingWritten(Exception):
    """Another run is writing this summary (raised for a run that skips)."""


@dataclass(frozen=True)
class Lease:
    key: str | None
    token: str | None

    @property
    def held(self):
        """False for the lease of a run that went ahead on a cache fault."""
        return self.key is not None


FAIL_OPEN = Lease(key=None, token=None)


def _redis():
    from django_redis import get_redis_connection

    return get_redis_connection("default")


def _note_fault(exc):
    global _fault_logged
    if not _fault_logged:
        _fault_logged = True
        logger.warning(
            "Summary writer lease unavailable (cache error %s); summaries run "
            "without it",
            type(exc).__name__,
        )


def _reset_fault_log():
    """For tests."""
    global _fault_logged
    _fault_logged = False


def lease_key(student_id, course_id):
    from django.core.cache import cache

    return cache.make_key(f"{KEY_ROOT}:{student_id}:{course_id}")


def max_waits():
    """How many waits add up to the run limit: after that, a run that waited
    writes the summary itself."""
    return math.ceil(summary_guard.run_limit().total_seconds() / WAIT_SECONDS)


def take(student_id, course_id):
    """The lease for this summary, or None while another run holds it. On a
    cache fault, FAIL_OPEN: the run goes ahead."""
    key = lease_key(student_id, course_id)
    token = uuid.uuid4().hex
    ttl_ms = int(summary_guard.run_limit().total_seconds() * 1000)
    try:
        taken = _redis().set(key, token, nx=True, px=ttl_ms)
    except Exception as exc:
        _note_fault(exc)
        return FAIL_OPEN
    return Lease(key=key, token=token) if taken else None


def release(lease):
    """Let the lease go, only while it still holds this run's token."""
    if lease is None or not lease.held:
        return
    try:
        _redis().eval(_RELEASE, 1, lease.key, lease.token)
    except Exception as exc:
        # It expires by itself after the run limit.
        _note_fault(exc)


def is_writing(student_id, course_id):
    """Whether some run holds this summary's lease. False on a cache fault."""
    try:
        return bool(_redis().exists(lease_key(student_id, course_id)))
    except Exception as exc:
        _note_fault(exc)
        return False


def writing_student_ids(course_id, student_ids):
    """The ids (as strings) of the students among `student_ids` whose summary
    in this course some run is writing: one round trip, no database query.
    Empty on a cache fault."""
    ids = [str(student_id) for student_id in student_ids]
    if not ids:
        return set()
    try:
        values = _redis().mget([lease_key(student_id, course_id) for student_id in ids])
    except Exception as exc:
        _note_fault(exc)
        return set()
    return {
        student_id
        for student_id, value in zip(ids, values, strict=True)
        if value is not None
    }


def wait_again(task):
    """Try this run again in WAIT_SECONDS (raises celery's Retry)."""
    raise task.retry(countdown=WAIT_SECONDS, max_retries=max_waits() + 1)
