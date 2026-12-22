"""Performance by Subject, Unit and Lesson: the teacher's report (BE-C-07,
FR-C-07; plan docs/evidence/tag-reports/PLAN.md, owner answers 2026-12-22,
1-9 A).

GET teacher-admin/dashboard/tag-performance?tag_type=&course_id= or
&session_id=, optionally &student_id= and &tags=. One row per tag of that
type; an assignment with several counts once in each; work with none is the
separate `untagged` figure. The average is grade_service's, over graded work
of students still in the course, excused work left out and missing work not
counted as 0 (answer 1A). The course dashboard's by-unit average follows the
same rule (answer 2A).

Run with:
    python manage.py test dashboard.tests_tag_performance
"""

from typing import TYPE_CHECKING

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from classrooms.grade_categories import excuse_work
from classrooms.models import EnrollmentStatusType
from dashboard.tests_teacher_all_students import Builder
from departments.models import Department
from departments.tests_factories import (
    add_member,
    make_admin,
    make_department,
    make_license,
    make_licensed_teacher,
    make_school,
)
from lessons.models import Lesson, LessonOwnerType, LessonSource, LessonStatus
from students.models import StudentSubmission
from tags.models import AssignmentTag, OwnerType, Tag, TagType
from users.models import UserTypes

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
URL = "teacher-admin-tag-performance"
#: Owner-approved wording (plan question 10).
COURSE_OR_SESSION = "Choose either a course or a session."


class TagBase(Builder):
    TAG_TYPE = TagType.UNIT

    def setUp(self):
        cache.clear()
        self.teacher = self.user(UserTypes.TEACHER)
        self.term = self.session(self.teacher)
        self.course_obj = self.course(self.teacher, self.term)
        self.client.force_authenticate(self.teacher)  # type: ignore[attr-defined]

    # --- data ------------------------------------------------------------

    def lesson(self, title, owner=None, **fields):
        owner = owner or self.teacher
        if isinstance(owner, Department):
            scope = {"owner_type": LessonOwnerType.DEPARTMENT, "department": owner}
        else:
            scope = {"owner_type": LessonOwnerType.TEACHER, "teacher": owner}
        fields.setdefault("status", LessonStatus.PUBLISHED)
        fields.setdefault("last_edited_at", timezone.now())
        return Lesson.objects.create(
            title=title, source=LessonSource.UPLOAD, **scope, **fields
        )

    def make_tag(self, name, tag_type=None, teacher=None, lesson=None):
        tag_type = tag_type or self.TAG_TYPE
        teacher = teacher or self.teacher
        extra = {}
        if tag_type == TagType.LESSON:
            extra["lesson"] = lesson or self.lesson(name, owner=teacher)
        return Tag.objects.create(
            tag_type=tag_type,
            name=name,
            normalized_name=name.lower(),
            owner_type=OwnerType.TEACHER,
            teacher=teacher,
            **extra,
        )

    def tag(self, assignment, *tags):
        for tag in tags:
            AssignmentTag.objects.create(assignment=assignment, tag=tag)
        return assignment

    def work(self, *scores, course=None, students=None):
        """An assignment out of 100, one graded paper per score."""
        course = course or self.course_obj
        assignment = self.assignment(course)
        assignment.total_points = 100
        assignment.save(update_fields=["total_points"])
        for i, score in enumerate(scores):
            if students:
                student = students[i]
            else:
                student = self.user(UserTypes.STUDENT)
                self.enrol(student, course)
            self.paper(assignment, student, score)
        return assignment

    def paper(self, assignment, student, score, **fields):
        values = {
            "answers": {"q1": "a"},
            "score": score,
            "score_percentage": score,
            "max_points": 100,
            "graded_at": timezone.now(),
            "is_published": True,
            **fields,
        }
        return StudentSubmission.objects.create(
            assignment=assignment, student=student, **values
        )

    # --- reading ---------------------------------------------------------

    def get(self, expected=status.HTTP_200_OK, **params):
        params.setdefault("tag_type", self.TAG_TYPE)
        if "session_id" not in params:
            params.setdefault("course_id", self.course_obj.id)
        params = {k: v for k, v in params.items() if v is not None}
        response = self.client.get(reverse(URL), params)  # type: ignore[attr-defined]
        # The dark route answers as an unknown URL does: plain JSON.
        data = getattr(response, "data", None) or response.json()
        self.assertEqual(response.status_code, expected, data)  # type: ignore[attr-defined]
        return data

    def rows(self, **params):
        return [
            (row["name"], round(float(row["average"]), 2), row["student_count"])
            for row in self.get(**params)["results"]
        ]


if TYPE_CHECKING:

    class _Case(TagBase, APITestCase):
        pass

else:
    _Case = object


class ByTagMixin(_Case):
    """The same behavior for every tag type (one implementation)."""

    def test_one_row_per_tag_by_name_and_the_untagged_figure(self):
        b, a = self.make_tag("Beta"), self.make_tag("Alpha")
        self.tag(self.work(40, 60), b)
        self.tag(self.work(90), a)
        self.work(20)
        data = self.get()
        self.assertEqual(data["count"], 2)
        self.assertEqual(
            [
                (
                    r["tag_id"],
                    r["name"],
                    round(r["average"], 2),
                    r["assignment_count"],
                    r["student_count"],
                    r["graded_count"],
                )
                for r in data["results"]
            ],
            [(str(a.pk), "Alpha", 90.0, 1, 1, 1), (str(b.pk), "Beta", 50.0, 1, 2, 2)],
        )
        self.assertEqual(
            data["untagged"],
            {
                "average": 20.0,
                "assignment_count": 1,
                "student_count": 1,
                "graded_count": 1,
            },
        )

    def test_untagged_is_null_when_all_work_is_tagged(self):
        self.tag(self.work(70), self.make_tag("Alpha"))
        self.assertIsNone(self.get()["untagged"])

    def test_an_assignment_with_two_tags_counts_once_in_each(self):
        a, b = self.make_tag("Alpha"), self.make_tag("Beta")
        self.tag(self.work(40, 60), a, b)
        self.tag(self.work(100), a)
        self.assertEqual(
            self.rows(), [("Alpha", round(200 / 3, 2), 3), ("Beta", 50.0, 2)]
        )

    def test_tags_of_another_type_are_untagged_here(self):
        other = next(t for t in TagType if t != self.TAG_TYPE)
        self.tag(self.work(30), self.make_tag("Other", tag_type=other))
        data = self.get()
        self.assertEqual(data["results"], [])
        self.assertEqual(data["untagged"]["average"], 30.0)

    def test_excused_work_is_left_out(self):
        tag = self.make_tag("Alpha")
        assignment = self.tag(self.work(40, 80), tag)
        excused = assignment.submissions.get(score=40).student
        excuse_work(assignment, excused, actor=self.teacher)
        self.assertEqual(self.rows(), [("Alpha", 80.0, 1)])

    def test_a_withdrawn_students_work_is_left_out(self):
        tag = self.make_tag("Alpha")
        assignment = self.tag(self.work(40, 80), tag)
        gone = assignment.submissions.get(score=40).student
        gone.enrollments.update(enrollment_status=EnrollmentStatusType.WITHDRAWN)
        self.assertEqual(self.rows(), [("Alpha", 80.0, 1)])

    def test_ungraded_work_is_left_out(self):
        tag = self.make_tag("Alpha")
        assignment = self.tag(self.work(80), tag)
        student = self.user(UserTypes.STUDENT)
        self.enrol(student, self.course_obj)
        self.paper(assignment, student, None, score_percentage=None, graded_at=None)
        self.assertEqual(self.rows(), [("Alpha", 80.0, 1)])

    def test_missing_work_does_not_count_as_zero(self):
        self.course_obj.missing_counts_as_zero = True
        self.course_obj.save(update_fields=["missing_counts_as_zero"])
        tag = self.make_tag("Alpha")
        student = self.user(UserTypes.STUDENT)
        self.enrol(student, self.course_obj)
        self.tag(self.work(80, students=[student]), tag)
        overdue = self.assignment(self.course_obj, due=timezone.now())
        self.tag(overdue, tag)
        self.assertEqual(self.rows(), [("Alpha", 80.0, 1)])

    def test_a_session_covers_each_of_its_courses_and_no_other(self):
        tag = self.make_tag("Alpha")
        second = self.course(self.teacher, self.term)
        elsewhere = self.course(self.teacher, self.session(self.teacher))
        self.tag(self.work(40), tag)
        self.tag(self.work(80, course=second), tag)
        self.tag(self.work(0, course=elsewhere), tag)
        self.assertEqual(
            self.rows(session_id=self.term.id, course_id=None),
            [("Alpha", 60.0, 2)],
        )

    def test_one_students_results(self):
        tag = self.make_tag("Alpha")
        ann = self.user(UserTypes.STUDENT)
        bob = self.user(UserTypes.STUDENT)
        for student in (ann, bob):
            self.enrol(student, self.course_obj)
        self.tag(self.work(30, 90, students=[ann, bob]), tag)
        self.work(10, students=[bob])
        data = self.get(student_id=ann.id)
        self.assertEqual(
            [(r["name"], r["average"]) for r in data["results"]], [("Alpha", 30.0)]
        )
        self.assertIsNone(data["untagged"])

    def test_filtered_by_tags_keeps_work_carrying_every_one(self):
        a, b = self.make_tag("Alpha"), self.make_tag("Beta")
        subject = self.make_tag("Filter", tag_type=self.other_type())
        self.tag(self.work(40), a, subject)
        self.tag(self.work(80), b)
        self.assertEqual(self.rows(tags=str(subject.pk)), [("Alpha", 40.0, 1)])

    def other_type(self):
        return next(t for t in TagType if t != self.TAG_TYPE)

    def test_paged_with_untagged_on_every_page(self):
        for name in ("Alpha", "Beta", "Gamma"):
            self.tag(self.work(50), self.make_tag(name))
        self.work(10)
        first = self.get(page_size=2)
        second = self.get(page_size=2, page=2)
        self.assertEqual(first["count"], 3)
        self.assertEqual([r["name"] for r in first["results"]], ["Alpha", "Beta"])
        self.assertEqual([r["name"] for r in second["results"]], ["Gamma"])
        self.assertEqual(first["untagged"], second["untagged"])

    def test_ordered_by_average(self):
        for name, score in (("Alpha", 70), ("Beta", 30), ("Gamma", 50)):
            self.tag(self.work(score), self.make_tag(name))
        self.assertEqual(
            [r[0] for r in self.rows(ordering="average")], ["Beta", "Gamma", "Alpha"]
        )
        self.assertEqual(
            [r[0] for r in self.rows(ordering="-average")], ["Alpha", "Gamma", "Beta"]
        )

    def test_the_query_count_does_not_grow_with_the_tags(self):
        work = [self.work(50) for _ in range(5)]
        self.tag(work[0], self.make_tag("T0"))
        with CaptureQueriesContext(connection) as one:
            self.get()
        cache.clear()
        for n in range(1, 5):
            self.tag(work[n], self.make_tag(f"T{n}"))
        with CaptureQueriesContext(connection) as five:
            self.assertEqual(self.get()["count"], 5)
        self.assertEqual(len(five), len(one))

    def test_an_excuse_that_leaves_the_grade_alone_still_refreshes(self):
        tag = self.make_tag("Alpha")
        ann = self.user(UserTypes.STUDENT)
        bob = self.user(UserTypes.STUDENT)
        for student in (ann, bob):
            self.enrol(student, self.course_obj)
        assignment = self.tag(self.work(40, 80, students=[ann, bob]), tag)
        # Ann's other work is also 40, so her final grade stays 40 when the
        # tagged paper is excused: no enrollment save clears the cache.
        self.work(40, students=[ann])
        self.assertEqual(self.rows(), [("Alpha", 60.0, 2)])  # now cached
        final = ann.enrollments.get().final_grade
        excuse_work(assignment, ann, actor=self.teacher)
        self.assertEqual(ann.enrollments.get().final_grade, final)
        self.assertEqual(self.rows(), [("Alpha", 80.0, 1)])

    @override_settings(GRADE_CATEGORIES_ENABLED=True)
    def test_points_weighted_when_categories_are_on(self):
        tag = self.make_tag("Alpha")
        assignment = self.tag(self.work(40), tag)
        small = self.assignment(self.course_obj)
        self.tag(small, tag)
        student = self.user(UserTypes.STUDENT)
        self.enrol(student, self.course_obj)
        self.paper(small, student, 10, score_percentage=100, max_points=10)
        # (40 + 10) / (100 + 10), not the mean of 40% and 100%
        self.assertEqual(self.rows()[0][1], round(50 / 110 * 100, 2))
        self.assertIsNotNone(assignment)


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class SubjectTest(ByTagMixin, TagBase, APITestCase):
    TAG_TYPE = TagType.SUBJECT


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class UnitTest(ByTagMixin, TagBase, APITestCase):
    TAG_TYPE = TagType.UNIT


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class LessonTagTest(ByTagMixin, TagBase, APITestCase):
    TAG_TYPE = TagType.LESSON

    def test_the_row_links_a_lesson_the_teacher_can_read(self):
        tag = self.make_tag("Fractions")
        self.tag(self.work(50), tag)
        self.assertEqual(self.get()["results"][0]["lesson_id"], str(tag.lesson_id))

    @override_settings(DEPARTMENTS_ENABLED=True)
    def test_a_lesson_no_longer_readable_keeps_its_row_without_a_link(self):
        school = make_school()
        license_sub = make_license(school, make_admin(school))
        teacher = make_licensed_teacher(school, license_sub)
        self.client.force_authenticate(teacher)  # type: ignore[attr-defined]
        department = make_department(school)
        membership = add_member(department, teacher)
        lesson = self.lesson("Shared fractions", owner=department)
        term = self.session(teacher)
        self.course_obj = self.course(teacher, term)
        self.tag(
            self.work(50),
            self.make_tag("Shared fractions", teacher=teacher, lesson=lesson),
        )
        self.assertEqual(self.get()["results"][0]["lesson_id"], str(lesson.pk))
        membership.delete()
        cache.clear()
        row = self.get()["results"][0]
        self.assertEqual((row["name"], row["lesson_id"]), ("Shared fractions", None))

    def test_a_lesson_back_in_draft_keeps_its_row(self):
        tag = self.make_tag("Fractions")
        self.tag(self.work(50), tag)
        Lesson.objects.filter(pk=tag.lesson_id).update(status=LessonStatus.DRAFT)
        self.assertEqual(self.rows(), [("Fractions", 50.0, 1)])


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True)
class ScopeAndErrorsTest(TagBase, APITestCase):
    def test_another_teachers_course_session_or_student_is_not_found(self):
        other = self.user(UserTypes.TEACHER)
        other_term = self.session(other)
        other_course = self.course(other, other_term)
        stranger = self.user(UserTypes.STUDENT)
        self.enrol(stranger, other_course)
        self.get(status.HTTP_404_NOT_FOUND, course_id=other_course.id)
        self.get(status.HTTP_404_NOT_FOUND, session_id=other_term.id, course_id=None)
        self.get(status.HTTP_404_NOT_FOUND, student_id=stranger.id)

    def test_course_or_session_but_not_both_or_neither(self):
        for params in ({"course_id": None}, {"session_id": self.term.id}):
            if "session_id" in params:
                params["course_id"] = self.course_obj.id
            data = self.get(status.HTTP_400_BAD_REQUEST, **params)
            self.assertIn(COURSE_OR_SESSION, str(data))

    def test_an_unknown_tag_type_is_refused(self):
        self.get(status.HTTP_400_BAD_REQUEST, tag_type="COLOR")

    def test_students_and_admins_may_not_ask(self):
        for kind in (UserTypes.STUDENT, UserTypes.SCHOOL_ADMIN):
            self.client.force_authenticate(self.user(kind))  # type: ignore[attr-defined]
            self.get(status.HTTP_403_FORBIDDEN)

    @override_settings(TAGS_ENABLED=False)
    def test_dark_while_tags_are_off(self):
        self.get(status.HTTP_404_NOT_FOUND)


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class CourseDashboardByUnitTest(TagBase, APITestCase):
    """Answer 2A: the course dashboard's by-unit average uses the same rows."""

    def by_unit(self):
        cache.clear()
        response = self.client.get(  # type: ignore[attr-defined]
            reverse("teacher-admin-courses", kwargs={"course_id": self.course_obj.id})
        )
        return [
            (row["unit_tag_name"], round(float(row["avg_score"]), 2))
            for row in response.data["performance"]["average_assignment_grade_by_unit"]
        ]

    def test_excused_and_withdrawn_work_no_longer_count(self):
        unit = self.make_tag("Fractions", tag_type=TagType.UNIT)
        assignment = self.tag(self.work(20, 40, 80), unit)
        excuse_work(
            assignment, assignment.submissions.get(score=20).student, actor=self.teacher
        )
        assignment.submissions.get(score=40).student.enrollments.update(
            enrollment_status=EnrollmentStatusType.WITHDRAWN
        )
        self.assertEqual(self.by_unit(), [("Fractions", 80.0)])

    def test_it_matches_the_report(self):
        unit = self.make_tag("Fractions", tag_type=TagType.UNIT)
        self.tag(self.work(30, 70), unit)
        self.work(55)
        report = self.get(tag_type=TagType.UNIT)
        self.assertEqual(
            self.by_unit(),
            [
                ("Fractions", report["results"][0]["average"]),
                (None, report["untagged"]["average"]),
            ],
        )


def unwrap(response):
    body = response.json()
    return body.get("data", body)


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class FilteredListsTest(TagBase, APITestCase):
    """?tags= on the submissions list (teachers only) and on a course's
    students (answer 8A: the work listed, the counts and best/worst narrow;
    "average for this tag" is added; average_grade, trend and at_risk stay).
    Without ?tags= nothing changes."""

    def setUp(self):
        super().setUp()
        self.ann = self.user(UserTypes.STUDENT)
        self.enrol(self.ann, self.course_obj)
        self.unit = self.make_tag("Forces")
        self.tagged = self.tag(self.work(90, students=[self.ann]), self.unit)
        self.excused = self.tag(self.work(10, students=[self.ann]), self.unit)
        excuse_work(self.excused, self.ann, actor=self.teacher)
        self.other = self.work(30, students=[self.ann])

    def list_ids(self, response):
        return {row["assignment"] for row in unwrap(response)["results"]}

    def submissions(self, user=None, **params):
        if user:
            self.client.force_authenticate(user)  # type: ignore[attr-defined]
        return self.client.get(  # type: ignore[attr-defined]
            reverse("student-submission-list"), params
        )

    def students(self, **params):
        response = self.client.get(  # type: ignore[attr-defined]
            reverse("teacher-admin-students", kwargs={"course_id": self.course_obj.id}),
            params,
        )
        self.assertEqual(response.status_code, 200, response.content)
        return unwrap(response)["results"][0]

    def test_submissions_narrow_to_the_tag(self):
        response = self.submissions(tags=str(self.unit.id))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            {str(i) for i in self.list_ids(response)},
            {str(self.tagged.id), str(self.excused.id)},
        )

    def test_submissions_without_tags_are_unchanged(self):
        response = self.submissions()
        self.assertEqual(len(self.list_ids(response)), 3)

    def test_a_student_sending_tags_is_refused(self):
        response = self.submissions(user=self.ann, tags=str(self.unit.id))
        self.assertEqual(response.status_code, 403, response.content)

    def test_another_teachers_tag_matches_nothing(self):
        theirs = self.make_tag("Forces", teacher=self.user(UserTypes.TEACHER))
        response = self.submissions(tags=str(theirs.id))
        self.assertEqual(self.list_ids(response), set())

    def test_course_students_narrow_and_add_the_tag_average(self):
        whole = self.students()
        row = self.students(tags=str(self.unit.id))
        self.assertEqual(row["assignment_assigned"], 2)
        self.assertEqual(row["assignment_submitted"], 2)
        self.assertEqual(
            {h["assignment_title"] for h in row["assignment_history"]},
            {self.tagged.title, self.excused.title},
        )
        self.assertEqual(row["best_assignment"]["id"], str(self.tagged.id))
        self.assertEqual(row["worst_assignment"]["id"], str(self.excused.id))
        # Excused work is left out of the tag average (answer 1A).
        self.assertEqual(row["tag_average_grade"], 90.0)
        for name in ("average_grade", "grade_trend", "at_risk"):
            self.assertEqual(row[name], whole[name], name)

    def test_course_students_without_tags_have_no_tag_average(self):
        row = self.students()
        self.assertNotIn("tag_average_grade", row)
        self.assertEqual(row["assignment_assigned"], 3)

    def test_no_counted_work_under_the_tag_gives_null(self):
        empty = self.make_tag("Waves")
        self.tag(self.work(50), empty)  # someone else's paper only
        row = self.students(tags=str(empty.id))
        self.assertIsNone(row["tag_average_grade"])
        self.assertEqual(row["assignment_history"], [])

    @override_settings(TAGS_ENABLED=False)
    def test_ignored_while_tags_are_off(self):
        row = self.students(tags=str(self.unit.id))
        self.assertNotIn("tag_average_grade", row)
        self.assertEqual(row["assignment_assigned"], 3)


#: Owner-approved wording (plan question 10).
PRIVACY = (
    "Averages aren't shown for groups of fewer than 5 students, to protect "
    "their privacy."
)
SESSION_NEEDED = "Choose a session to see this report."
SCHOOL_URL = "school-admin-tag-performance"


@override_settings(
    CACHES=LOCMEM,
    TAGS_ENABLED=True,
    GRADE_CATEGORIES_ENABLED=False,
    DEPARTMENTS_ENABLED=True,
)
class SchoolReportTest(TagBase, APITestCase):
    """GET school-admin/dashboard/tag-performance?tag_type=&session_id=
    (plan §4, §5.2; answers 4, 5, 6, 7, 9 A). One session; released grades
    only; Subject/Unit merged across teachers by normalized name; named rows
    only for the school's published department lessons, every other lesson
    in `other_lessons`; a figure under 5 students is hidden."""

    def setUp(self):
        super().setUp()
        from classrooms.models import Session, SessionOwnerType

        self.school = make_school()
        self.admin = make_admin(self.school)
        self.t1 = self.user(UserTypes.TEACHER, school=self.school)
        self.t2 = self.user(UserTypes.TEACHER, school=self.school)
        self.term = Session.objects.create(
            name="Term", owner_type=SessionOwnerType.SCHOOL, school=self.school
        )
        self.c1 = self.course(self.t1, self.term)
        self.c2 = self.course(self.t2, self.term)
        self.department = make_department(self.school)
        self.client.force_authenticate(self.admin)  # type: ignore[attr-defined]

    def school_get(self, expected=status.HTTP_200_OK, **params):
        params.setdefault("tag_type", TagType.UNIT)
        params.setdefault("session_id", self.term.id)
        params = {k: v for k, v in params.items() if v is not None}
        response = self.client.get(reverse(SCHOOL_URL), params)  # type: ignore[attr-defined]
        data = getattr(response, "data", None) or response.json()
        self.assertEqual(response.status_code, expected, data)  # type: ignore[attr-defined]
        self.text = response.content.decode()
        return data

    def scored(self, tag, *scores, course=None, **fields):
        assignment = self.work(*scores, course=course or self.c1)
        if fields:
            StudentSubmission.objects.filter(assignment=assignment).update(**fields)
        return self.tag(assignment, tag)

    # --- scope and errors --------------------------------------------------

    def test_a_session_is_required(self):
        data = self.school_get(status.HTTP_400_BAD_REQUEST, session_id=None)
        self.assertIn(SESSION_NEEDED, str(data))

    def test_another_schools_session_is_refused(self):
        from classrooms.models import Session, SessionOwnerType

        theirs = Session.objects.create(
            name="Term", owner_type=SessionOwnerType.SCHOOL, school=make_school()
        )
        self.school_get(status.HTTP_400_BAD_REQUEST, session_id=theirs.id)

    def test_a_teacher_is_refused(self):
        self.client.force_authenticate(self.t1)  # type: ignore[attr-defined]
        self.school_get(status.HTTP_403_FORBIDDEN)

    @override_settings(TAGS_ENABLED=False)
    def test_dark_while_tags_are_off(self):
        self.school_get(status.HTTP_404_NOT_FOUND)

    # --- grouping ----------------------------------------------------------

    def test_two_teachers_spellings_are_one_row(self):
        # Two spellings, one normalized name; the first in any collation
        # is shown.
        theirs = self.make_tag("Fractions.", teacher=self.t2)
        Tag.objects.filter(pk=theirs.pk).update(normalized_name="fractions")
        self.scored(theirs, 60, 60, 60, course=self.c2)
        self.scored(self.make_tag("Fractions", teacher=self.t1), 90, 90, 90)
        data = self.school_get()
        self.assertEqual(data["count"], 1)
        row = data["results"][0]
        self.assertEqual(
            row,
            {
                "name": "Fractions",
                "lesson_id": None,
                "average": 75.0,
                "student_count": 6,
                "too_few_students": False,
            },
        )
        self.assertIsNone(data["notice"])
        self.assertEqual(data["minimum_students"], 5)

    def test_only_released_grades_count(self):
        tag = self.make_tag("Forces", teacher=self.t1)
        self.scored(tag, 80, 80, 80, 80, 80)
        self.scored(tag, 10, 10, 10, 10, 10, is_published=False)
        self.assertEqual(self.school_get()["results"][0]["average"], 80.0)

    # --- the floor ---------------------------------------------------------

    def test_under_five_students_is_hidden_with_the_sentence(self):
        self.scored(self.make_tag("Waves", teacher=self.t1), 11, 12, 13, 14)
        self.scored(self.make_tag("Forces", teacher=self.t1), 50, 50, 50, 50, 50)
        data = self.school_get()
        rows = {row["name"]: row for row in data["results"]}
        self.assertEqual(
            rows["Waves"],
            {
                "name": "Waves",
                "lesson_id": None,
                "average": None,
                "student_count": None,
                "too_few_students": True,
            },
        )
        self.assertEqual(rows["Forces"]["student_count"], 5)
        self.assertEqual(data["notice"], PRIVACY)
        self.assertNotIn("12.5", self.text)

    def test_hidden_rows_sort_last_by_name_either_way(self):
        self.scored(self.make_tag("Alpha", teacher=self.t1), 99, 99)
        self.scored(self.make_tag("Beta", teacher=self.t1), 1)
        self.scored(self.make_tag("Gamma", teacher=self.t1), 40, 40, 40, 40, 40)
        self.scored(self.make_tag("Delta", teacher=self.t1), 70, 70, 70, 70, 70)
        for ordering, shown in (
            ("average", ["Gamma", "Delta"]),
            ("-average", ["Delta", "Gamma"]),
        ):
            cache.clear()
            names = [r["name"] for r in self.school_get(ordering=ordering)["results"]]
            self.assertEqual(names, [*shown, "Alpha", "Beta"], ordering)

    def test_the_floor_holds_for_untagged_work(self):
        self.work(30, 30, course=self.c1)  # no Unit tag, two students
        data = self.school_get()
        self.assertEqual(
            data["untagged"],
            {"average": None, "student_count": None, "too_few_students": True},
        )
        self.assertEqual(data["notice"], PRIVACY)

    # --- lessons -----------------------------------------------------------

    def test_only_published_department_lessons_are_named(self):
        shared = self.lesson("Shared vectors", owner=self.department)
        draft = self.lesson(
            "Dept draft", owner=self.department, status=LessonStatus.DRAFT
        )
        own = self.make_tag("My secret lesson", TagType.LESSON, teacher=self.t1)
        self.scored(
            self.make_tag(
                "Shared vectors", TagType.LESSON, teacher=self.t1, lesson=shared
            ),
            60,
            60,
            60,
            60,
            60,
        )
        self.scored(own, 40, 40, 40, 40, 40)
        self.scored(
            self.make_tag("Dept draft", TagType.LESSON, teacher=self.t1, lesson=draft),
            80,
            80,
            80,
            80,
            80,
        )
        data = self.school_get(tag_type=TagType.LESSON)
        self.assertEqual(
            data["results"],
            [
                {
                    "name": "Shared vectors",
                    "lesson_id": str(shared.pk),
                    "average": 60.0,
                    "student_count": 5,
                    "too_few_students": False,
                }
            ],
        )
        self.assertEqual(
            data["other_lessons"],
            {"average": 60.0, "student_count": 10, "too_few_students": False},
        )
        self.assertNotIn("My secret lesson", self.text)
        self.assertNotIn("Dept draft", self.text)

    def test_two_lessons_with_one_title_stay_two_rows(self):
        first = self.lesson("Review", owner=self.department)
        second = self.lesson("Review", owner=self.department)
        for lesson in (first, second):
            self.scored(
                self.make_tag("Review", TagType.LESSON, teacher=self.t1, lesson=lesson),
                50,
                50,
                50,
                50,
                50,
            )
        self.assertEqual(self.school_get(tag_type=TagType.LESSON)["count"], 2)

    def test_a_renamed_department_lesson_shows_at_once(self):
        from lessons.service import update_lesson

        shared = self.lesson("Old title", owner=self.department)
        self.scored(
            self.make_tag("Old title", TagType.LESSON, teacher=self.t1, lesson=shared),
            60,
            60,
            60,
            60,
            60,
        )
        self.assertEqual(
            self.school_get(tag_type=TagType.LESSON)["results"][0]["name"],
            "Old title",
        )
        update_lesson(
            shared, self.admin, expected_version=shared.version, title="New title"
        )
        self.assertEqual(
            self.school_get(tag_type=TagType.LESSON)["results"][0]["name"],
            "New title",
        )

    def test_an_unpublished_department_lesson_moves_to_other_lessons_at_once(self):
        from lessons.service import update_lesson

        shared = self.lesson("Shared", owner=self.department)
        self.scored(
            self.make_tag("Shared", TagType.LESSON, teacher=self.t1, lesson=shared),
            60,
            60,
            60,
            60,
            60,
        )
        self.assertEqual(self.school_get(tag_type=TagType.LESSON)["count"], 1)
        update_lesson(
            shared,
            self.admin,
            expected_version=shared.version,
            status=LessonStatus.DRAFT,
        )
        data = self.school_get(tag_type=TagType.LESSON)
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["other_lessons"]["student_count"], 5)

    # --- nothing that names anyone -------------------------------------------

    def test_no_teacher_course_student_or_tag_identifier_appears(self):
        tag = self.make_tag("Forces", teacher=self.t1)
        assignment = self.scored(tag, 50, 50, 50, 50, 50)
        self.school_get()
        students = StudentSubmission.objects.filter(assignment=assignment)
        for value in [
            self.t1.pk,
            self.t2.pk,
            self.c1.pk,
            tag.pk,
            assignment.pk,
            *students.values_list("student_id", flat=True),
        ]:
            self.assertNotIn(str(value), self.text)

    def test_the_query_count_does_not_grow_with_the_tags(self):
        work = [self.work(50, 50, 50, 50, 50, course=self.c1) for _ in range(4)]
        self.tag(work[0], self.make_tag("T0", teacher=self.t1))
        with CaptureQueriesContext(connection) as one:
            self.school_get()
        cache.clear()
        for n in range(1, 4):
            self.tag(work[n], self.make_tag(f"T{n}", teacher=self.t1))
        with CaptureQueriesContext(connection) as four:
            self.assertEqual(self.school_get()["count"], 4)
        self.assertEqual(len(four), len(one))
