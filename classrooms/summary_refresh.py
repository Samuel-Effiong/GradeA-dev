"""The daily refresh of out-of-date AI student summaries (owner, 2026-12-15).

Once a day the schedule queues one task per summary that:

* exists, and is out of date (classrooms/summary_freshness: one of the
  student's grades in the course changed after it was written). A first
  summary is never written here, and an up-to-date one is left alone;
* was written at least 24 hours ago, by hand or by this refresh;
* belongs to an active course with an active teacher who can use AI, and an
  enrollment that isn't withdrawn.

The course's teacher pays, as for a refresh by hand: the same task
(classrooms.tasks.student_summary_async), the same metering, holds and usage
row. It runs with no tracking row, as the refresh after a grade does: nobody
polls it, so there is nothing to cancel. A teacher who can't use AI is
skipped, quietly; the summary stays as it was and stays out of date. A
failure is free and changes nothing.

Logs carry counts and error types only: no names, ids or summary text.
"""

import logging
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.db.models.lookups import GreaterThan
from django.utils import timezone

from billing.access_control import can_user_access_ai
from billing.holds import spendable_credits
from billing.models import CreditWallet
from billing.refusals import PERMANENT_AI_REFUSALS
from classrooms import summary_guard, summary_writer
from classrooms.models import StudentCourse
from classrooms.summary_freshness import summary_out_of_date
from students.held_hand_edits import released_regraded_at_sql
from students.models import StudentSubmission
from users.models import CustomUser, UserTypes

logger = logging.getLogger(__name__)

#: A summary written (by hand or here) less than this long ago waits.
REFRESH_GAP = timedelta(hours=24)
#: The most summaries one run queues; the rest wait for the next day,
#: oldest first.
MAX_PER_RUN = 500
#: Seconds between two queued refreshes, so a run's AI calls are spread
#: out (500 over 25 minutes) rather than all sent at once.
SPACING_SECONDS = 3
FEATURE = "Student Summary"
PAYING_TYPES = (UserTypes.TEACHER, UserTypes.SCHOOL_ADMIN)


def due_enrollments(now):
    """Enrollments whose summary may be refreshed now, oldest first, in one
    query. The grade check is summary_freshness.grades_changed_since in SQL
    (a test keeps the two in step)."""
    written = OuterRef("ai_summary_generated_at")
    newer_grade = StudentSubmission.objects.filter(
        student_id=OuterRef("student_id"),
        assignment__course_id=OuterRef("course_id"),
    ).filter(
        Q(graded_at__gt=written) | GreaterThan(released_regraded_at_sql(), written)
    )
    return (
        StudentCourse.objects.active()
        .filter(
            ai_summary_generated_at__lte=now - REFRESH_GAP,
            course__is_active=True,
            course__teacher__isnull=False,
        )
        .exclude(ai_summary__isnull=True)
        .exclude(ai_summary="")
        .filter(Exists(newer_grade))
        .order_by("ai_summary_generated_at", "pk")
    )


def _may_pay(teacher, wallet):
    """Whether this teacher's AI could run now: the plan check the call
    itself makes, and something left to spend."""
    if (
        teacher is None
        or not teacher.is_active
        or teacher.user_type not in PAYING_TYPES
    ):
        return False
    if wallet is None or spendable_credits(wallet) <= 0:
        return False
    allowed, _reason = can_user_access_ai(teacher, feature=FEATURE)
    return allowed


def refresh_out_of_date_summary_task():
    """The queued task (imported late: classrooms.tasks imports this)."""
    from classrooms.tasks import refresh_out_of_date_summary

    return refresh_out_of_date_summary


def run(now=None):
    """The daily run: queue a refresh for each summary that is due. Returns
    the counts."""
    now = now or timezone.now()
    due = list(due_enrollments(now).values_list("pk", "course__teacher_id"))
    teacher_ids = {teacher_id for _, teacher_id in due}
    teachers = CustomUser.objects.in_bulk(teacher_ids)
    wallets = {
        wallet.user_id: wallet
        for wallet in CreditWallet.objects.filter(user_id__in=teacher_ids)
    }
    may_pay = {
        teacher_id: _may_pay(teachers.get(teacher_id), wallets.get(teacher_id))
        for teacher_id in teacher_ids
    }

    task = refresh_out_of_date_summary_task()
    queued = skipped = 0
    for enrollment_id, teacher_id in due:
        if not may_pay[teacher_id]:
            skipped += 1
            continue
        if queued == MAX_PER_RUN:
            break
        task.apply_async(args=(str(enrollment_id),), countdown=queued * SPACING_SECONDS)
        queued += 1
    counts = {
        "due": len(due),
        "queued": queued,
        "teacher_cannot_use_ai": skipped,
        "left_for_tomorrow": len(due) - queued - skipped,
    }
    logger.info(
        "Daily summary refresh: due %(due)s, queued %(queued)s, skipped "
        "(teacher can't use AI) %(teacher_cannot_use_ai)s, left for tomorrow "
        "%(left_for_tomorrow)s",
        counts,
    )
    return counts


def _still_due(enrollment, now):
    """Asked again when the queued task runs: a refresh by hand, a new
    summary or a change of course since the run is not paid twice."""
    written = enrollment.ai_summary_generated_at
    return bool(
        enrollment.ai_summary
        and written is not None
        and written <= now - REFRESH_GAP
        and enrollment.course.is_active
        and summary_out_of_date(enrollment)
    )


def _teacher_refresh_running(enrollment, now):
    """The course's teacher already has a refresh of this summary running
    (classrooms/summary_guard, owner 2026-12-29): it is not paid twice."""
    return (
        summary_guard.running_summary_task(
            enrollment.course.teacher,
            enrollment.course_id,
            enrollment.student_id,
            now,
        )
        is not None
    )


def refresh_one(enrollment_id, now=None):
    """One queued refresh. Returns what became of it: "refreshed",
    "skipped", "refused" (the teacher can't use AI) or "failed"."""
    from classrooms.tasks import student_summary_async

    now = now or timezone.now()
    enrollment = (
        StudentCourse.objects.active()
        .select_related("course__teacher")
        .filter(pk=enrollment_id)
        .first()
    )
    if (
        enrollment is None
        or not _still_due(enrollment, now)
        or _teacher_refresh_running(enrollment, now)
    ):
        outcome = "skipped"
    else:
        teacher = enrollment.course.teacher
        wallet = CreditWallet.objects.filter(
            user_id=getattr(teacher, "pk", None)
        ).first()
        if not _may_pay(teacher, wallet):
            outcome = "refused"
        else:
            outcome = _summarise(student_summary_async, enrollment, teacher)
    logger.info("Daily summary refresh of one summary: %s", outcome)
    return outcome


def _summarise(student_summary_async, enrollment, teacher):
    try:
        # Run here, in this task: the same work, metering and failure rules
        # as the refresh after a grade (no tracking row).
        student_summary_async(
            str(enrollment.student_id),
            str(teacher.pk),
            str(enrollment.course_id),
            if_busy="skip",
        )
    except summary_writer.SummaryBeingWritten:
        # Another run is writing it now (owner, 2026-12-29): not paid twice.
        return "skipped"
    except PERMANENT_AI_REFUSALS:
        # The wallet or plan said no between the run and now: quiet, free.
        return "refused"
    except Exception as exc:
        # Free (metered_unit) and nothing saved; tomorrow's run tries again.
        logger.warning(
            "Daily summary refresh of one summary failed: %s", type(exc).__name__
        )
        return "failed"
    return "refreshed"
