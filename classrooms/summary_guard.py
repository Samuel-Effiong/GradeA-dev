"""One AI student summary at a time (owner, 2026-12-29).

A teacher's summary task (BackgroundTaskType.STUDENT_SUMMARY, meta
student_id + course_id) that is still waiting or running, and younger than
run_limit(), is "running". While it runs:

* GET courses/{id}/student-summary starts no second task for the same
  student and course and charges nothing: it answers with the running task's
  id (classrooms.views.CourseViewSet.student_summary, under a row lock on the
  enrollment);
* the API's out-of-date flags read false and the in-progress fields true
  (the dashboard's student rows and the stored-summary reply);
* the daily refresh leaves the enrollment alone (summary_refresh.refresh_one).

Only the caller's own task counts: the task poller serves a task to the
teacher who asked for it (users.views.TaskViewSet), so another teacher's
task id would be no use to the caller. The real out-of-date flag
(classrooms/summary_freshness) is not touched: the daily job reads it, and
when no task runs the API shows it as before, so a failed refresh shows the
button again by itself. Nothing is stored.
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import CharField, Exists, OuterRef
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone

from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
)

#: The summary task has no Celery time limit of its own. Its one slow step is
#: the AI call, which the SDK tries three times (max_retries=2), each with
#: AI_PROVIDER_TIMEOUT_SECONDS to read and 10 s to connect
#: (ai_processor/services.py). This margin covers the database work around
#: it and a short wait in the queue.
SDK_TRIES = 3
CONNECT_SECONDS = 10
RUN_LIMIT_MARGIN = timedelta(minutes=5)

RUNNING_STATES = (BackgroundTaskStatus.PENDING, BackgroundTaskStatus.STARTED)


def run_limit():
    """How long a waiting or running summary task counts as running (20.5
    minutes with the default 300 s timeout). Older, it is taken as stuck: it
    blocks nothing and hides nothing."""
    one_call = settings.AI_PROVIDER_TIMEOUT_SECONDS + CONNECT_SECONDS
    return timedelta(seconds=SDK_TRIES * one_call) + RUN_LIMIT_MARGIN


def running_summary_tasks(teacher, course_id, now=None):
    """The teacher's running summary tasks for one course: one query."""
    now = now or timezone.now()
    return BackgroundProcessingTask.objects.filter(
        requested_by=teacher,
        task_type=BackgroundTaskType.STUDENT_SUMMARY,
        status__in=RUNNING_STATES,
        created_at__gt=now - run_limit(),
        meta__course_id=str(course_id),
    )


def running_summary_task(teacher, course_id, student_id, now=None):
    """The teacher's running summary task for one student, or None."""
    return (
        running_summary_tasks(teacher, course_id, now)
        .filter(meta__student_id=str(student_id))
        .order_by("-created_at")
        .first()
    )


def refreshing_student_ids(teacher, course_id, now=None):
    """The ids (as strings) of the students whose summary is being written
    for this teacher in this course: one query."""
    return {
        str(student_id)
        for student_id in running_summary_tasks(teacher, course_id, now).values_list(
            "meta__student_id", flat=True
        )
        if student_id
    }


def refreshing_exists(teacher, course_id, student_ref="student_id", now=None):
    """The same test as running_summary_task, as a subquery on a queryset of
    enrollments: no query of its own."""
    return Exists(
        running_summary_tasks(teacher, course_id, now)
        .annotate(summary_student=KT("meta__student_id"))
        .filter(summary_student=Cast(OuterRef(student_ref), output_field=CharField()))
    )


def shown_flags(real_out_of_date, refreshing):
    """(out_of_date, refresh_in_progress) as the API shows them."""
    return (bool(real_out_of_date) and not refreshing, bool(refreshing))
