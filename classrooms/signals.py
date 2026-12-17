import logging

from django.db import connection, transaction
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from assignments.models import Assignment
from AutoGrader.cache_generation import (
    SCOPE_ANY_SCHOOL,
    SCOPE_COURSE,
    SCOPE_GLOBAL,
    SCOPE_SCHOOL,
    SCOPE_USER,
    bump_many,
    related_or_none,
)
from classrooms import grade_service
from classrooms.models import Course, School, Session, StudentCourse, Topic
from students.models import StudentSubmission

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cache invalidation: generation bumps (H-1).
#
# These bumps are the ONLY cache invalidation. The legacy wildcard sweeps
# that ran alongside them were removed in H-1 step 4
# (docs/evidence/H1_STEP4_WILDCARD_REMOVAL_EVIDENCE.md), after every cache
# family was proven fresh on generations alone. A missing bump here is
# therefore stale data for the entry's whole TTL, with nothing to mask it,
# and AutoGrader/tests_no_wildcard_invalidation.py keeps a wildcard from
# coming back as a shortcut.
#
# Bumping is deliberately cheap and total: a bump nothing reads costs one
# INCR and invalidates nothing, whereas a MISSING bump serves stale data.
# When in doubt these bump more, not less.
# ---------------------------------------------------------------------------


def _course_owner_scopes(course):
    """The course itself, its teacher and the teacher's school: a fixed
    three scopes, whatever the size of the class."""
    if course is None:
        return []
    teacher = related_or_none(course, "teacher")
    return [
        (SCOPE_COURSE, course.pk),
        (SCOPE_USER, getattr(course, "teacher_id", None)),
        (SCOPE_SCHOOL, getattr(teacher, "school_id", None) if teacher else None),
    ]


def _course_scopes(course):
    """Entities whose cached responses a course-shaped change can affect.

    H-1 Stage 3 (gap G5): a course change is also visible to every
    enrolled student - the course name appears in their own
    user-keyed caches (course list, dashboards, submissions) - not only to
    the teacher who owns it. One query for the enrolled student ids, folded
    into the caller's own pipelined `bump_many`. That is O(class size) per
    call, which is fine for a rename, a single write.

    An ENROLMENT does not use this: see `clear_student_course_cache`.
    """
    if course is None:
        return []
    scopes = _course_owner_scopes(course)
    scopes.extend(
        (SCOPE_USER, student_id)
        for student_id in StudentCourse.objects.filter(course=course).values_list(
            "student_id", flat=True
        )
    )
    return scopes


@receiver([post_save, post_delete], sender=School)
def clear_school_cache(sender, instance, **kwargs):
    # `anysch` backs super-admin/dashboard/schools, whose only dependency
    # is the School table.
    bump_many(
        [
            (SCOPE_SCHOOL, instance.pk),
            (SCOPE_ANY_SCHOOL, None),
            (SCOPE_GLOBAL, None),
        ]
    )


@receiver([post_save, post_delete], sender=Session)
def clear_session_cache(sender, instance, **kwargs):
    # H-1 Stage 3 (gap G6): a SCHOOL-owned session has `teacher=None` (only
    # an INDIVIDUAL session sets it), so the `SCOPE_USER` bump above was a
    # no-op for exactly the sessions this branch exists to cover - and
    # `SessionViewSet` is a `UserCacheMixin` read keyed on the REQUESTING
    # user's own generation, so the `SCOPE_SCHOOL` bump never reached
    # anyone's cached list either, not even the acting school admin's own.
    # Reach everyone who can see a school session: its school's admins and
    # teachers, whoever created it, and every superadmin.
    from users.signals import school_admin_user_ids, superadmin_user_ids

    scopes = [
        (SCOPE_USER, instance.teacher_id),
        (SCOPE_USER, instance.created_by_id),
        (SCOPE_SCHOOL, instance.school_id),
        (SCOPE_GLOBAL, None),
    ]
    scopes.extend(
        (SCOPE_USER, admin_id)
        for admin_id in school_admin_user_ids([instance.school_id])
    )
    if instance.school_id:
        from users.models import CustomUser, UserTypes

        scopes.extend(
            (SCOPE_USER, teacher_id)
            for teacher_id in CustomUser.objects.filter(
                user_type=UserTypes.TEACHER, school_id=instance.school_id
            ).values_list("id", flat=True)
        )
    scopes.extend((SCOPE_USER, admin_id) for admin_id in superadmin_user_ids())
    bump_many(list(dict.fromkeys(scopes)))


@receiver([post_save, post_delete], sender=Course)
def clear_course_cache(sender, instance, **kwargs):
    bump_many(_course_scopes(instance) + [(SCOPE_GLOBAL, None)])


@receiver(post_save, sender=Course)
def notify_admins_of_teacher_first_course(sender, instance, created, **kwargs):
    """When a teacher creates their first-ever course, queue a best-effort
    milestone notification to their school's opted-in admins."""
    if not created:
        return

    teacher = instance.teacher
    if not teacher or not teacher.school_id:
        return

    if Course.objects.filter(teacher=teacher).count() != 1:
        return

    course_id = str(instance.id)

    def enqueue():
        from AutoGrader.dispatch import safe_delay
        from dashboard.tasks import send_teacher_first_course_milestone_alert

        safe_delay(send_teacher_first_course_milestone_alert, course_id)

    transaction.on_commit(enqueue)


@receiver([post_save, post_delete], sender=StudentCourse)
def clear_student_course_cache(sender, instance, **kwargs):
    # A fixed five scopes per enrolment write, NOT one per classmate. The
    # only thing a classmate sees change is the roster (CourseSerializer's
    # `students` and `student_count`), and every cached student payload
    # carrying it is keyed on this course's `crs` generation or on `global`
    # (CourseViewSet.extra_cache_scopes, my_courses), both bumped here. The
    # old per-classmate fan-out made a roster import of n rows cost O(n^2)
    # bumps. The sweep in classrooms/tests_course_roster_scope_sweep.py
    # keeps every roster-bearing student payload on one of those scopes.
    bump_many(
        [(SCOPE_USER, instance.student_id), (SCOPE_GLOBAL, None)]
        + _course_owner_scopes(getattr(instance, "course", None))
    )


#: The columns that still point at a topic (remove course Topics, push 1).
TOPIC_POINTERS = ("assignments_assignment", "assignments_pendingassignment")


@receiver(pre_delete, sender=Topic)
def clear_topic_pointers(sender, instance, **kwargs):
    """Remove course Topics, push 1 (SM review 2026-12-16): with `topic`
    out of the model state Django no longer nulls these columns when a topic
    goes (a course delete takes its topics), and work moved to another
    course could still point at one, so the delete broke the foreign key at
    commit. Clear them first. Push 2 drops the columns and this with them.
    """
    with connection.cursor() as cursor:
        for table in TOPIC_POINTERS:
            cursor.execute(
                f"UPDATE {table} SET topic_id = NULL WHERE topic_id = %s",  # nosec B608
                [instance.pk],
            )


def _course_id_for_assignment(assignment_id):
    return (
        Assignment.objects.filter(id=assignment_id)
        .values_list("course_id", flat=True)
        .first()
    )


def compute_final_grade(student_id, course_id):
    """The final grade the student's graded work implies, or None.

    The stored (staff) figure: `classrooms.grade_service.course_grade`,
    which owns the row rule (graded and scored), the weight rule (stored
    `max_points`, else the assignment's `total_points`, H-33) and the
    points-weighted formula. Kept here as the name the receivers, the
    `recalculate_final_grades` command and `scale_my_students.py` call.

    Pure read: `_recalculate_final_grade` writes the result, and the
    `recalculate_final_grades` command previews it for existing rows. Both
    must agree, so both come through here.
    """
    return grade_service.course_grade(student_id, course_id)


def _recalculate_final_grade(student_id, course_id, *, allow_clear=True):
    """
    Recomputes a student's final grade for a course (see
    `compute_final_grade`) and stores it if it changed. Returns
    (old, new, written) when the value differs, None when it doesn't.

    `allow_clear=False` refuses to turn an existing grade into no grade:
    the row is left as it is and reported with written=False. The
    receivers keep the default (a deleted or un-graded submission really
    does remove the grade); the repair command passes False so a grade a
    student and teacher have already seen never silently disappears.

    Runs after every submission save *and* delete so `final_grade` can't
    drift from submissions that were resubmitted, ungraded, or removed
    after an earlier grade was recorded. Rows last written before the
    current formula existed are NOT revisited by these receivers; the
    `recalculate_final_grades` management command exists for them.

    Locks the enrollment row for the duration of the aggregate + write.
    One Grade all run grades one assignment, one submission per student,
    so a single run recalculates each student once. The lock matters when
    runs on different assignments of the same course overlap (or a teacher
    edits a score while one runs): two workers then finish the same
    (student, course) at nearly the same moment, and an unlocked
    read-aggregate-write let the worker holding a stale aggregate win the
    last write, permanently understating final_grade (nothing re-triggers
    the recalc afterwards). Under the lock, the second worker blocks until
    the first commits and then aggregates fresh data, so the last write
    always reflects every graded submission.
    """
    with transaction.atomic():
        enrollment = (
            StudentCourse.objects.select_for_update()
            .filter(student_id=student_id, course_id=course_id)
            .first()
        )
        if enrollment is None:
            return None

        new_final_grade = compute_final_grade(student_id, course_id)
        old = enrollment.final_grade

        if old == new_final_grade:
            return None
        if new_final_grade is None and old is not None and not allow_clear:
            return old, new_final_grade, False
        enrollment.final_grade = new_final_grade
        enrollment.save(update_fields=["final_grade"])
        return old, new_final_grade, True


# The submission fields `grade_service.course_grade` reads: which rows count
# (student, assignment, graded_at, score) and their weight (max_points, else
# the assignment's total_points). Column names are listed too, because Django
# passes `update_fields=["assignment_id"]` to the receiver as written.
GRADE_INPUT_FIELDS = frozenset(
    {
        "score",
        "max_points",
        "graded_at",
        "assignment",
        "student",
        "assignment_id",
        "student_id",
    }
)


@receiver(post_save, sender=StudentSubmission)
def update_student_course_final_grade(sender, instance, update_fields=None, **kwargs):
    """When a submission is saved, recalculate the student's final grade.

    A save that names its fields and names none the grade reads (scheduling,
    the formatted label, publishing, a regrade held behind a released grade)
    cannot change the result, so it is skipped. A save without
    `update_fields` always recalculates, and so does every delete (below).
    """
    if update_fields is not None and not GRADE_INPUT_FIELDS.intersection(update_fields):
        return
    course_id = _course_id_for_assignment(instance.assignment_id)
    if course_id is None:
        return
    _recalculate_final_grade(instance.student_id, course_id)


@receiver(post_delete, sender=StudentSubmission)
def recalculate_final_grade_on_submission_delete(sender, instance, **kwargs):
    """
    A deleted submission's contribution to the final grade must be removed
    too, otherwise final_grade keeps counting work that no longer exists.
    """
    course_id = _course_id_for_assignment(instance.assignment_id)
    if course_id is None:
        return
    _recalculate_final_grade(instance.student_id, course_id)


# --- Epic E2: recalculation triggers and the missing-work task ---------------
#
# Only while GRADE_CATEGORIES_ENABLED is on (dark: no query, no task, today's
# behaviour). A change to what a course's grades read recomputes them in the
# same transaction (FR-E-07): an assignment's category, relative weight or
# points (plan 09 §3.4), its status or due date in a course that counts
# missing work, and the course's own missing-work setting. The missing-work
# task is kept in step with the same changes (SM ruling 2026-11-18).
#
# The one exception: an assignment's move to another course recomputes both
# courses with the flag on or off, right after it commits (owner 2026-12-13).

_E2_ASSIGNMENT_FIELDS = (
    "category_id",
    "relative_weight",
    "total_points",
    "status",
    "due_date",
)


@receiver(pre_save, sender=Assignment)
def remember_grade_inputs(sender, instance, **kwargs):
    instance._e2_before = None
    if not grade_service.categories_enabled() or instance._state.adding:
        return
    instance._e2_before = (
        Assignment.objects.filter(pk=instance.pk)
        .values(*_E2_ASSIGNMENT_FIELDS, "course__missing_counts_as_zero")
        .first()
    )


@receiver(post_save, sender=Assignment)
def recalculate_on_grade_input_change(sender, instance, created, **kwargs):
    from classrooms import grade_categories

    # Set by assignments.signals.handle_due_date_removal. A move changes the
    # plain points-weighted grade too, so it counts with the flag off as well
    # (owner 2026-12-13).
    moved_from = getattr(instance, "_moved_from_course_id", None)
    if moved_from is not None:
        # The new course's setting decides whether the task exists.
        if grade_service.categories_enabled():
            grade_categories.sync_missing_work_task(instance)
        grade_categories.recalculate_after_move(moved_from, instance.course_id)
        return
    if not grade_service.categories_enabled():
        return

    before = getattr(instance, "_e2_before", None)
    counts_missing = (
        before["course__missing_counts_as_zero"]
        if before is not None
        else bool(
            Course.objects.filter(pk=instance.course_id)
            .values_list("missing_counts_as_zero", flat=True)
            .first()
        )
    )
    grade_categories.sync_missing_work_task(
        instance, course_counts_missing=counts_missing
    )
    if created:
        # SM 2026-11-19: made already counting as missing (published, due
        # date past): no task will fire, so recompute now.
        grade_categories.recalculate_if_missing_now(
            instance, course_counts_missing=counts_missing
        )
        return
    if before is None:
        return
    changed = {
        field
        for field in _E2_ASSIGNMENT_FIELDS
        if before[field] != getattr(instance, field)
    }
    weighs = changed & {"category_id", "relative_weight", "total_points"}
    timing = changed & {"status", "due_date"}
    if weighs or (timing and counts_missing):
        grade_categories.recalculate_course(instance.course_id, source="assignment")


@receiver(post_delete, sender=Assignment)
def delete_missing_work_task(sender, instance, **kwargs):
    if not grade_service.categories_enabled():
        return
    from classrooms import grade_categories

    grade_categories.delete_missing_work_task(instance.pk)


@receiver(pre_save, sender=Course)
def remember_missing_setting(sender, instance, **kwargs):
    instance._e2_counted_missing = None
    if not grade_service.categories_enabled() or instance._state.adding:
        return
    instance._e2_counted_missing = (
        Course.objects.filter(pk=instance.pk)
        .values_list("missing_counts_as_zero", flat=True)
        .first()
    )


@receiver(post_save, sender=Course)
def recalculate_on_missing_setting_change(sender, instance, created, **kwargs):
    if not grade_service.categories_enabled():
        return
    before = getattr(instance, "_e2_counted_missing", None)
    if created or before is None or before == instance.missing_counts_as_zero:
        return
    from classrooms import grade_categories

    grade_categories.sync_course_missing_work_tasks(instance)
    grade_categories.recalculate_course(instance.pk, source="missing_work_setting")
