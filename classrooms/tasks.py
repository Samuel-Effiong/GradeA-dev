from celery import shared_task
from celery.exceptions import Retry
from django.utils import timezone

from ai_processor.services import ai_processor
from AutoGrader import beat_locks
from AutoGrader.beat_locks import single_instance
from billing.holds import metered_unit
from classrooms import summary_writer
from classrooms.models import Course, StudentCourse
from classrooms.summary_freshness import summary_out_of_date
from students.exceptions import TaskCancelledError
from students.task_tracking import (
    TaskAlreadyFinishedError,
    already_succeeded,
    cancellable_final_save,
    ensure_task_not_cancelled,
    finish_saved_task,
    get_processing_task_by_id,
    log_error_after_save,
    mark_processing_task_cancelled,
    mark_processing_task_failure,
    mark_processing_task_started,
    mark_processing_task_success,
    metered_task_id,
)
from users.models import CustomUser


def _summary_result(enrollment):
    """A finished summary task's result: the same keys whether this run wrote
    the summary or another run's summary covered it."""
    return {
        "student_id": str(enrollment.student_id),
        "student_name": enrollment.student.get_full_name(),
        "course": enrollment.course.name,
        "ai_summary": enrollment.ai_summary,
        "generated_at": enrollment.ai_summary_generated_at,
        "summary_out_of_date": summary_out_of_date(enrollment),
        # Finished: nothing of this caller's is running any more.
        "summary_refresh_in_progress": False,
    }


def _finish_meta(result):
    return {
        "step": "Student summary generated",
        **{
            key: (value.isoformat() if key == "generated_at" else value)
            for key, value in result.items()
        },
    }


def _seen_at(enrollment):
    written = enrollment.ai_summary_generated_at
    return written.isoformat() if written else None


def _covered_while_waiting(processing_task_id, enrollment):
    """After a wait, whether the run it waited for has done this run's work.
    A click: a summary was saved since the click (its row's summary_seen_at).
    The refresh after a grade: the summary is no longer out of date."""
    if processing_task_id is None:
        return not summary_out_of_date(enrollment)
    row = get_processing_task_by_id(processing_task_id)
    meta = (row.meta or {}) if row else {}
    if "summary_seen_at" not in meta:
        return False
    return meta["summary_seen_at"] != _seen_at(enrollment)


@shared_task(bind=True)
def student_summary_async(
    self,
    student_id,
    teacher_id,
    course_id,
    processing_task_id=None,
    if_busy="wait",
):
    """Generate and store a student's AI course summary.

    `processing_task_id` is optional because this task has two callers with
    genuinely different needs:

      * classrooms.views.CourseViewSet.student_summary dispatches it through
        launch_processing_task, so the teacher who asked for the summary can
        poll and cancel it. That caller passes an id.
      * students.services dispatches it fire-and-forget after a grade lands,
        purely to refresh a now-stale cached summary. Nobody polls that one,
        so it creates no tracking row and passes nothing.

    Every tracking helper below no-ops on a None id, so the second caller
    runs exactly as it did before this was tracked at all.

    One writer at a time (owner, 2026-12-29; classrooms/summary_writer): a run
    takes the summary's lease before the AI call and lets it go in `finally`.
    Finding it held, the daily refresh (`if_busy="skip"`) skips; any other run
    waits (a Celery retry, no worker slot, no hold, no charge; its row stays
    queued) for at most the run limit, then writes the summary itself unless
    the run it waited for covered it: a click finishes with that summary, a
    refresh after a grade stops if the summary is no longer out of date.
    """
    if already_succeeded(processing_task_id):
        return {"status": "SUCCESS", "student_id": str(student_id)}
    saved = False
    lease = None
    try:
        ensure_task_not_cancelled(processing_task_id)
        lease = summary_writer.take(student_id, course_id)
        if lease is None:
            if if_busy == "skip":
                raise summary_writer.SummaryBeingWritten()
            if self.request.retries < summary_writer.max_waits():
                summary_writer.wait_again(self)
            # Waited the run limit: the lease is past its time, write anyway.
        elif self.request.retries:
            waited_for = (
                StudentCourse.objects.filter(course_id=course_id, student_id=student_id)
                .select_related("student", "course")
                .first()
            )
            if waited_for is not None and _covered_while_waiting(
                processing_task_id, waited_for
            ):
                if processing_task_id is None:
                    return {"status": "SKIPPED", "student_id": str(student_id)}
                result = _summary_result(waited_for)
                with cancellable_final_save(processing_task_id):
                    finish_saved_task(processing_task_id, _finish_meta(result))
                mark_processing_task_success(processing_task_id)
                return result
        mark_processing_task_started(
            processing_task_id, meta={"step": "Generating student summary"}
        )

        course = Course.objects.get(id=course_id)
        teacher = CustomUser.objects.get(id=teacher_id)
        student = CustomUser.objects.get(id=student_id)

        enrollment = (
            StudentCourse.objects.filter(course=course, student=student)
            .select_related("student", "course")
            .first()
        )

        # Checked BEFORE the model call, not after. generate_student_summary
        # charges the teacher's wallet, so reaching it with nowhere to store
        # the result meant paying for a summary and then dying on
        # `None.ai_summary` - billed, discarded, and reported as a generic
        # failure.
        if enrollment is None:
            raise ValueError(
                "This student is no longer enrolled in this course, so there "
                "is nothing to summarise."
            )

        # A summary that fails, or that we cannot save, is not charged
        # (owner, 2026-12-13; NFR-CRD-04).
        with metered_unit(
            processing_task_id=metered_task_id(processing_task_id),
            reason="student summary failed",
        ):
            # Taken before the AI reads the grades: a grade changed while it
            # writes is not in the summary, so it must count as newer.
            generated_at = timezone.now()
            summary = ai_processor.generate_student_summary(
                teacher=teacher,
                student=student,
                course=course,
                processing_task_id=processing_task_id,
            )

            enrollment.ai_summary = summary
            enrollment.ai_summary_generated_at = generated_at

            # Same lock-and-check the other cancellable tasks use: without it a
            # cancellation observed after the last check could still be raced by
            # this write.
            with cancellable_final_save(processing_task_id):
                enrollment.save(update_fields=["ai_summary", "ai_summary_generated_at"])
                result = _summary_result(enrollment)
                # The success meta deliberately mirrors the returned dict.
                # Before this task was tracked, the frontend polled it through
                # TaskViewSet.task_status's AsyncResult fallback and read the
                # summary out of `meta` (which was str(task.info), i.e. this
                # dict). Tracked tasks report `meta` from the tracking row
                # instead, so carrying the same keys here keeps that polled
                # response equivalent. Saved with the summary, or not at all
                # (owner, 2026-12-13).
                finish_saved_task(processing_task_id, _finish_meta(result))
            saved = True

        # It already says SUCCESS: this returns a hold no AI call used.
        mark_processing_task_success(processing_task_id)

        return result

    except (Retry, summary_writer.SummaryBeingWritten):
        raise
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id, meta={"step": "Student summary cancelled"}
        )
        raise
    except TaskAlreadyFinishedError:
        return {"status": "SUCCESS", "student_id": str(student_id)}
    except Exception as exc:
        if log_error_after_save(processing_task_id, saved, exc):
            raise
        mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Student summary generation failed"},
            fallback_message=(
                "We couldn't generate this student's summary. Please try "
                "again, or contact support if this continues."
            ),
        )
        raise
    finally:
        summary_writer.release(lease)


@shared_task(bind=True, max_retries=0)
@single_instance(max_hold=beat_locks.DAILY)
def refresh_out_of_date_summaries(self):
    """Daily (owner, 2026-12-15): queue a refresh of each AI student summary
    that is out of date and was written 24 hours ago or more, paid by the
    course's teacher (classrooms/summary_refresh.py). Counts only."""
    from classrooms import summary_refresh

    counts = summary_refresh.run()
    return (
        f"summary refresh: due {counts['due']}, queued {counts['queued']}, "
        f"teacher can't use AI {counts['teacher_cannot_use_ai']}, "
        f"left for tomorrow {counts['left_for_tomorrow']}"
    )


@shared_task(max_retries=0)
def refresh_out_of_date_summary(enrollment_id):
    """One summary of the daily refresh. Not retried: tomorrow's run asks
    again."""
    from classrooms import summary_refresh

    return summary_refresh.refresh_one(enrollment_id)


@shared_task
def recalculate_missing_work(assignment_id):
    """Epic E2 (SM ruling 2026-11-18): the assignment's due date has passed,
    so its missing work now counts as 0 in a course that says so. Recomputes
    the course's stored grades if it still qualifies; otherwise nothing.
    Idempotent, no credits."""
    from classrooms import grade_categories

    return len(grade_categories.run_missing_work_task(assignment_id))


@shared_task(bind=True, max_retries=0)
@single_instance(max_hold=beat_locks.HOURLY)
def run_missing_work_go_live(self):
    """Hourly (Epic E2 automatic go-live, owner 2026-11-19): the first time
    GRADE_CATEGORIES_ENABLED is on, recompute the stored course grades so
    missing work counts, once (classrooms/missing_work_go_live.py). Flag off
    or already done: one cheap read at most, nothing written."""
    from classrooms import missing_work_go_live

    result = missing_work_go_live.run()
    return (
        f"missing work go-live: {result['status']}, courses checked "
        f"{result['courses_checked']}, grades changed {result['grades_changed']}"
    )
