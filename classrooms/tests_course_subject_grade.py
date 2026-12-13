"""A course's subject and grade level (owner GO 2026-12-13; plan
team/PLAN_COURSE_SUBJECT_2026-12-13.md, revision 2): the fields and the API.

* `subject_tag_id` (write), `subject` (read: {id, name} or null) and
  `grade_level` (both ways) on the teacher's course routes. Both optional.
* Only the course teacher's own SUBJECT tag can be picked. Every other id
  gets one answer, so it reveals nothing.
* Students never get any of them. With TAGS_ENABLED off the subject fields
  are absent and ignored; the grade still works.
"""

import importlib
import uuid
from unittest.mock import patch

from django.contrib import admin
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import path
from drf_spectacular import extensions
from drf_spectacular.generators import SchemaGenerator
from rest_framework.generics import RetrieveUpdateAPIView

from classrooms.models import Course, Session
from classrooms.serializers import CourseSerializer
from lessons.models import GradeLevel
from lessons.tests_s6_department import _DeptWorld
from tags._c1_test_fixtures import World, client_for, data, fire, flag_off, flag_on
from tags.models import OwnerType, Tag, TagType

services = importlib.import_module("tags.services")
lesson_service = importlib.import_module("lessons.service")
lesson_models = importlib.import_module("lessons.models")

NEW_FIELDS = {"subject", "subject_tag_id", "grade_level"}


def subject(teacher, name="Biology"):
    return services.get_or_create_tag(teacher, TagType.SUBJECT, name)[0]


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.w = World().build()
        self.teacher = self.w.teacher
        self.course = self.w.course_a
        self.client_t = client_for(self.teacher)
        self.path = f"course/{self.course.pk}"

    def patch(self, **body):
        return fire(self.client_t, "patch", self.path, body)

    def get(self):
        return data(fire(self.client_t, "get", self.path))


@flag_on
class CourseSubjectTests(_Base):
    def test_a_new_course_can_be_given_both(self):
        tag = subject(self.teacher)
        response = fire(
            self.client_t,
            "post",
            "course",
            {
                "name": "Period 1",
                "session": str(Session.objects.get(courses=self.course).pk),
                "subject_tag_id": str(tag.pk),
                "grade_level": "5",
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = data(response)
        self.assertEqual(body["subject"], {"id": str(tag.pk), "name": "Biology"})
        self.assertEqual(body["grade_level"], "5")
        self.assertNotIn("subject_tag_id", body)
        row = Course.objects.get(pk=body["id"])
        self.assertEqual((row.subject_tag_id, row.grade_level), (tag.pk, "5"))

    def test_an_existing_course_starts_with_both_empty(self):
        body = self.get()
        self.assertIsNone(body["subject"])
        self.assertIsNone(body["grade_level"])

    def test_both_can_be_changed_and_cleared(self):
        first, second = subject(self.teacher), subject(self.teacher, "Chemistry")
        for tag in (first, second):
            response = self.patch(subject_tag_id=str(tag.pk))
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(data(response)["subject"]["name"], tag.name)
            self.assertEqual(self.get()["subject"]["name"], tag.name)
        self.assertEqual(
            data(self.patch(grade_level="HIGHER_ED"))["subject"]["id"], str(second.pk)
        )  # left out: unchanged
        self.assertEqual(self.get()["grade_level"], "HIGHER_ED")
        body = data(self.patch(subject_tag_id=None, grade_level=None))
        self.assertIsNone(body["subject"])
        self.assertIsNone(body["grade_level"])
        self.course.refresh_from_db()
        self.assertIsNone(self.course.subject_tag_id)
        self.assertIsNone(self.course.grade_level)

    def test_the_list_carries_them_and_stays_flat(self):
        self.patch(subject_tag_id=str(subject(self.teacher).pk), grade_level="K")

        def listed():
            cache.clear()
            with CaptureQueriesContext(connection) as captured:
                rows = data(fire(self.client_t, "get", "course"))["results"]
            return len(captured), rows

        small, rows = listed()
        self.assertEqual(rows[0]["subject"]["name"], "Biology")
        self.assertEqual(rows[0]["grade_level"], "K")
        for n in range(3):
            course = self.w.course(self.teacher, "More")
            course.subject_tag = subject(self.teacher, f"Subject {n}")
            course.save()
        large, rows = listed()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row["subject"] for row in rows))
        self.assertLessEqual(large, small)

    def test_a_tag_deleted_after_validation_is_refused_not_a_500(self):
        tag = subject(self.teacher)
        real = services.lock_course_subject

        def deleted_first(teacher, tag_id):
            Tag.objects.filter(pk=tag_id).delete()
            return real(teacher, tag_id)

        with patch("tags.services.lock_course_subject", deleted_first):
            response = self.patch(subject_tag_id=str(tag.pk), description="New")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("subject_tag_id", response.json()["error"]["field_errors"])
        self.course.refresh_from_db()
        self.assertEqual(self.course.description, "")

    def test_another_edit_does_not_write_back_a_subject_that_just_changed(self):
        # The edit saves the whole row it loaded; the tag is deleted (or
        # merged away) between its load and its save.
        tag, kept = subject(self.teacher), subject(self.teacher, "Life science")
        for left, change in (
            (kept.pk, lambda: services.merge_tags(tag, kept, 0)),
            (None, lambda: services.delete_tag(kept, 0)),
        ):
            Course.objects.filter(pk=self.course.pk).update(
                subject_tag=tag if left else kept
            )

            def then(serializer, attrs, change=change, left=left):
                change()
                # What the merge does to the courses (slice 2).
                Course.objects.filter(pk=self.course.pk).update(subject_tag=left)
                return attrs

            with patch("classrooms.serializers.CourseSerializer.validate", then):
                response = self.patch(description=f"left {left}")
            self.assertEqual(response.status_code, 200, response.content)
            self.course.refresh_from_db()
            self.assertEqual(self.course.subject_tag_id, left)
            shown = data(response)["subject"]
            self.assertEqual(shown and shown["id"], left and str(left))

    def test_a_course_deleted_during_an_edit_is_the_usual_404(self):
        missing = fire(self.client_t, "patch", f"course/{uuid.uuid4()}", {"name": "X"})
        self.assertEqual(missing.status_code, 404)

        def deleted(serializer, attrs):
            Course.objects.filter(pk=self.course.pk).delete()
            return attrs

        for body in ({"description": "New"}, {"subject_tag_id": None}):
            with self.subTest(body=body):
                with patch("classrooms.serializers.CourseSerializer.validate", deleted):
                    response = self.patch(**body)
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.json(), missing.json())
                self.assertFalse(Course.objects.filter(pk=self.course.pk).exists())
                self.course.save()

    def test_the_subject_is_hidden_once_the_tag_is_not_the_teachers(self):
        # Only Django admin can change a course's teacher.
        self.course.subject_tag = subject(self.w.other_teacher)
        self.course.save()
        self.assertIsNone(self.get()["subject"])

    def test_admin_shows_the_subject_read_only(self):
        self.assertIn(
            "subject_tag", admin.site._registry[Course].readonly_fields  # noqa: SLF001
        )


@override_settings(TAGS_ENABLED=True, LESSONS_ENABLED=True, DEPARTMENTS_ENABLED=True)
class RefusedTagsTests(_DeptWorld):
    def test_every_other_id_gets_the_same_400(self):
        course = World().course(self.editor)
        lesson = lesson_service.create_lesson(
            self.editor,
            title="Cells",
            content={"type": "doc", "content": []},
            source=lesson_models.LessonSource.UPLOAD,
        )
        refused = {
            "unknown": uuid.uuid4(),
            "another teacher's": subject(self.editor2).pk,
            "unit": services.get_or_create_tag(self.editor, TagType.UNIT, "U")[0].pk,
            "lesson": services.get_or_create_lesson_tag(
                self.editor, self.editor, lesson.pk
            )[0].pk,
            "department": services.get_or_create_department_tag(
                self.admin, self.dept, TagType.SUBJECT, "Maths"
            )[0].pk,
        }
        client = client_for(self.editor)
        answers = {}
        for kind, pk in refused.items():
            response = fire(
                client, "patch", f"course/{course.pk}", {"subject_tag_id": str(pk)}
            )
            self.assertEqual(response.status_code, 400, (kind, response.content))
            text = str(response.json()["error"]["field_errors"]["subject_tag_id"])
            answers[kind] = text.replace(str(pk), "<id>")
        self.assertEqual(len(set(answers.values())), 1, answers)
        self.assertIn("object does not exist", answers["unknown"])
        course.refresh_from_db()
        self.assertIsNone(course.subject_tag_id)


class GradeLevelTests(_Base):
    def test_every_grade_is_accepted(self):
        for value in GradeLevel.values:
            with self.subTest(value=value):
                self.assertEqual(
                    data(self.patch(grade_level=value))["grade_level"], value
                )

    def test_a_wrong_or_blank_grade_is_refused(self):
        for value in ("13", "", "Grade 5"):
            with self.subTest(value=value):
                response = self.patch(grade_level=value)
                self.assertEqual(response.status_code, 400)
                self.assertIn("grade_level", response.json()["error"]["field_errors"])


@flag_off
class FlagOffTests(_Base):
    def test_the_subject_is_absent_and_ignored_and_the_grade_works(self):
        tag = Tag.objects.create(
            tag_type=TagType.SUBJECT,
            name="Biology",
            normalized_name="biology",
            owner_type=OwnerType.TEACHER,
            teacher=self.teacher,
        )
        response = self.patch(subject_tag_id=str(tag.pk), grade_level="5")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("subject", data(response))
        self.assertEqual(data(response)["grade_level"], "5")
        self.course.refresh_from_db()
        self.assertIsNone(self.course.subject_tag_id)
        self.assertNotIn("subject", self.get())


@flag_on
class StudentTests(_Base):
    def test_a_student_never_gets_the_fields(self):
        self.patch(subject_tag_id=str(subject(self.teacher).pk), grade_level="5")
        student = client_for(self.w.student)
        detail = data(fire(student, "get", self.path))
        rows = data(fire(student, "get", "course"))["results"]
        mine = data(fire(student, "get", "course/my-courses"))
        self.assertEqual((len(rows), len(mine)), (1, 1))
        for payload in (detail, rows[0], mine[0]):
            self.assertEqual(NEW_FIELDS.intersection(payload), set())


class MigrationTests(TestCase):
    def test_0021_is_additive_behind_the_lock_timeout(self):
        migration = importlib.import_module(
            "classrooms.migrations.0021_course_subject_grade"
        ).Migration
        first, *rest, last = migration.operations
        timeout = "SET LOCAL lock_timeout = '5s'"
        self.assertEqual(first.sql, timeout)
        # A rollback runs backwards, so its timeout is the last operation's.
        self.assertEqual((last.sql, last.reverse_sql), ("", timeout))
        self.assertEqual(
            [(type(op).__name__, op.name) for op in rest],
            [("AddField", "grade_level"), ("AddField", "subject_tag")],
        )
        self.assertTrue(all(op.field.null for op in rest))


class _CourseDocs(RetrieveUpdateAPIView):
    queryset = Course.objects.all()
    serializer_class = CourseSerializer


@flag_on
class SwaggerTests(TestCase):
    """The docs name the fields, what they take and how to clear them."""

    def test_the_course_fields_are_documented(self):
        registered = {
            ext
            for base in (
                extensions.OpenApiAuthenticationExtension,
                extensions.OpenApiSerializerExtension,
                extensions.OpenApiSerializerFieldExtension,
                extensions.OpenApiViewExtension,
                extensions.OpenApiFilterExtension,
            )
            for ext in base._registry
        }
        saved = {ext: ext.__dict__.get("target_class") for ext in registered}
        try:
            # One route of its own: the app's own views hold serializers made
            # when they were imported, with whatever the flag was then.
            schema = SchemaGenerator(
                patterns=[path("course/<uuid:pk>", _CourseDocs.as_view())]
            ).get_schema(request=None, public=True)
        finally:
            for ext, target in saved.items():
                ext.target_class = target
        components = schema["components"]["schemas"]
        body = components["CourseRequest"]
        reply = components["Course"]["properties"]
        for name in ("subject_tag_id", "grade_level"):
            field = body["properties"][name]
            self.assertIn("null clears it", field["description"])
            self.assertTrue(field["nullable"], name)
            self.assertNotIn(name, body["required"])
        self.assertNotIn("subject", body["properties"])
        self.assertNotIn("subject_tag_id", reply)
        self.assertTrue(reply["subject"]["nullable"])
        self.assertIn("GradeLevelEnum", str(reply["grade_level"]))
        self.assertEqual(set(components["CourseSubject"]["properties"]), {"id", "name"})
