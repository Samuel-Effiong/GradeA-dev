"""Whether a student is excused from an assignment, for the teacher's pages
(owner, 2026-12-23): the frontend shows "Excuse" or "Remove excuse" from it.

One correlated subquery on the row's own query, so a list costs no query
per row. Students are never sent it.
"""

from django.db.models import OuterRef, Subquery

from .models import ExcusedWork, StudentSubmission

#: The keys added to a teacher's submission rows.
EXCUSED_FIELDS = ("excused", "excused_at")

#: The annotation name; not a model field, so it cannot clash with one.
ANNOTATION = "excused_since"

EXCUSED_HELP = (
    "Teachers only. True when the teacher excused this student from this "
    "assignment (POST assignments/{id}/excused); then the work counts neither "
    "for nor against the grade."
)
EXCUSED_AT_HELP = "Teachers only. When the excuse was made; null when not excused."


def excused_since(assignment_id=None):
    """When the outer row's student (its `student_id`) was excused from
    `assignment_id`, or from the outer row's own `assignment_id` when none
    is given; NULL when not excused."""
    rows = ExcusedWork.objects.filter(student_id=OuterRef("student_id"))
    if assignment_id is None:
        rows = rows.filter(assignment_id=OuterRef("assignment_id"))
    else:
        rows = rows.filter(assignment_id=assignment_id)
    return Subquery(rows.values("excused_at")[:1])


def with_excused(queryset):
    """Submissions, each annotated with when its student was excused."""
    return queryset.annotate(**{ANNOTATION: excused_since()})


def excused_at_of(submission):
    """The annotation when the row came from `with_excused`; otherwise one
    query, kept on the row."""
    if not hasattr(submission, ANNOTATION):
        setattr(
            submission,
            ANNOTATION,
            ExcusedWork.objects.filter(
                student_id=submission.student_id,
                assignment_id=submission.assignment_id,
            )
            .values_list("excused_at", flat=True)
            .first(),
        )
    return getattr(submission, ANNOTATION)


def enrolled_students(assignment):
    """GET assignments/{id}/excused: every student enrolled (not withdrawn)
    in the assignment's course, by first name, last name, then id; each
    annotated with their submission's id and when they were excused (both
    NULL when none). Two subqueries on one query: no query per student."""
    from classrooms.models import StudentCourse

    return (
        StudentCourse.objects.active()
        .filter(course_id=assignment.course_id)
        .select_related("student")
        .annotate(
            submission_id=Subquery(
                StudentSubmission.objects.filter(
                    student_id=OuterRef("student_id"), assignment_id=assignment.pk
                ).values("id")[:1]
            ),
            **{ANNOTATION: excused_since(assignment.pk)},
        )
        .order_by("student__first_name", "student__last_name", "student_id")
    )
