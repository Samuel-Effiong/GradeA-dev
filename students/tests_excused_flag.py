"""Excused flag for the frontend (owner, 2026-12-23).

The teacher's page needs to know, per student and assignment, whether to
offer "Excuse" or "Remove excuse". Teachers get read-only `excused` and
`excused_at` on the submissions list and detail, and a paginated GET
assignments/{id}/excused lists every enrolled student (those who never
handed in included) with the same two fields. Students' replies do not
change.
"""

import uuid

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient, APITestCase

from classrooms import grade_categories
from classrooms.models import EnrollmentStatusType
from classrooms.tests_e2_fixtures import (
    categories_off,
    categories_on,
    enroll,
    grade,
    make_assignment,
    make_course,
    make_student,
    make_teacher,
    make_user,
)
from students.models import ExcusedWork
from users.models import UserTypes

EXCUSED_KEYS = ("excused", "excused_at")


def named(first=None, last=None):
    """A student with a name of their own: a course refuses two of the same
    name."""
    student = make_student()
    student.first_name = first or f"F{uuid.uuid4().hex[:6]}"
    student.last_name = last or f"L{uuid.uuid4().hex[:6]}"
    student.save()
    return student


def _results(response):
    data = response.data
    return data["results"] if isinstance(data, dict) and "results" in data else data


class _Base(APITestCase):
    def setUp(self):
        self.teacher = make_teacher()
        self.course = make_course(self.teacher)
        self.assignment = make_assignment(self.course)
        self.student = named()
        enroll(self.student, self.course)
        self.submission = grade(self.student, self.assignment, 80)
        self.client.force_authenticate(self.teacher)

    def excuse(self, student, assignment=None):
        return grade_categories.excuse_work(
            assignment or self.assignment, student, actor=self.teacher
        )[0]

    def unexcuse(self, student, assignment=None):
        grade_categories.remove_excuse(
            assignment or self.assignment, student, actor=self.teacher
        )

    def list_rows(self, client=None):
        response = (client or self.client).get(
            f"/api/v1/submissions?assignment={self.assignment.pk}"
        )
        self.assertEqual(response.status_code, 200)
        return _results(response)


@categories_on
class TeacherSubmissionListTest(_Base):
    def test_a_row_says_whether_its_student_is_excused(self):
        other = named()
        enroll(other, self.course)
        grade(other, self.assignment, 50)
        row = self.excuse(other)

        rows = {str(r["student"]): r for r in self.list_rows()}
        self.assertIs(rows[str(self.student.pk)]["excused"], False)
        self.assertIsNone(rows[str(self.student.pk)]["excused_at"])
        self.assertIs(rows[str(other.pk)]["excused"], True)
        self.assertIsNotNone(rows[str(other.pk)]["excused_at"])
        self.assertTrue(
            str(rows[str(other.pk)]["excused_at"]).startswith(
                row.excused_at.date().isoformat()
            )
        )

    def test_an_excuse_on_another_assignment_does_not_count(self):
        elsewhere = make_assignment(self.course)
        self.excuse(self.student, elsewhere)
        (row,) = self.list_rows()
        self.assertIs(row["excused"], False)

    def test_the_cached_list_follows_the_route(self):
        url = f"/api/v1/assignments/{self.assignment.pk}/excused"
        self.assertIs(self.list_rows()[0]["excused"], False)
        self.client.post(url, {"student": str(self.student.pk)})
        self.assertIs(self.list_rows()[0]["excused"], True)
        self.client.delete(f"{url}?student={self.student.pk}")
        self.assertIs(self.list_rows()[0]["excused"], False)

    def test_the_query_count_does_not_grow_with_the_rows(self):
        def count():
            cache.clear()  # the list is cached per teacher; count real queries
            with CaptureQueriesContext(connection) as ctx:
                self.list_rows()
            return len(ctx.captured_queries)

        one = count()
        for _ in range(4):
            student = named()
            enroll(student, self.course)
            grade(student, self.assignment, 70)
            self.excuse(student)
        self.assertEqual(count(), one)


@categories_on
class TeacherSubmissionDetailTest(_Base):
    def detail(self):
        response = self.client.get(f"/api/v1/submissions/{self.submission.pk}")
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_detail_follows_an_excuse_and_its_removal(self):
        self.assertIs(self.detail()["excused"], False)
        self.assertIsNone(self.detail()["excused_at"])
        self.excuse(self.student)
        first = self.detail()
        self.assertIs(first["excused"], True)
        self.assertIsNotNone(first["excused_at"])
        self.unexcuse(self.student)
        self.assertIs(self.detail()["excused"], False)

    def test_detail_through_the_route_is_not_stale(self):
        url = f"/api/v1/assignments/{self.assignment.pk}/excused"
        self.detail()
        self.client.post(url, {"student": str(self.student.pk)})
        self.assertIs(self.detail()["excused"], True)
        self.client.delete(f"{url}?student={self.student.pk}")
        self.assertIs(self.detail()["excused"], False)


@categories_on
class StudentRepliesUnchangedTest(_Base):
    def setUp(self):
        super().setUp()
        self.excuse(self.student)
        self.student_client = APIClient()
        self.student_client.force_authenticate(self.student)

    def test_the_students_list_has_no_excused_keys(self):
        (row,) = self.list_rows(self.student_client)
        for key in EXCUSED_KEYS:
            self.assertNotIn(key, row)

    def test_the_students_detail_has_no_excused_keys(self):
        response = self.student_client.get(f"/api/v1/submissions/{self.submission.pk}")
        self.assertEqual(response.status_code, 200)
        for key in EXCUSED_KEYS:
            self.assertNotIn(key, response.data)


@categories_on
class EnrolledStudentsListTest(_Base):
    """GET assignments/{id}/excused: every enrolled student, handed in or
    not, ordered by name then id."""

    def setUp(self):
        super().setUp()
        self.url = f"/api/v1/assignments/{self.assignment.pk}/excused"
        self.student.first_name, self.student.last_name = "Bea", "Stone"
        self.student.save()
        self.absent = named("Ada", "Lane")
        enroll(self.absent, self.course)

    def get(self, client=None, query=""):
        return (client or self.client).get(f"{self.url}{query}")

    def test_lists_non_submitters_with_their_excuse(self):
        row = self.excuse(self.absent)
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        first, second = _results(response)
        self.assertEqual(first["student_id"], str(self.absent.pk))
        self.assertEqual(first["student_name"], "Ada Lane")
        self.assertIs(first["has_submission"], False)
        self.assertIsNone(first["submission_id"])
        self.assertIs(first["excused"], True)
        self.assertTrue(
            str(first["excused_at"]).startswith(row.excused_at.date().isoformat())
        )
        self.assertEqual(second["student_id"], str(self.student.pk))
        self.assertIs(second["has_submission"], True)
        self.assertEqual(second["submission_id"], str(self.submission.pk))
        self.assertIs(second["excused"], False)
        self.assertIsNone(second["excused_at"])

    def test_ordered_by_first_then_last_name(self):
        named_ab = named("Ada", "Bell")
        enroll(named_ab, self.course)
        zed = named("Zed", "Akers")
        enroll(zed, self.course)
        ids = [r["student_id"] for r in _results(self.get())]
        self.assertEqual(
            ids,
            [str(named_ab.pk), str(self.absent.pk), str(self.student.pk), str(zed.pk)],
        )

    def test_withdrawn_and_other_courses_are_left_out(self):
        gone = named()
        enroll(gone, self.course, status=EnrollmentStatusType.WITHDRAWN)
        enroll(named(), make_course(self.teacher))
        ids = {r["student_id"] for r in _results(self.get())}
        self.assertEqual(ids, {str(self.student.pk), str(self.absent.pk)})

    def test_it_is_paginated(self):
        response = self.get(query="?page_size=1")
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(len(_results(response)), 1)
        self.assertIsNotNone(response.data["next"])

    def test_the_query_count_does_not_grow_with_the_class(self):
        def count():
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.get().status_code, 200)
            return len(ctx.captured_queries)

        before = count()
        for n in range(5):
            student = named()
            enroll(student, self.course)
            if n % 2:
                grade(student, self.assignment, 60)
            if n % 3:
                self.excuse(student)
        self.assertEqual(count(), before)

    def test_another_teachers_assignment_is_not_found(self):
        other = make_assignment(make_course(make_teacher()))
        response = self.client.get(f"/api/v1/assignments/{other.pk}/excused")
        self.assertEqual(response.status_code, 404)

    def test_an_unknown_assignment_is_not_found(self):
        response = self.client.get(f"/api/v1/assignments/{uuid.uuid4()}/excused")
        self.assertEqual(response.status_code, 404)

    def test_a_student_is_refused_as_on_post(self):
        student_client = APIClient()
        student_client.force_authenticate(self.student)
        got = self.get(student_client).status_code
        posted = student_client.post(
            self.url, {"student": str(self.student.pk)}
        ).status_code
        self.assertEqual(got, posted)
        self.assertIn(got, (403, 404))

    def test_a_super_admin_is_refused_as_on_post(self):
        admin = make_user(UserTypes.SUPER_ADMIN)
        admin.is_superuser = admin.is_staff = True
        admin.save()
        admin_client = APIClient()
        admin_client.force_authenticate(admin)
        got = self.get(admin_client).status_code
        posted = admin_client.post(
            self.url, {"student": str(self.student.pk)}
        ).status_code
        self.assertEqual(got, posted)
        self.assertEqual(got, 403)  # as POST: IsTeacher refuses first
        self.assertFalse(ExcusedWork.objects.exists())

    def test_anonymous_is_refused(self):
        self.assertIn(self.get(APIClient()).status_code, (401, 403))


@categories_off
class EnrolledStudentsDarkTest(_Base):
    def test_get_answers_as_an_unknown_url_while_dark(self):
        url = f"/api/v1/assignments/{self.assignment.pk}/excused"
        for client in (self.client, APIClient()):
            self.assertEqual(client.get(url).status_code, 404)
