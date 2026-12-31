"""Whether a teacher's AI summary of a student is out of date (owner,
2026-12-02): one of the student's grades in the course changed after the
summary was written. Worked out from the stored times, never stored.

A held hand edit changes no grade until it is released (owner, 2026-12-31),
so the time of the last change by hand is the released grade's:
students.held_hand_edits.released_regraded_at for a row already read, and
released_regraded_at_sql, the same rule, in a query."""

from students.held_hand_edits import released_regraded_at_sql
from students.models import StudentSubmission


def grades_changed_since(generated_at, grade_times) -> bool:
    """`grade_times`: (graded_at, released regraded_at) of each of the
    student's submissions in the course. With no summary nothing is out of
    date."""
    if generated_at is None:
        return False
    return any(
        moment is not None and moment > generated_at
        for times in grade_times
        for moment in times
    )


def summary_out_of_date(enrollment) -> bool:
    """For one enrollment, with one query."""
    return grades_changed_since(
        enrollment.ai_summary_generated_at,
        StudentSubmission.objects.filter(
            student_id=enrollment.student_id,
            assignment__course_id=enrollment.course_id,
        ).values_list("graded_at", released_regraded_at_sql()),
    )
