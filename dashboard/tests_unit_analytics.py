"""Remove course Topics (owner 2026-12-16, rulings 2A and 1A, 2A of the plan
questions): the three analytics that read a course topic read the
assignment's Unit tags instead.

* Course dashboard: `performance.average_assignment_grade_by_unit`, rows
  `{unit_tag_id, unit_tag_name, avg_score}` by tag name, then one row with a
  null id and name for work in no unit.
* Assignment dashboard: `unit_tags`, `[{id, name}]` by tag name.
* Weekly course summary: a low score counts toward each Unit tag of its
  assignment; the commonality names the unit (wording 2A).

An assignment with several Unit tags counts once in each. While tags are
off, assignment lists show no tags, so neither do these figures.
"""

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from dashboard.services import WeeklyCourseSummaryService
from dashboard.tests_teacher_all_students import Builder
from departments.models import Department
from students.models import StudentSubmission
from tags.models import AssignmentTag, OwnerType, Tag, TagType
from users.models import UserTypes

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


class UnitBase(Builder):
    def setUp(self):
        cache.clear()
        self.teacher = self.user(UserTypes.TEACHER)
        self.term = self.session(self.teacher)
        self.course_obj = self.course(self.teacher, self.term)
        self.client.force_authenticate(self.teacher)  # type: ignore[attr-defined]

    def unit(self, name, owner=None):
        owner = owner or self.teacher
        if isinstance(owner, Department):
            scope = {"owner_type": OwnerType.DEPARTMENT, "department": owner}
        else:
            scope = {"owner_type": OwnerType.TEACHER, "teacher": owner}
        return Tag.objects.create(
            tag_type=TagType.UNIT, name=name, normalized_name=name.lower(), **scope
        )

    def tag(self, assignment, *tags):
        for tag in tags:
            AssignmentTag.objects.create(assignment=assignment, tag=tag)
        return assignment

    def work(self, *scores):
        """An assignment out of 100, with one graded paper per score."""
        assignment = self.assignment(self.course_obj)
        assignment.total_points = 100
        assignment.save(update_fields=["total_points"])
        for score in scores:
            student = self.user(UserTypes.STUDENT)
            self.enrol(student, self.course_obj)
            StudentSubmission.objects.create(
                assignment=assignment,
                student=student,
                answers={"q1": "a"},
                score=score,
                score_percentage=score,
                max_points=100,
                graded_at=assignment.created_at,
                is_published=True,
            )
        return assignment


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class CourseGradeByUnitTest(UnitBase, APITestCase):
    def get(self):
        cache.clear()
        response = self.client.get(
            reverse("teacher-admin-courses", kwargs={"course_id": self.course_obj.id})
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["performance"]

    def rows(self):
        return [
            (
                None if row["unit_tag_id"] is None else str(row["unit_tag_id"]),
                row["unit_tag_name"],
                round(float(row["avg_score"]), 2),
            )
            for row in self.get()["average_assignment_grade_by_unit"]
        ]

    def test_the_topic_figure_is_gone(self):
        self.work(50)
        self.assertNotIn("average_assignment_grade_by_topic", self.get())

    def test_each_unit_by_name_then_work_in_no_unit_last(self):
        fractions, algebra = self.unit("Fractions"), self.unit("Algebra")
        self.tag(self.work(40, 60), fractions)
        self.tag(self.work(90), algebra)
        self.work(20)  # in no unit
        self.assertEqual(
            self.rows(),
            [
                (str(algebra.pk), "Algebra", 90.0),
                (str(fractions.pk), "Fractions", 50.0),
                (None, None, 20.0),
            ],
        )

    def test_an_assignment_with_two_units_counts_once_in_each(self):
        fractions, algebra = self.unit("Fractions"), self.unit("Algebra")
        self.tag(self.work(40, 60), fractions, algebra)
        self.tag(self.work(100), fractions)
        self.assertEqual(
            self.rows(),
            [
                (str(algebra.pk), "Algebra", 50.0),
                (str(fractions.pk), "Fractions", round(200 / 3, 2)),
            ],
        )

    def test_no_null_row_when_all_work_is_in_a_unit(self):
        self.tag(self.work(70), self.unit("Fractions"))
        self.assertEqual([row[0] is None for row in self.rows()], [False])

    def test_subject_and_lesson_tags_are_not_units(self):
        subject = Tag.objects.create(
            tag_type=TagType.SUBJECT,
            name="Maths",
            normalized_name="maths",
            owner_type=OwnerType.TEACHER,
            teacher=self.teacher,
        )
        self.tag(self.work(30), subject)
        self.assertEqual(self.rows(), [(None, None, 30.0)])

    def test_a_department_unit_tag_counts(self):
        department = Department.objects.create(
            school=self._school(), name="Maths", name_key="maths"
        )
        unit = self.unit("Geometry", owner=department)
        self.tag(self.work(80), unit)
        self.assertEqual(self.rows(), [(str(unit.pk), "Geometry", 80.0)])

    def _school(self):
        from classrooms.models import School

        return School.objects.create(name="Unit School")

    @override_settings(GRADE_CATEGORIES_ENABLED=True)
    def test_points_weighted_when_categories_are_on(self):
        fractions = self.unit("Fractions")
        self.tag(self.work(40, 60), fractions)
        self.assertEqual(self.rows(), [(str(fractions.pk), "Fractions", 50.0)])

    @override_settings(TAGS_ENABLED=False)
    def test_with_tags_off_all_work_is_in_no_unit(self):
        self.tag(self.work(40), self.unit("Fractions"))
        self.work(60)
        self.assertEqual(self.rows(), [(None, None, 50.0)])

    def test_the_query_count_does_not_grow_with_the_units(self):
        """The same work, one Unit tag and then five."""
        work = [self.work(50) for _ in range(5)]
        self.tag(work[0], self.unit("U0"))
        with CaptureQueriesContext(connection) as one:
            self.get()
        for n in range(1, 5):
            self.tag(work[n], self.unit(f"U{n}"))
        with CaptureQueriesContext(connection) as five:
            rows = self.get()["average_assignment_grade_by_unit"]
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(five), len(one))


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True)
class AssignmentUnitTagsTest(UnitBase, APITestCase):
    def get(self, assignment):
        cache.clear()
        response = self.client.get(
            reverse(
                "teacher-admin-assignments", kwargs={"assignment_id": assignment.id}
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def test_the_units_by_name_in_place_of_unit(self):
        fractions, algebra = self.unit("Fractions"), self.unit("Algebra")
        assignment = self.tag(self.work(50), fractions, algebra)
        data = self.get(assignment)
        self.assertNotIn("unit", data)
        self.assertEqual(
            [(str(t["id"]), t["name"]) for t in data["unit_tags"]],
            [(str(algebra.pk), "Algebra"), (str(fractions.pk), "Fractions")],
        )

    def test_no_unit_is_an_empty_list(self):
        self.assertEqual(self.get(self.work(50))["unit_tags"], [])

    @override_settings(TAGS_ENABLED=False)
    def test_with_tags_off_it_is_an_empty_list(self):
        assignment = self.tag(self.work(50), self.unit("Fractions"))
        self.assertEqual(self.get(assignment)["unit_tags"], [])


@override_settings(CACHES=LOCMEM, TAGS_ENABLED=True, GRADE_CATEGORIES_ENABLED=False)
class WeeklySummaryUnitsTest(UnitBase, APITestCase):
    SENTENCE = "Several at-risk students are struggling on work in the unit {!r}."

    def low(self, assignment, *students):
        for student in students:
            StudentSubmission.objects.create(
                assignment=assignment,
                student=student,
                answers={"q1": "a"},
                score=10,
                score_percentage=10,
                max_points=100,
                graded_at=assignment.created_at,
                is_published=True,
            )

    def students(self, n=2):
        found = []
        for _ in range(n):
            student = self.user(UserTypes.STUDENT)
            self.enrol(student, self.course_obj)
            found.append(student)
        return found

    def assignment_out_of_100(self):
        assignment = self.assignment(self.course_obj)
        assignment.total_points = 100
        assignment.save(update_fields=["total_points"])
        return assignment

    def summary(self):
        return WeeklyCourseSummaryService().build_course_summary(self.course_obj)

    def test_the_shared_unit_is_named(self):
        ann, bob = self.students()
        fractions = self.unit("Fractions")
        for _ in range(2):
            self.low(self.tag(self.assignment_out_of_100(), fractions), ann, bob)
        self.assertIn(
            self.SENTENCE.format("Fractions"), self.summary()["commonalities"]
        )

    def test_each_unit_of_an_assignment_counts(self):
        ann, bob = self.students()
        algebra = self.unit("Algebra")
        self.low(self.tag(self.assignment_out_of_100(), algebra, self.unit("Z")), ann)
        self.low(self.tag(self.assignment_out_of_100(), algebra), bob)
        self.low(self.assignment_out_of_100(), ann, bob)
        self.assertIn(self.SENTENCE.format("Algebra"), self.summary()["commonalities"])

    def test_work_in_no_unit_still_falls_back_to_its_title(self):
        ann, bob = self.students()
        assignment = self.assignment_out_of_100()
        self.low(assignment, ann, bob)
        self.low(self.assignment_out_of_100(), ann)
        self.assertIn(
            f"Several at-risk students are underperforming on {assignment.title!r}.",
            self.summary()["commonalities"],
        )

    def test_the_query_count_does_not_grow_with_the_units(self):
        """The same work, one Unit tag and then five."""
        ann, bob = self.students()
        work = [self.assignment_out_of_100() for _ in range(5)]
        for assignment in work:
            self.low(assignment, ann, bob)
        self.tag(work[0], self.unit("U0"))
        with CaptureQueriesContext(connection) as one:
            self.summary()
        for n in range(1, 5):
            self.tag(work[n], self.unit(f"U{n}"))
        with CaptureQueriesContext(connection) as five:
            self.summary()
        self.assertEqual(len(five), len(one))
