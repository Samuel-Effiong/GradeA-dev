"""D/F2 S9: lesson version history (plan STEP0_PLAN §4.3, BE-D-07, owner Q5 A,
Q18; SM conditions 2026-11-30).

A version is kept when a lesson is created, and when a save changes its
title, content or status. A draft save by the same editor within 10
minutes of their last draft version (not the lesson's first version)
replaces that version in place; a published version is never replaced.
Kept: every published version and the last 50 drafts. Restore writes a new
version through the normal save. Reading follows the lesson's read rule,
restoring its write rule; anyone else gets the house 404 (P0 row 31).
"""

import datetime
import importlib
import json
import threading
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from lessons.tests_s6_department import (
    PUBLISHED,
    _DeptWorld,
    all_on,
    assert_not_found,
    client,
    doc,
    rows_of,
)
from tags._c1_test_fixtures import data, envelope

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")


def versions_of(lesson):
    return list(
        models.LessonVersion.objects.filter(lesson_id=lesson.pk).order_by("number")
    )


def later(minutes):
    """timezone.now, `minutes` from now (the 10-minute rule)."""
    moment = timezone.now() + datetime.timedelta(minutes=minutes)
    return mock.patch("django.utils.timezone.now", return_value=moment)


def member_url(lesson, number=None, restore=False):
    if number is None:
        return reverse("lesson-version-list", kwargs={"pk": lesson.pk})
    name = "lesson-version-restore" if restore else "lesson-version-detail"
    return reverse(name, kwargs={"pk": lesson.pk, "number": number})


def admin_url(department, lesson, number=None, restore=False):
    kwargs = {"department_id": department.pk, "pk": lesson.pk}
    if number is None:
        return reverse("admin-department-lesson-version-list", kwargs=kwargs)
    kwargs["number"] = number
    name = (
        "admin-department-lesson-version-restore"
        if restore
        else "admin-department-lesson-version-detail"
    )
    return reverse(name, kwargs=kwargs)


@all_on
class RecordTests(_DeptWorld):
    def personal(self, publish=False):
        return self.make(owner=self.editor, actor=self.editor, publish=publish)

    def test_create_keeps_version_one(self):
        lesson = self.personal()
        (first,) = versions_of(lesson)
        self.assertEqual(
            (first.number, first.status, first.title, first.content),
            (1, "DRAFT", lesson.title, lesson.content),
        )
        self.assertEqual(first.editor_id, self.editor.pk)
        self.assertEqual(first.editor_name, service._name(self.editor))

    def test_publish_always_adds_a_published_version(self):
        lesson = self.personal(publish=True)
        self.assertEqual(
            [(v.number, v.status) for v in versions_of(lesson)],
            [(1, "DRAFT"), (2, PUBLISHED)],
        )

    def test_a_tags_or_grade_only_save_keeps_no_version(self):
        lesson = self.personal()
        unit = service.tag_services.get_or_create_tag(self.editor, "UNIT", "Frac")[0]
        lesson = service.update_lesson(
            lesson, self.editor, expected_version=1, tag_ids=[unit.pk]
        )
        lesson = service.update_lesson(
            lesson, self.editor, expected_version=2, grade_level="5"
        )
        self.assertEqual([v.number for v in versions_of(lesson)], [1])

    def test_a_quick_second_draft_save_replaces_the_editors_last_draft(self):
        lesson = self.personal()
        with later(1):
            lesson = service.update_lesson(
                lesson, self.editor, expected_version=1, title="Two"
            )
        with later(5):
            lesson = service.update_lesson(
                lesson, self.editor, expected_version=2, title="Three"
            )
        rows = versions_of(lesson)
        # Version 1 (the lesson as created) is never replaced.
        self.assertEqual(
            [(v.number, v.title) for v in rows], [(1, "Fractions"), (3, "Three")]
        )

    def test_after_ten_minutes_or_by_another_editor_a_new_version(self):
        dept_lesson = self.make()  # versions 1 (draft), 2 (published)
        with later(1):
            dept_lesson = service.update_lesson(
                dept_lesson, self.editor, expected_version=2, status="DRAFT"
            )
        with later(12):
            dept_lesson = service.update_lesson(
                dept_lesson, self.editor, expected_version=3, title="Late"
            )
        self.assertEqual([v.number for v in versions_of(dept_lesson)], [1, 2, 3, 4])
        # Another editor's quick save never replaces: drafts are their
        # author's alone (Q16 B), so it is a published lesson here.
        shared = self.make(title="Shared")
        with later(1):
            shared = service.update_lesson(
                shared, self.editor2, expected_version=2, status="DRAFT"
            )
        self.assertEqual([v.number for v in versions_of(shared)], [1, 2, 3])

    def test_a_published_version_is_never_replaced(self):
        lesson = self.make()
        with later(1):
            lesson = service.update_lesson(
                lesson, self.editor, expected_version=2, title="Still published"
            )
        rows = versions_of(lesson)
        self.assertEqual(
            [(v.number, v.status) for v in rows],
            [(1, "DRAFT"), (2, PUBLISHED), (3, PUBLISHED)],
        )

    def test_the_51st_draft_prunes_the_oldest_and_published_stay(self):
        lesson = self.personal(publish=True)  # 1 draft, 2 published
        version = 2
        lesson = service.update_lesson(
            lesson, self.editor, expected_version=version, status="DRAFT"
        )
        version += 1  # 3: a draft
        for minute in range(1, 50):
            with later(minute * 11):
                lesson = service.update_lesson(
                    lesson, self.editor, expected_version=version, title=f"T{minute}"
                )
            version += 1
        drafts = [v for v in versions_of(lesson) if v.status == "DRAFT"]
        self.assertEqual(len(drafts), 50)
        self.assertNotIn(1, [v.number for v in drafts])  # the oldest went
        self.assertIn(2, [v.number for v in versions_of(lesson)])  # published kept

    def test_an_oversized_save_writes_no_version(self):
        lesson = self.personal()
        big = doc("x" * (service.MAX_CONTENT_TEXT_BYTES + 1))
        with self.assertRaises(service.CodedError):
            service.update_lesson(lesson, self.editor, expected_version=1, content=big)
        self.assertEqual(len(versions_of(lesson)), 1)

    def test_a_copy_starts_with_exactly_one_version(self):
        lesson = self.personal(publish=True)
        copy = service.copy_lesson(lesson, self.editor)
        self.assertEqual([v.number for v in versions_of(copy)], [1])
        self.assertEqual(len(versions_of(lesson)), 2)

    def test_number_is_unique_per_lesson(self):
        lesson = self.personal()
        with self.assertRaises(IntegrityError), transaction.atomic():
            models.LessonVersion.objects.create(
                lesson=lesson, number=1, status="DRAFT", title="X", content={}
            )

    def test_versions_go_with_a_department_move_and_a_lesson_delete(self):
        lesson = self.make()
        service.move_department_lessons(self.dept, self.other_dept)
        self.assertEqual(len(versions_of(lesson)), 2)
        lesson.refresh_from_db()
        service.delete_lesson(lesson, self.admin)
        self.assertEqual(versions_of(lesson), [])

    def test_editor_deleted_keeps_the_name_like_last_edited_by_name(self):
        lesson = self.make()
        name = service._name(self.editor)
        self.editor.delete()
        rows = versions_of(lesson)
        self.assertTrue(all(v.editor_id is None for v in rows))
        self.assertTrue(all(v.editor_name == name for v in rows))


@all_on
class RestoreTests(_DeptWorld):
    def test_restore_writes_a_new_version_and_an_update_event(self):
        lesson = self.make(owner=self.editor, publish=False)
        with later(11):
            lesson = service.update_lesson(
                lesson,
                self.editor,
                expected_version=1,
                title="Changed",
                content=doc("New text."),
            )
        before = AuditEvent.objects.filter(action="LESSON_UPDATE").count()
        restored = service.restore_lesson(lesson, self.editor, 1, expected_version=2)
        self.assertEqual((restored.title, restored.content), ("Fractions", doc()))
        self.assertEqual(restored.version, 3)
        self.assertEqual([v.number for v in versions_of(restored)], [1, 2, 3])
        event = AuditEvent.objects.get(
            action="LESSON_UPDATE", target_id=str(lesson.pk), metadata__version=3
        )
        self.assertEqual(
            AuditEvent.objects.filter(action="LESSON_UPDATE").count(), before + 1
        )
        self.assertEqual(event.metadata.get("restored_from"), 1)

    def test_restoring_into_a_published_lesson_keeps_it_published(self):
        lesson = self.make()  # 1 draft, 2 published
        restored = service.restore_lesson(lesson, self.editor2, 1, expected_version=2)
        self.assertEqual(restored.status, PUBLISHED)
        last = versions_of(restored)[-1]
        self.assertEqual((last.number, last.status), (3, PUBLISHED))
        self.assertEqual(restored.last_edited_by_id, self.editor2.pk)

    def test_restoring_the_current_version_adds_a_version(self):
        lesson = self.make()
        restored = service.restore_lesson(lesson, self.editor, 2, expected_version=2)
        self.assertEqual(restored.version, 3)


@all_on
class ApiTests(_DeptWorld):
    def test_list_newest_first_without_content(self):
        lesson = self.make()
        response = client(self.reader).get(member_url(lesson))
        self.assertEqual(response.status_code, 200, response.content[:300])
        rows = rows_of(response)
        self.assertEqual([r["number"] for r in rows], [2, 1])
        for row in rows:
            self.assertNotIn("content", row)
            self.assertNotIn("editor_id", row)
            self.assertNotIn("editor", row)

    def test_detail_has_the_content(self):
        lesson = self.make()
        response = client(self.editor).get(member_url(lesson, 1))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(json.loads(data(response)["content"]), doc())
        self.assertEqual(data(response)["status"], "DRAFT")

    def test_restore_by_api_needs_if_match(self):
        lesson = self.make()
        api = client(self.editor)
        url = member_url(lesson, 1, restore=True)
        self.assertEqual(api.post(url).status_code, 428)
        self.assertEqual(api.post(url, HTTP_IF_MATCH='"1"').status_code, 412)
        response = api.post(url, HTTP_IF_MATCH='"2"')
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response["ETag"], '"3"')
        self.assertEqual(data(response)["version"], 3)

    def test_a_read_only_member_may_read_but_not_restore(self):
        lesson = self.make()
        api = client(self.reader)
        self.assertEqual(api.get(member_url(lesson, 1)).status_code, 200)
        response = api.post(member_url(lesson, 1, restore=True), HTTP_IF_MATCH='"2"')
        self.assertEqual(response.status_code, 403, response.content[:300])
        self.assertEqual(
            envelope(response)["reason_code"], "DEPARTMENT_EDIT_RESTRICTED"
        )

    def test_strangers_and_unknown_numbers_get_the_house_404(self):
        lesson = self.make()
        for label, user in self.strangers().items():
            api = client(user)
            # The same answer as the lesson's own read: the house 404 for a
            # teacher, the not-a-teacher 403 for the other school's admin.
            expected = api.get(reverse("lesson-detail", kwargs={"pk": lesson.pk}))
            self.assertIn(expected.status_code, (403, 404))
            calls = (
                ("list", lambda api=api: api.get(member_url(lesson))),
                ("detail", lambda api=api: api.get(member_url(lesson, 1))),
                (
                    "restore",
                    lambda api=api: api.post(
                        member_url(lesson, 1, restore=True), HTTP_IF_MATCH='"2"'
                    ),
                ),
            )
            for what, call in calls:
                with self.subTest(user=label, route=what):
                    response = call()
                    self.assertEqual(
                        (response.status_code, response.content),
                        (expected.status_code, expected.content),
                    )
        api = client(self.editor)
        for number in (99, "x"):
            with self.subTest(number=number):
                assert_not_found(self, api.get(member_url(lesson, number)))
                assert_not_found(
                    self,
                    api.post(
                        member_url(lesson, number, restore=True), HTTP_IF_MATCH='"2"'
                    ),
                )

    def test_a_drafts_history_is_its_authors_alone(self):  # Q16 B
        draft = self.make(publish=False)
        assert_not_found(self, client(self.editor2).get(member_url(draft)))
        assert_not_found(self, client(self.admin).get(admin_url(self.dept, draft)))
        self.assertEqual(client(self.editor).get(member_url(draft)).status_code, 200)

    def test_the_school_admin_reads_and_restores_on_their_routes(self):
        lesson = self.make()
        api = client(self.admin)
        response = api.get(admin_url(self.dept, lesson))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(api.get(admin_url(self.dept, lesson, 1)).status_code, 200)
        response = api.post(
            admin_url(self.dept, lesson, 1, restore=True), HTTP_IF_MATCH='"2"'
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(data(response)["status"], PUBLISHED)
        far = client(self.far_admin)
        assert_not_found(self, far.get(admin_url(self.dept, lesson)))

    def test_the_admin_routes_are_404_for_a_lesson_of_another_department(self):
        other = self.make(owner=self.other_dept, actor=self.outsider)
        assert_not_found(self, client(self.admin).get(admin_url(self.dept, other)))


class ConcurrentVersionTests(TransactionTestCase):
    @all_on
    def test_two_saves_at_once_leave_matching_unique_numbers(self):
        school, admin, _, (one, two) = make_school_with_license(teachers=2)
        dept = make_department(school, "Maths")
        add_member(dept, one)
        add_member(dept, two)
        lesson = service.create_lesson(
            one, title="Race", content=doc(), source="UPLOAD", owner=dept
        )
        lesson = service.update_lesson(
            lesson, one, expected_version=1, status=PUBLISHED
        )
        errors, barrier = [], threading.Barrier(2)

        def save(user):
            try:
                barrier.wait()
                for _ in range(20):
                    current = models.Lesson.objects.get(pk=lesson.pk).version
                    try:
                        service.update_lesson(
                            lesson, user, expected_version=current, title=str(user.pk)
                        )
                        return
                    except service.CodedError:
                        continue
                errors.append("never saved")
            except Exception as error:  # noqa: BLE001 - shown by the assert
                errors.append(repr(error))
            finally:
                connection.close()

        threads = [threading.Thread(target=save, args=(u,)) for u in (one, two)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        lesson.refresh_from_db()
        numbers = [v.number for v in versions_of(lesson)]
        self.assertEqual(numbers, [1, 2, 3, 4])
        self.assertEqual(numbers[-1], lesson.version)
        self.assertEqual(versions_of(lesson)[-1].title, lesson.title)
