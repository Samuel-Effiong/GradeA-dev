"""Performance by Subject, Unit and Lesson (BE-C-07, FR-C-07; plan
docs/evidence/tag-reports/PLAN.md, owner answers 2026-12-22, 1-9 A).

One implementation for the three tag types: the type is an argument.

* `grouped` is one query: the counted rows (grade_service
  .counted_for_averages, chosen by the caller) of each tag of the type,
  grouped by tag. An assignment with several tags of the type counts once
  in each; one link per assignment and tag means never twice in one.
* `untagged` is one query: the counted rows with no tag of the type.

Averages are grade_service.mean_percentage, as every dashboard average
(FR-E-06). No AI, no credits. Callers scope the submissions first (the
teacher's reachable courses; a school's session); this module never widens
them.
"""

from django.db.models import Count, Exists, F, OuterRef

from classrooms import grade_service
from tags.models import AssignmentTag, TagType

LINK = "assignment__tag_links__tag"

#: Owner-approved wording (plan question 10, 2026-12-22).
COURSE_OR_SESSION = "Choose either a course or a session."

#: ?ordering= values. Name is the tag's normalized name (FR-C-08).
ORDERINGS = ("name", "average", "-average")


def figures():
    """The figures of one group of counted rows, as aggregates."""
    return {
        "average": grade_service.mean_percentage(),
        "assignment_count": Count("assignment_id", distinct=True),
        "student_count": Count("student_id", distinct=True),
        "graded_count": Count("pk"),
    }


def _has_tag(tag_type):
    return Exists(
        AssignmentTag.objects.filter(
            assignment_id=OuterRef("assignment_id"), tag__tag_type=tag_type
        )
    )


def grouped(rows, tag_type, ordering="name"):
    """Per tag of `tag_type`: its id, name, lesson and figures, as a values
    queryset the caller may page. `rows` are counted rows."""
    if tag_type not in TagType.values:
        raise ValueError(f"not a tag type: {tag_type!r}")
    query = (
        rows.filter(**{f"{LINK}__tag_type": tag_type})
        .values(
            row_tag_id=F(f"{LINK}__id"),
            row_name=F(f"{LINK}__name"),
            row_key=F(f"{LINK}__normalized_name"),
            row_lesson_id=F(f"{LINK}__lesson_id"),
        )
        .annotate(**figures())
    )
    by_name = ("row_key", "row_tag_id")
    if ordering == "average":
        return query.order_by(F("average").asc(nulls_last=True), *by_name)
    if ordering == "-average":
        return query.order_by(F("average").desc(nulls_last=True), *by_name)
    return query.order_by(*by_name)


def untagged(rows, tag_type):
    """The figures of the counted rows with no tag of `tag_type`, or None
    when there are none."""
    found = rows.filter(~_has_tag(tag_type)).aggregate(**figures())
    return found if found["graded_count"] else None


def rounded(value):
    return None if value is None else round(float(value), 2)


def figures_out(row):
    return {
        "average": rounded(row["average"]),
        "assignment_count": row["assignment_count"],
        "student_count": row["student_count"],
        "graded_count": row["graded_count"],
    }


def teacher_rows(page, readable_lesson_ids=frozenset()):
    """The teacher's page of rows. `lesson_id` only for a lesson they can
    read now; a row whose lesson they cannot read keeps its last title."""
    return [
        {
            "tag_id": str(row["row_tag_id"]),
            "name": row["row_name"],
            "lesson_id": (
                str(row["row_lesson_id"])
                if row["row_lesson_id"] in readable_lesson_ids
                else None
            ),
            **figures_out(row),
        }
        for row in page
    ]


def teacher_report(request, query, *, view=None):
    """GET teacher-admin/dashboard/tag-performance: one page of the
    teacher's tags of one type, and the untagged figure. A course, session
    or student the teacher cannot reach is a 404. At most five queries
    (course or session, student, count, page, untagged), plus one for
    which lessons a LESSON page may link to."""
    from django.http import Http404
    from django.shortcuts import get_object_or_404

    from AutoGrader.pagination import StandardPageNumberPagination
    from classrooms.models import StudentCourse, reachable_courses, teacher_sessions
    from lessons.access import readable_lessons
    from students.models import StudentSubmission
    from tags.assignment_field import assignments_carrying_tags

    user = request.user
    courses = reachable_courses(user)
    if query.get("course_id"):
        course = get_object_or_404(courses, pk=query["course_id"])
        courses = courses.filter(pk=course.pk)
    else:
        session = get_object_or_404(teacher_sessions(user), pk=query["session_id"])
        courses = courses.filter(session_id=session.pk)
    submissions = StudentSubmission.objects.filter(assignment__course__in=courses)
    student_id = query.get("student_id")
    if student_id:
        if not StudentCourse.objects.filter(
            course__in=courses, student_id=student_id
        ).exists():
            raise Http404
        submissions = submissions.filter(student_id=student_id)
    matching = assignments_carrying_tags(request)
    if matching is not None:
        submissions = submissions.filter(assignment_id__in=matching)
    rows = grade_service.counted_for_averages(submissions)

    tag_type = query["tag_type"]
    paginator = StandardPageNumberPagination()
    page = paginator.paginate_queryset(
        grouped(rows, tag_type, query.get("ordering", "name")), request, view=view
    )
    page = list(page or [])
    readable: set = set()
    if tag_type == TagType.LESSON:
        lesson_ids = [row["row_lesson_id"] for row in page if row["row_lesson_id"]]
        if lesson_ids:
            readable = set(
                readable_lessons(user)
                .filter(pk__in=lesson_ids)
                .values_list("pk", flat=True)
            )
    data = paginator.get_paginated_response(teacher_rows(page, readable)).data
    found = untagged(rows, tag_type)
    data["untagged"] = figures_out(found) if found else None
    return data


def student_tag_averages(course, tagged, student_ids):
    """{student id: the average over their counted work in `course` that
    carries the tags named} for one page of a course's students (answer 8A).
    One grouped query; the same rule and maths as the report."""
    from students.models import StudentSubmission

    rows = grade_service.counted_for_averages(
        StudentSubmission.objects.filter(
            assignment__course=course,
            assignment_id__in=tagged,
            student_id__in=student_ids,
        )
    )
    return dict(
        rows.order_by()
        .values("student_id")
        .annotate(average=grade_service.mean_percentage())
        .values_list("student_id", "average")
    )
