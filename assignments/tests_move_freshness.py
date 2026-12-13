"""Moving an assignment refreshes the cached lists of the course it left as
well as the one it joined (owner, 2026-12-13): the old course's students kept
seeing it until their cached list ran out."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from AutoGrader.tests_cache_matrix_support import FreshnessMatrixMixin, Read
from classrooms.models import School
from classrooms.tests_e2_fixtures import (
    enroll,
    make_assignment,
    make_course,
    make_student,
    make_teacher,
)


class MoveFreshness(FreshnessMatrixMixin, TransactionTestCase):
    """Real Redis and Postgres, through PATCH."""

    reset_sequences = True

    def setUp(self):
        cache.clear()
        self.teacher = make_teacher()
        self.old, self.new = make_course(self.teacher), make_course(self.teacher)
        self.old_student, self.new_student = make_student(), make_student()
        self.outside = make_student()
        enroll(self.old_student, self.old)
        enroll(self.new_student, self.new)
        enroll(self.outside, make_course(self.teacher))
        self.assignment = make_assignment(self.old)

    def edit(self, **body):
        client = APIClient()
        client.force_authenticate(self.teacher)
        response = client.patch(
            reverse("assignment-detail", args=[self.assignment.pk]), body, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content[:300])

    def test_both_courses_lists_are_refreshed(self):
        url = reverse("assignment-list")
        result = self.run_matrix(
            "move assignment",
            [
                Read("old student's list", self.old_student, url),
                Read("new student's list", self.new_student, url),
                Read("outside student's list", self.outside, url),
                Read("teacher's list", self.teacher, url),
                Read(
                    "old course",
                    self.teacher,
                    reverse("course-detail", args=[self.old.pk]),
                ),
                Read(
                    "new course",
                    self.teacher,
                    reverse("course-detail", args=[self.new.pk]),
                ),
            ],
            lambda: self.edit(course=str(self.new.pk)),
        )
        self.assert_no_stale(
            result,
            expect_changed=[
                "old student's list",
                "new student's list",
                "teacher's list",
                "old course",
                "new course",
            ],
        )

    def test_the_old_course_teacher_and_school_are_refreshed(self):
        """Django admin can move work to another teacher's course."""
        from AutoGrader.cache_generation import SCOPE_COURSE, SCOPE_SCHOOL, SCOPE_USER

        school = School.objects.create(name="Old School")
        old = make_course(make_teacher(school=school))
        enroll(self.old_student, old)
        assignment = make_assignment(old)
        assignment.course = self.new
        with patch("assignments.signals.bump_many") as bump:
            assignment.save()
        bumped = {scope for call in bump.call_args_list for scope in call.args[0]}
        self.assertLessEqual(
            {
                (SCOPE_COURSE, old.pk),
                (SCOPE_USER, old.teacher_id),
                (SCOPE_SCHOOL, school.pk),
                (SCOPE_USER, self.old_student.pk),
                (SCOPE_COURSE, self.new.pk),
                (SCOPE_USER, self.new_student.pk),
            },
            bumped,
        )

    def test_an_edit_that_moves_nothing_reads_no_other_course(self):
        with patch("assignments.signals.bump_assignment_course_scopes_bulk") as bulk:
            self.edit(title="Renamed")
        bulk.assert_not_called()
