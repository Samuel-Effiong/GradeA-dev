"""D/F2 requirements-check gaps (SM, 2026-12-01).

BE-D-08 / BE-F-06: the lesson list, detail and search rows carry an exact
key set (nothing about an owner or their courses can slip in), and after a
second editor saves a department lesson the API shows their name and time.
BE-G-07: a licensed teacher in no department, with departments on, gets 200
and an empty list from the lesson list and search, and nothing from
retrieval. Department lessons are dark while LESSONS_ENABLED is off, even
with DEPARTMENTS_ENABLED on.
"""

import importlib

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from tags._c1_test_fixtures import data

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")
retrieval = importlib.import_module("lessons.retrieval")

all_on = override_settings(
    LESSONS_ENABLED=True, DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True
)

ROW = {
    "id",
    "title",
    "status",
    "source",
    "grade_level",
    "owner_type",
    "version",
    "created_by_name",
    "last_edited_by_name",
    "last_edited_at",
    "created_at",
}
DETAIL = ROW | {"content", "tags"}
SEARCH_ROW = ROW | {"department_id", "department_name", "excerpt"}


def doc(text="Halves and quarters."):
    return {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


def client(user):
    api = APIClient(raise_request_exception=False)
    api.force_authenticate(user)
    return api


def rows_of(response):
    body = data(response)
    return body["results"] if isinstance(body, dict) else body


class _World(TestCase):
    def setUp(self):
        self.school, self.admin, _, staff = make_school_with_license(teachers=3)
        self.editor, self.editor2, self.loner = staff
        self.dept = make_department(self.school, "Maths")
        add_member(self.dept, self.editor)
        add_member(self.dept, self.editor2)

    def make(self, owner=None, actor=None, title="Fractions"):
        actor = actor or self.editor
        lesson = service.create_lesson(
            actor, title=title, content=doc(), source="UPLOAD", owner=owner
        )
        return service.update_lesson(
            lesson, actor, expected_version=1, status="PUBLISHED"
        )


@all_on
class ExactFieldTests(_World):  # BE-D-08, BE-F-06
    def test_list_detail_and_search_rows_have_exact_fields(self):
        lesson = self.make()
        api = client(self.editor)
        listed = rows_of(api.get(reverse("lesson-list")))
        self.assertEqual([r["id"] for r in listed], [str(lesson.pk)])
        self.assertEqual(set(listed[0]), ROW)
        detail = api.get(reverse("lesson-detail", kwargs={"pk": lesson.pk}))
        self.assertEqual(detail.status_code, 200, detail.content[:300])
        self.assertEqual(set(data(detail)), DETAIL)
        found = api.get(reverse("lesson-search"), {"q": "fractions"})
        self.assertEqual(found.status_code, 200, found.content[:300])
        (row,) = rows_of(found)
        self.assertEqual(set(row), SEARCH_ROW)

    def test_department_list_rows_have_exact_fields(self):
        self.make(owner=self.dept)
        url = reverse("department-lesson-list", kwargs={"department_id": self.dept.pk})
        (row,) = rows_of(client(self.editor).get(url))
        self.assertEqual(set(row), ROW)

    def test_a_second_editors_save_shows_their_name_and_time(self):
        lesson = self.make(owner=self.dept)
        url = reverse("lesson-detail", kwargs={"pk": lesson.pk})
        saved = client(self.editor2).patch(
            url, {"title": "Halves"}, format="json", HTTP_IF_MATCH='"2"'
        )
        self.assertEqual(saved.status_code, 200, saved.content[:300])
        stored = models.Lesson.objects.get(pk=lesson.pk)
        self.assertGreater(stored.last_edited_at, lesson.last_edited_at)
        name = service._name(self.editor2)
        # Read back by the first editor: detail, department list and search.
        api = client(self.editor)
        detail = data(api.get(url))
        list_url = reverse(
            "department-lesson-list", kwargs={"department_id": self.dept.pk}
        )
        (listed,) = rows_of(api.get(list_url))
        (searched,) = rows_of(api.get(reverse("lesson-search"), {"q": "halves"}))
        for label, body in (
            ("save", data(saved)),
            ("detail", detail),
            ("list", listed),
            ("search", searched),
        ):
            with self.subTest(response=label):
                self.assertEqual(body["last_edited_by_name"], name)
                self.assertEqual(
                    parse_datetime(body["last_edited_at"]), stored.last_edited_at
                )
                self.assertEqual(body["created_by_name"], service._name(self.editor))


@all_on
class NoDepartmentTests(_World):  # BE-G-07
    def test_a_teacher_in_no_department_gets_empty_lists(self):
        self.make(owner=self.dept)  # a department lesson exists in their school
        api = client(self.loner)
        for name, params in (
            ("lesson-list", {}),
            ("lesson-search", {"q": "fractions"}),
        ):
            with self.subTest(route=name):
                response = api.get(reverse(name), params)
                self.assertEqual(response.status_code, 200, response.content[:300])
                self.assertEqual(rows_of(response), [])
        self.assertEqual(
            retrieval.retrieve(retrieval.TeacherScope(self.loner), "fractions"), []
        )
        self.assertEqual(
            retrieval.retrieve(retrieval.DepartmentScope(self.loner, self.dept)), []
        )


@override_settings(LESSONS_ENABLED=False, DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True)
class LessonsOffTests(_World):
    def test_department_lessons_are_dark_with_lessons_off(self):
        with override_settings(LESSONS_ENABLED=True):
            lesson = self.make(owner=self.dept)
        kwargs = {"department_id": self.dept.pk}
        for user, url in (
            (self.editor, reverse("department-lesson-list", kwargs=kwargs)),
            (self.editor, reverse("department-lesson-upload", kwargs=kwargs)),
            (self.editor, reverse("lesson-detail", kwargs={"pk": lesson.pk})),
            (self.admin, reverse("admin-department-lesson-list", kwargs=kwargs)),
            (
                self.admin,
                reverse(
                    "admin-department-lesson-detail",
                    kwargs={**kwargs, "pk": lesson.pk},
                ),
            ),
            (self.admin, reverse("admin-department-lesson-generate", kwargs=kwargs)),
        ):
            with self.subTest(url=url):
                unknown = client(user).get("/api/no-such-route-df2")
                response = client(user).get(url)
                self.assertEqual(response.status_code, 404, response.content[:300])
                self.assertEqual(response.content, unknown.content)
