"""The course list and detail nest each assignment's tags while TAGS_ENABLED
is on. They are read in one query, not one per assignment (2026-12-13: 48
queries for 40 assignments)."""

from django.test import override_settings
from django.urls import reverse

from classrooms.tests_query_budget import QueryBudgetBase
from tags.models import TagType
from tags.services import get_or_create_tag, set_assignment_tags


@override_settings(TAGS_ENABLED=True)
class CourseAssignmentTagsBudget(QueryBudgetBase):
    def setUp(self):
        super().setUp()
        self.tags = [
            get_or_create_tag(self.teacher, kind, name)[0]
            for kind, name in (
                (TagType.UNIT, "Plants"),
                (TagType.UNIT, "Cells"),
                (TagType.SUBJECT, "Biology"),
            )
        ]

    def tagged_course(self, assignments):
        (course,) = self.build(
            courses=1, students_per_course=1, assignments_per_course=assignments
        )
        for assignment in course.assignments.all():
            set_assignment_tags(
                assignment, [tag.pk for tag in self.tags], teacher=self.teacher
            )
        return course

    def detail(self, course, user=None):
        return self.count_queries(reverse("course-detail", args=[course.pk]), user=user)

    def test_detail_is_flat_and_tags_are_unchanged(self):
        few, _ = self.detail(self.tagged_course(1))
        many, response = self.detail(self.tagged_course(12))
        self.assertEqual(many, few)
        rows = response.data["assignments"]
        self.assertEqual(len(rows), 12)
        for row in rows:
            # By type, then name: the order the assignment routes use.
            self.assertEqual(
                [(tag["tag_type"], tag["name"]) for tag in row["tags"]],
                [("SUBJECT", "Biology"), ("UNIT", "Cells"), ("UNIT", "Plants")],
            )

    def test_list_is_flat(self):
        url = reverse("course-list")
        self.tagged_course(1)
        few, _ = self.count_queries(url)
        self.tagged_course(12)
        many, response = self.count_queries(url)
        self.assertEqual(many, few)
        self.assertEqual(len(response.data["results"]), 2)

    def test_a_student_gets_no_tags_and_no_tag_query(self):
        course = self.tagged_course(2)
        student = course.enrollments.get().student
        on, response = self.detail(course, user=student)
        for row in response.data["assignments"]:
            self.assertNotIn("tags", row)
        with override_settings(TAGS_ENABLED=False):
            off, _ = self.detail(course, user=student)
        self.assertEqual(on, off)
