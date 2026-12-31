"""D/F2 S1: the lesson core (personal lessons).

BE-D-01 a lesson belongs to a teacher (or, from S6, a department), never to a
session or course. BE-D-02 one stored entity for both creation paths (the
paths themselves are S2 upload and S4 AI; here through the service).
BE-D-04 Subject and Unit tags. BE-D-06 copy: deep, zero-credit, no reference
to the source. BE-D-07 draft and published. BE-D-08 last edited by and at,
written in the same statement as the content. NFR-REL-08 / Q9 A: a save is
a conditional write on `version` (If-Match); a stale save is refused with
W6, a save without If-Match with W7. Q18 limits. P0 rows 1, 2, 8, 16.
"""

import datetime
import importlib
import json
import threading
import uuid

from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from audit.models import AuditEvent
from billing import zero_credit
from billing.testing.zero_credit import assert_operation_is_zero_credit
from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from tags._c1_test_fixtures import World, data, envelope
from tags.models import TagType

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")
access = importlib.import_module("lessons.access")
tag_services = importlib.import_module("tags.services")

NOT_FOUND = "We couldn't find that item. It may have been deleted."
flags_on = override_settings(LESSONS_ENABLED=True, TAGS_ENABLED=True)


def doc(*paragraphs):
    """A ProseMirror document with one paragraph per string."""
    return {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}]}
            for text in paragraphs
        ],
    }


class _LessonWorld(TestCase):
    def setUp(self):
        self.w = World().build()
        self.teacher, self.other = self.w.teacher, self.w.other_teacher

    def make(self, title="Fractions", teacher=None, **extra):
        return service.create_lesson(
            teacher or self.teacher,
            title=title,
            content=extra.pop("content", doc("Halves and quarters.")),
            source=extra.pop("source", models.LessonSource.UPLOAD),
            **extra,
        )

    def tag(self, name, tag_type=TagType.UNIT, teacher=None):
        return tag_services.get_or_create_tag(teacher or self.teacher, tag_type, name)[
            0
        ]


class SchemaTests(TestCase):
    def test_a_lesson_has_no_session_and_no_course(self):  # BE-D-01
        names = {field.name for field in models.Lesson._meta.get_fields()}
        self.assertFalse(names & {"session", "course", "session_id", "course_id"})

    def test_the_owner_check_allows_exactly_one_owner(self):
        w = World().build()
        for fields in (
            {"owner_type": "TEACHER"},
            {"owner_type": "DEPARTMENT", "teacher": w.teacher},
            {"owner_type": "DEPARTMENT"},
        ):
            with self.subTest(fields=sorted(fields)):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    models.Lesson.objects.create(
                        title="X", content={"type": "doc"}, source="UPLOAD", **fields
                    )


class CreateTests(_LessonWorld):
    def test_both_paths_make_the_same_entity_in_draft(self):  # BE-D-02, BE-D-07
        up = self.make(source=models.LessonSource.UPLOAD)
        ai = self.make(source=models.LessonSource.AI_GENERATED, grade_level="5")
        for lesson in (up, ai):
            self.assertIsInstance(lesson, models.Lesson)
            self.assertEqual(lesson.status, models.LessonStatus.DRAFT)
            self.assertEqual(lesson.version, 1)
            self.assertEqual(lesson.owner_type, "TEACHER")
            self.assertEqual(lesson.teacher_id, self.teacher.pk)
        self.assertEqual(ai.grade_level, "5")

    def test_text_and_attribution_are_derived(self):  # BE-D-08
        lesson = self.make(content=doc("Halves.", "Quarters."))
        self.assertIn("Halves.", lesson.content_text)
        self.assertIn("Quarters.", lesson.content_text)
        name = f"{self.teacher.first_name} {self.teacher.last_name}"
        self.assertEqual(
            (lesson.created_by_id, lesson.created_by_name), (self.teacher.pk, name)
        )
        self.assertEqual(
            (lesson.last_edited_by_id, lesson.last_edited_by_name),
            (self.teacher.pk, name),
        )
        self.assertIsNotNone(lesson.last_edited_at)

    def test_create_with_tags_and_one_event(self):  # BE-D-04, FR-A-01
        unit = self.tag("Fractions")
        lesson = self.make(tag_ids=[unit.pk])
        self.assertEqual(list(lesson.tags()), [unit])
        (event,) = AuditEvent.objects.filter(action="LESSON_CREATE")
        self.assertEqual(
            (event.target_type, str(event.target_id), str(event.actor_id)),
            ("Lesson", str(lesson.pk), str(self.teacher.pk)),
        )
        self.assertNotIn("Fractions", str(event.metadata))
        self.assertNotIn("Halves", str(event.metadata))

    def test_another_teachers_tag_is_not_found_and_nothing_is_made(self):
        theirs = self.tag("Fractions", teacher=self.other)
        with self.assertRaises(tag_services.Http404):
            self.make(tag_ids=[theirs.pk])
        self.assertFalse(models.Lesson.objects.exists())

    def test_limits(self):  # Q18
        with self.assertRaises(service.CodedError) as caught:
            self.make(content=doc("x" * (service.MAX_CONTENT_TEXT_BYTES + 1)))
        self.assertEqual(caught.exception.reason_code, "LESSON_TOO_LARGE")
        with override_settings(LESSONS_PER_OWNER_LIMIT=2):
            self.make("One")
            self.make("Two")
            with self.assertRaises(service.CodedError) as caught:
                self.make("Three")
        self.assertEqual(caught.exception.reason_code, "LESSON_LIMIT_REACHED")
        self.assertEqual(caught.exception.params, {"limit": 2})
        ids = [self.tag(f"T{n}").pk for n in range(51)]
        with self.assertRaises(service.CodedError) as caught:
            self.make(tag_ids=ids)
        self.assertEqual(caught.exception.reason_code, "LESSON_TOO_MANY_TAGS")

    def test_content_must_be_a_document(self):
        for bad in ([], {"type": "paragraph"}, "text", None):
            with self.subTest(bad=bad):
                with self.assertRaises(service.ValidationError):
                    self.make(content=bad)


class UpdateTests(_LessonWorld):
    def test_a_save_bumps_the_version_and_the_attribution(self):
        lesson = self.make()
        saved = service.update_lesson(
            lesson,
            self.teacher,
            expected_version=1,
            title="Halves",
            content=doc("New."),
            status=models.LessonStatus.PUBLISHED,
        )
        self.assertEqual(saved.version, 2)
        self.assertEqual(saved.title, "Halves")
        self.assertEqual(saved.status, models.LessonStatus.PUBLISHED)
        self.assertIn("New.", saved.content_text)
        self.assertGreaterEqual(saved.last_edited_at, lesson.last_edited_at)
        event = AuditEvent.objects.get(action="LESSON_UPDATE")
        self.assertEqual(event.metadata["version"], 2)
        self.assertEqual(
            sorted(event.metadata["fields"]), ["content", "status", "title"]
        )

    def test_a_stale_save_is_refused_with_who_and_when(self):  # Q9 A, W6
        lesson = self.make()
        service.update_lesson(lesson, self.teacher, expected_version=1, title="A")
        with self.assertRaises(service.CodedError) as caught:
            service.update_lesson(lesson, self.teacher, expected_version=1, title="B")
        error = caught.exception
        self.assertEqual(error.reason_code, "LESSON_EDIT_CONFLICT")
        self.assertEqual(error.params["name"], lesson.last_edited_by_name)
        self.assertEqual(error.params["version"], 2)
        self.assertIn("time", error.params)
        lesson.refresh_from_db()
        self.assertEqual((lesson.title, lesson.version), ("A", 2))

    def test_w6_shows_the_time_in_utc(self):  # owner answer B, 2026-11-30
        lagos = datetime.timezone(datetime.timedelta(hours=1))
        when = datetime.datetime(2026, 11, 30, 16, 5, tzinfo=lagos)
        self.assertEqual(service.edit_time_display(when), "3:05 PM UTC on Nov 30, 2026")
        lesson = self.make()
        service.update_lesson(lesson, self.teacher, expected_version=1, title="A")
        models.Lesson.objects.filter(pk=lesson.pk).update(last_edited_at=when)
        with self.assertRaises(service.CodedError) as caught:
            service.update_lesson(lesson, self.teacher, expected_version=1, title="B")
        error = caught.exception
        # ISO 8601 in params (the same instant; the database answers in UTC).
        self.assertEqual(datetime.datetime.fromisoformat(error.params["time"]), when)
        name = lesson.last_edited_by_name
        self.assertEqual(
            str(error),
            f"{name} saved a newer version of this lesson at 3:05 PM UTC on "
            "Nov 30, 2026. Reload to see their changes, or save yours as a new "
            "lesson.",
        )

    def test_tags_are_replaced_as_a_set(self):
        a, b = self.tag("A"), self.tag("B", TagType.SUBJECT)
        lesson = self.make(tag_ids=[a.pk])
        service.update_lesson(lesson, self.teacher, expected_version=1, tag_ids=[b.pk])
        self.assertEqual(list(lesson.tags()), [b])


class TagRegistryTests(_LessonWorld):
    """Lesson links are a registered link kind: impact, merge and delete of
    a tag cover lessons with no other change (C2)."""

    def test_impact_merge_and_delete_cover_lessons(self):
        old, kept = self.tag("Cell"), self.tag("Cells")
        both = self.make("Both", tag_ids=[old.pk, kept.pk])
        only = self.make("Only", tag_ids=[old.pk])
        self.assertEqual(tag_services.tag_impact(old), 2)
        tag_services.merge_tags(old, kept, expected_count=2, actor=self.teacher)
        self.assertEqual(list(both.tags()), [kept])
        self.assertEqual(list(only.tags()), [kept])
        tag_services.delete_tag(kept, expected_count=2)
        self.assertTrue(
            models.Lesson.objects.filter(pk__in=[both.pk, only.pk]).count() == 2
        )
        self.assertEqual(list(both.tags()), [])

    def test_the_tag_list_counts_lessons(self):
        unit = self.tag("Fractions")
        self.make(tag_ids=[unit.pk])
        row = tag_services.with_usage_count(
            tag_services.Tag.objects.filter(pk=unit.pk)
        ).get()
        self.assertEqual(row.usage_count, 1)


class CopyDeleteTests(_LessonWorld):
    def test_a_copy_is_deep_independent_and_a_draft(self):  # BE-D-06, W14, Q10 A
        unit = self.tag("Fractions")
        source = self.make(tag_ids=[unit.pk])
        service.update_lesson(
            source,
            self.teacher,
            expected_version=1,
            status=models.LessonStatus.PUBLISHED,
        )
        copy = service.copy_lesson(source, self.teacher)
        self.assertNotEqual(copy.pk, source.pk)
        self.assertEqual(copy.title, "Fractions (copy)")
        self.assertEqual((copy.status, copy.version), (models.LessonStatus.DRAFT, 1))
        self.assertEqual(copy.content, source.content)
        self.assertEqual(list(copy.tags()), [unit])
        values = {
            f.attname: getattr(copy, f.attname)
            for f in models.Lesson._meta.concrete_fields
        }
        self.assertNotIn(source.pk, values.values())
        service.update_lesson(
            copy, self.teacher, expected_version=1, content=doc("Changed.")
        )
        source.refresh_from_db()
        self.assertNotIn("Changed.", source.content_text)
        event = AuditEvent.objects.get(action="LESSON_COPY")
        self.assertEqual(event.metadata["source_lesson_id"], str(source.pk))

    def test_delete_removes_the_lesson_and_its_links_not_the_tags(self):
        unit = self.tag("Fractions")
        lesson = self.make(tag_ids=[unit.pk])
        service.delete_lesson(lesson, self.teacher)
        self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())
        self.assertTrue(tag_services.Tag.objects.filter(pk=unit.pk).exists())
        self.assertTrue(AuditEvent.objects.filter(action="LESSON_DELETE").exists())

    def test_a_teacher_delete_takes_their_lessons(self):
        self.make()
        self.teacher.delete()
        self.assertFalse(models.Lesson.objects.exists())


class ZeroCreditTests(_LessonWorld):
    OPERATIONS = ("lesson.create", "lesson.edit", "lesson.copy", "lesson.delete")

    def test_every_operation_is_registered(self):
        for name in self.OPERATIONS:
            self.assertIn(name, zero_credit.ZERO_CREDIT_OPERATIONS)

    def test_each_is_zero_credit(self):
        assert_operation_is_zero_credit(self, "lesson.create", lambda: self.make())
        lesson = self.make("Other")
        assert_operation_is_zero_credit(
            self,
            "lesson.edit",
            lambda: service.update_lesson(
                lesson, self.teacher, expected_version=1, title="B"
            ),
        )
        assert_operation_is_zero_credit(
            self, "lesson.copy", lambda: service.copy_lesson(lesson, self.teacher)
        )
        assert_operation_is_zero_credit(
            self, "lesson.delete", lambda: service.delete_lesson(lesson, self.teacher)
        )


class AccessTests(_LessonWorld):
    def test_readable_lesson_is_the_owners_only(self):  # P0 rows 1, 2
        lesson = self.make()
        self.assertEqual(access.readable_lesson(self.teacher, lesson.pk).pk, lesson.pk)
        school, admin, _, (one, two) = make_school_with_license(teachers=2)
        dept = make_department(school)
        add_member(dept, one)
        add_member(dept, two)
        colleague_lesson = self.make(teacher=one)
        for user, lesson_id in (
            (self.other, lesson.pk),
            (two, colleague_lesson.pk),  # a department colleague's own lesson
            (admin, colleague_lesson.pk),
            (self.teacher, uuid.uuid4()),
            (self.teacher, "not-a-uuid"),
        ):
            with self.subTest(user=user.email):
                with self.assertRaises(access.Http404):
                    access.readable_lesson(user, lesson_id)


@flags_on
class ApiTests(_LessonWorld):
    def client_for(self, user):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def detail(self, lesson):
        return reverse("lesson-detail", kwargs={"pk": lesson.pk})

    def patch(self, client, lesson, body, if_match=None):
        headers = {} if if_match is None else {"HTTP_IF_MATCH": if_match}
        return client.patch(self.detail(lesson), body, format="json", **headers)

    def test_list_and_detail_with_an_etag(self):
        lesson = self.make()
        self.make("Theirs", teacher=self.other)
        api = self.client_for(self.teacher)
        listed = data(api.get(reverse("lesson-list")))
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual([r["id"] for r in rows], [str(lesson.pk)])
        self.assertNotIn("content", rows[0])
        response = api.get(self.detail(lesson))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response["ETag"], '"1"')
        body = data(response)
        self.assertEqual(json.loads(body["content"]), lesson.content)
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["source"], "UPLOAD")

    def test_save_with_if_match(self):
        lesson = self.make()
        api = self.client_for(self.teacher)
        response = self.patch(api, lesson, {"title": "Halves"}, if_match='"1"')
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response["ETag"], '"2"')
        self.assertEqual(data(response)["title"], "Halves")

    def test_a_stale_save_is_412_with_w6(self):
        lesson = self.make()
        api = self.client_for(self.teacher)
        self.patch(api, lesson, {"title": "A"}, if_match='"1"')
        response = self.patch(api, lesson, {"title": "B"}, if_match='"1"')
        self.assertEqual(response.status_code, 412, response.content[:300])
        self.assertEqual(envelope(response)["reason_code"], "LESSON_EDIT_CONFLICT")
        self.assertIn(
            "saved a newer version of this lesson at", response.content.decode()
        )

    def test_a_save_without_if_match_is_428_with_w7(self):
        lesson = self.make()
        response = self.patch(self.client_for(self.teacher), lesson, {"title": "B"})
        self.assertEqual(response.status_code, 428, response.content[:300])
        self.assertEqual(envelope(response)["reason_code"], "LESSON_VERSION_REQUIRED")
        self.assertIn(
            "This lesson has changed. Reload it and try again.",
            response.content.decode(),
        )
        lesson.refresh_from_db()
        self.assertEqual(lesson.title, "Fractions")

    def test_owner_fields_are_read_only(self):  # P0 row 27
        lesson = self.make()
        response = self.patch(
            self.client_for(self.teacher),
            lesson,
            {
                "owner_type": "DEPARTMENT",
                "teacher": str(self.other.pk),
                "department": str(uuid.uuid4()),
                "version": 99,
                "source": "AI_GENERATED",
            },
            if_match='"1"',
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        lesson.refresh_from_db()
        self.assertEqual(
            (lesson.owner_type, lesson.teacher_id, lesson.department_id, lesson.source),
            ("TEACHER", self.teacher.pk, None, "UPLOAD"),
        )

    def test_copy_and_delete(self):
        lesson = self.make()
        api = self.client_for(self.teacher)
        copied = api.post(reverse("lesson-copy", kwargs={"pk": lesson.pk}))
        self.assertEqual(copied.status_code, 201, copied.content[:300])
        self.assertEqual(data(copied)["title"], "Fractions (copy)")
        gone = api.delete(self.detail(lesson))
        self.assertEqual(gone.status_code, 204, gone.content[:300])

    def test_another_teachers_lesson_is_byte_identical_to_a_missing_one(self):  # row 1
        lesson = self.make(teacher=self.other)
        api = self.client_for(self.teacher)
        missing = reverse("lesson-detail", kwargs={"pk": uuid.uuid4()})
        for method in ("get", "patch", "delete"):
            with self.subTest(method=method):
                theirs = getattr(api, method)(
                    self.detail(lesson), {}, format="json", HTTP_IF_MATCH='"1"'
                )
                nothing = getattr(api, method)(
                    missing, {}, format="json", HTTP_IF_MATCH='"1"'
                )
                self.assertEqual(theirs.status_code, 404)
                self.assertEqual(theirs.content, nothing.content)
                self.assertIn(NOT_FOUND, theirs.content.decode())
        copy = api.post(reverse("lesson-copy", kwargs={"pk": lesson.pk}))
        self.assertEqual(copy.status_code, 404)
        lesson.refresh_from_db()
        self.assertEqual((lesson.title, lesson.version), ("Fractions", 1))

    def test_only_teachers(self):  # row 8
        lesson = self.make()
        for user in (self.w.student, self.w.school_admin):
            api = self.client_for(user)
            for response in (
                api.get(reverse("lesson-list")),
                api.get(self.detail(lesson)),
                api.post(reverse("lesson-copy", kwargs={"pk": lesson.pk})),
            ):
                with self.subTest(
                    user=user.user_type, url=response.request["PATH_INFO"]
                ):
                    self.assertEqual(response.status_code, 403)

    def test_no_teacher_data_leaks_into_lesson_responses(self):  # row 16
        lesson = self.make()
        api = self.client_for(self.teacher)
        text = (
            api.get(reverse("lesson-list")).content
            + api.get(self.detail(lesson)).content
        ).decode()
        for canary in (
            self.teacher.email,
            self.w.course_a.name,
            self.w.a1.title,
            self.w.student.email,
        ):
            self.assertNotIn(canary, text)

    @override_settings(LESSONS_ENABLED=False)
    def test_dark_while_lessons_are_off(self):
        lesson = self.make()
        unknown = APIClient().get("/api/v1/no-such-route")
        for response in (
            self.client_for(self.teacher).get(reverse("lesson-list")),
            self.client_for(self.teacher).get(self.detail(lesson)),
        ):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.content, unknown.content)


@override_settings(LESSONS_ENABLED=True)
class ConcurrentSaveTests(TransactionTestCase):  # NFR-REL-08, QA-D-06
    def test_two_saves_from_one_version_one_wins(self):
        w = World().build()
        lesson = service.create_lesson(
            w.teacher, title="Race", content=doc("x"), source=models.LessonSource.UPLOAD
        )
        results, barrier = {}, threading.Barrier(2)

        def save(name):
            try:
                barrier.wait()
                service.update_lesson(lesson, w.teacher, expected_version=1, title=name)
                results[name] = "won"
            except service.CodedError as error:
                results[name] = error.reason_code
            finally:
                connection.close()

        threads = [threading.Thread(target=save, args=(n,)) for n in ("A", "B")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results.values()), ["LESSON_EDIT_CONFLICT", "won"])
        winner = next(name for name, r in results.items() if r == "won")
        lesson.refresh_from_db()
        self.assertEqual((lesson.title, lesson.version), (winner, 2))
