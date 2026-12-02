"""D/F2 S6: department lessons (plan STEP0 §9, §10).

BE-F-04 live members read department lessons and, with editing on, add and
edit them; BE-F-05 the school admin reads, adds and edits them (no flag);
BE-F-07 a member with editing off reads only: a write is 403
DEPARTMENT_EDIT_RESTRICTED (F1's W10), decided under the membership row's
lock inside the write. BE-F-10 anyone else (other departments, other schools,
individual teachers, a teacher left off the license) gets the house 404.
Q16 B: a draft is seen by its author alone, the admin included. Q11 B: a
department lesson is deleted by the member who added it (editing on) or the
school admin; another editor gets 403 LESSON_DELETE_NOT_ALLOWED (draft L3).
Q1 A: sharing is a copy into the department. BE-F-12: the department delete
counts, moves (same school) or deletes lessons through the "lessons" registry
kind, with their tag links (the SM's C2 ruling: rerun with LessonTag).
BE-F-06 / NFR-REL-08: last-edited attribution under concurrency.
"""

import importlib
import threading
from unittest import mock

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from audit.enums import AuditAction
from audit.models import AuditEvent
from billing.models import SchoolCreditAllocation
from billing.testing.zero_credit import assert_operation_is_zero_credit
from departments import registry
from departments import service as department_service
from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from departments.wording import EDITING_OFF
from lessons import wording
from lessons.tests_upload_export_views import word_file
from tags._c1_test_fixtures import World, data, envelope
from tags.models import TagType

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")
access = importlib.import_module("lessons.access")
tag_services = importlib.import_module("tags.services")

NOT_FOUND = "We couldn't find that item. It may have been deleted."
all_on = override_settings(
    LESSONS_ENABLED=True, DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True
)
PUBLISHED = "PUBLISHED"


def doc(text="Halves and quarters."):
    return {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


class _DeptWorld(TestCase):
    def setUp(self):
        self.school, self.admin, self.license, staff = make_school_with_license(
            teachers=4
        )
        self.editor, self.editor2, self.reader, self.outsider = staff
        self.dept = make_department(self.school, "Maths")
        self.other_dept = make_department(self.school, "Science")
        add_member(self.dept, self.editor)
        add_member(self.dept, self.editor2)
        add_member(self.dept, self.reader, can_edit=False)
        add_member(self.other_dept, self.outsider)
        self.far_school, self.far_admin, _, (self.far_teacher,) = (
            make_school_with_license(teachers=1)
        )
        self.far_dept = make_department(self.far_school, "Maths")
        add_member(self.far_dept, self.far_teacher)
        self.individual = World().build().teacher

    def make(self, owner=None, actor=None, title="Fractions", publish=True):
        actor = actor or self.editor
        lesson = service.create_lesson(
            actor,
            title=title,
            content=doc(),
            source=models.LessonSource.UPLOAD,
            owner=owner if owner is not None else self.dept,
        )
        if publish:
            lesson = service.update_lesson(
                lesson, actor, expected_version=1, status=PUBLISHED
            )
        return lesson

    def strangers(self):
        """Everyone who must get the house 404 for self.dept's lessons."""
        return {
            "other department": self.outsider,
            "other school": self.far_teacher,
            "other school admin": self.far_admin,
            "individual": self.individual,
        }


@all_on
class CreateTests(_DeptWorld):
    def test_an_editor_and_the_admin_create_department_lessons(self):  # BE-F-04/05
        for actor in (self.editor, self.admin):
            with self.subTest(actor=actor.user_type):
                lesson = self.make(actor=actor, publish=False)
                self.assertEqual(lesson.owner_type, "DEPARTMENT")
                self.assertEqual(
                    (lesson.department_id, lesson.teacher_id), (self.dept.pk, None)
                )
                self.assertEqual(lesson.created_by_id, actor.pk)
                event = AuditEvent.objects.filter(
                    action=AuditAction.LESSON_CREATE, target_id=str(lesson.pk)
                ).get()
                self.assertEqual(str(event.department_id), str(self.dept.pk))

    def test_a_restricted_member_cannot_create(self):  # BE-F-07
        with self.assertRaises(service.CodedError) as caught:
            self.make(actor=self.reader, publish=False)
        self.assertEqual(caught.exception.reason_code, "DEPARTMENT_EDIT_RESTRICTED")
        self.assertFalse(models.Lesson.objects.exists())

    def test_strangers_cannot_create(self):  # BE-F-10
        for label, user in self.strangers().items():
            with self.subTest(user=label), self.assertRaises(service.Http404):
                self.make(actor=user, publish=False)
        self.assertFalse(models.Lesson.objects.exists())


@all_on
class ReadTests(_DeptWorld):
    def test_members_and_the_admin_read_published_lessons(self):
        lesson = self.make()
        for user in (self.editor, self.editor2, self.reader, self.admin):
            with self.subTest(user=user.pk):
                self.assertEqual(access.readable_lesson(user, lesson.pk).pk, lesson.pk)

    def test_strangers_get_the_house_404(self):  # P0 rows 3-7
        lesson = self.make()
        for label, user in self.strangers().items():
            with self.subTest(user=label), self.assertRaises(access.Http404):
                access.readable_lesson(user, lesson.pk)

    def test_a_draft_is_seen_by_its_author_alone(self):  # Q16 B
        draft = self.make(publish=False)
        self.assertEqual(access.readable_lesson(self.editor, draft.pk).pk, draft.pk)
        for user in (self.editor2, self.reader, self.admin):
            with self.subTest(user=user.pk), self.assertRaises(access.Http404):
                access.readable_lesson(user, draft.pk)

    def test_someone_elses_draft_is_404_for_the_admin_on_every_route(self):
        # SM ruling on S6: Q16 B binds the admin on read, PATCH and DELETE.
        draft = self.make(publish=False)
        api = client(self.admin)
        url = admin_detail(self.dept, draft)
        for method, response in (
            ("get", api.get(url)),
            (
                "patch",
                api.patch(url, {"title": "X"}, format="json", HTTP_IF_MATCH='"1"'),
            ),
            ("delete", api.delete(url)),
        ):
            with self.subTest(method=method):
                assert_not_found(self, response)
        self.assertTrue(models.Lesson.objects.filter(pk=draft.pk).exists())

    def test_the_admins_own_draft_is_theirs_alone(self):
        draft = self.make(actor=self.admin, publish=False)
        self.assertEqual(access.readable_lesson(self.admin, draft.pk).pk, draft.pk)
        with self.assertRaises(access.Http404):
            access.readable_lesson(self.editor, draft.pk)

    def test_a_teacher_left_off_the_license_loses_department_lessons(self):  # 29
        lesson = self.make()
        own = service.create_lesson(
            self.reader, title="Mine", content=doc(), source="UPLOAD"
        )
        SchoolCreditAllocation.objects.filter(user=self.reader).update(is_active=False)
        with self.assertRaises(access.Http404):
            access.readable_lesson(self.reader, lesson.pk)
        # Q15 A: their own lessons stay theirs.
        self.assertEqual(access.readable_lesson(self.reader, own.pk).pk, own.pk)

    def test_department_lessons_are_dark_while_departments_are_off(self):
        lesson = self.make()
        with override_settings(DEPARTMENTS_ENABLED=False):
            with self.assertRaises(access.Http404):
                access.readable_lesson(self.editor, lesson.pk)


@all_on
class EditTests(_DeptWorld):
    def test_an_editor_and_the_admin_save_with_attribution(self):  # BE-F-06
        lesson = self.make()
        saved = service.update_lesson(
            lesson, self.editor2, expected_version=2, title="Halves"
        )
        self.assertEqual(saved.last_edited_by_id, self.editor2.pk)
        saved = service.update_lesson(
            saved, self.admin, expected_version=3, title="Quarters"
        )
        self.assertEqual((saved.last_edited_by_id, saved.version), (self.admin.pk, 4))

    def test_a_restricted_member_is_403_w10_and_nothing_changes(self):  # P0 9
        lesson = self.make()
        with self.assertRaises(service.CodedError) as caught:
            service.update_lesson(lesson, self.reader, expected_version=2, title="X")
        self.assertEqual(caught.exception.reason_code, "DEPARTMENT_EDIT_RESTRICTED")
        lesson.refresh_from_db()
        self.assertEqual((lesson.title, lesson.version), ("Fractions", 2))

    def test_the_edit_check_takes_the_membership_lock_inside_the_write(self):
        # Plant 2 (plan §12): checked outside the locked membership. It spies
        # on update_lesson, create_lesson and delete_lesson.
        lesson = self.make()
        seen = []
        real = access.can_member_edit

        def spy(user, department, surface, lock=False):
            seen.append((lock, connection.in_atomic_block))
            return real(user, department, surface, lock=lock)

        with mock.patch.object(access, "can_member_edit", spy):
            service.update_lesson(lesson, self.editor2, expected_version=2, title="Y")
        self.assertEqual(seen, [(True, True)])
        # The same for create (an add) and delete (the adder, editing on).
        for label, write in (
            ("create", lambda: self.make(actor=self.editor2, publish=False)),
            ("delete", lambda: service.delete_lesson(lesson, self.editor)),
        ):
            with self.subTest(write=label):
                seen.clear()
                with mock.patch.object(access, "can_member_edit", spy):
                    write()
                self.assertEqual(seen, [(True, True)])

    def test_a_member_removed_before_the_write_gets_404(self):
        lesson = self.make()
        readable = access.editable_lesson(self.editor2, lesson.pk)
        self.dept.memberships.filter(teacher=self.editor2).delete()
        with self.assertRaises(service.Http404):
            service.update_lesson(readable, self.editor2, expected_version=2, title="Z")

    def test_tags_must_be_the_departments_own(self):
        lesson = self.make()
        own = tag_services.get_or_create_tag(self.editor, TagType.UNIT, "Mine")[0]
        dtag = tag_services.get_or_create_department_tag(
            self.editor, self.dept, TagType.UNIT, "Shared"
        )[0]
        with self.assertRaises(service.Http404):
            service.update_lesson(
                lesson, self.editor, expected_version=2, tag_ids=[own.pk]
            )
        saved = service.update_lesson(
            lesson, self.editor, expected_version=2, tag_ids=[dtag.pk]
        )
        self.assertEqual([t.pk for t in saved.tags()], [dtag.pk])


@all_on
class DeleteTests(_DeptWorld):
    def test_the_adder_and_the_admin_delete(self):  # Q11 B
        for actor in (self.editor, self.admin):
            with self.subTest(actor=actor.user_type):
                lesson = self.make()
                service.delete_lesson(lesson, actor)
                self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())

    def test_another_editor_is_403_l3(self):
        lesson = self.make()
        with self.assertRaises(service.CodedError) as caught:
            service.delete_lesson(lesson, self.editor2)
        self.assertEqual(caught.exception.reason_code, "LESSON_DELETE_NOT_ALLOWED")
        self.assertTrue(models.Lesson.objects.filter(pk=lesson.pk).exists())

    def test_a_restricted_adder_is_403_w10(self):
        lesson = self.make()
        self.dept.memberships.filter(teacher=self.editor).update(can_edit=False)
        with self.assertRaises(service.CodedError) as caught:
            service.delete_lesson(lesson, self.editor)
        self.assertEqual(caught.exception.reason_code, "DEPARTMENT_EDIT_RESTRICTED")


@all_on
class RegistryTests(_DeptWorld):
    """BE-F-12 through F1's registry, with LessonTag links (SM C2 ruling)."""

    def dtag(self, name, department):
        return tag_services.get_or_create_department_tag(
            self.editor, department, TagType.UNIT, name
        )[0]

    def tagged(self, department, *tags):
        actor = self.editor if department == self.dept else self.outsider
        lesson = self.make(owner=department, actor=actor)
        return service.update_lesson(
            lesson, actor, expected_version=2, tag_ids=[t.pk for t in tags]
        )

    def test_the_kind_is_registered_and_counts_real_rows(self):
        self.assertIn("lessons", [kind.key for kind in registry.kinds()])
        self.make()
        self.make(publish=False)
        self.make(owner=self.other_dept, actor=self.outsider)
        self.assertEqual(registry.counts(self.dept), {"lessons": 2})

    def test_the_move_is_zero_credit(self):  # BE-D-06, FR-B-10
        self.make()
        moved = assert_operation_is_zero_credit(
            self,
            "lesson.department_move",
            lambda: service.move_department_lessons(self.dept, self.other_dept),
        )
        self.assertEqual(moved, 1)
        self.assertEqual(registry.counts(self.other_dept), {"lessons": 1})

    def test_a_delete_with_lessons_needs_a_choice(self):  # P0 20
        self.make()
        with self.assertRaises(service.CodedError) as caught:
            department_service.delete_department(self.admin, self.dept)
        self.assertEqual(
            caught.exception.reason_code, "DEPARTMENT_CONTENT_CHOICE_REQUIRED"
        )
        self.assertEqual(models.Lesson.objects.count(), 1)

    def test_delete_removes_lessons_links_and_tags(self):
        tag = self.dtag("Fractions", self.dept)
        lesson = self.tagged(self.dept, tag)
        department_service.delete_department(self.admin, self.dept, content="delete")
        self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())
        self.assertFalse(models.LessonTag.objects.exists())
        event = AuditEvent.objects.get(action=AuditAction.DEPARTMENT_DELETE)
        self.assertEqual(event.metadata["item_count"], 1)

    def test_reassign_moves_lessons_and_rejoins_same_name_tags(self):
        moving = self.dtag("Fractions", self.dept)
        lonely = self.dtag("Decimals", self.dept)
        there = self.dtag("FRACTIONS", self.other_dept)
        both = self.tagged(self.dept, moving, lonely)
        theirs = self.tagged(self.other_dept, there)
        department_service.delete_department(
            self.admin, self.dept, content="reassign", target_id=self.other_dept.pk
        )
        both.refresh_from_db()
        self.assertEqual(both.department_id, self.other_dept.pk)
        self.assertEqual(
            sorted(t.pk for t in both.tags()), sorted([there.pk, lonely.pk])
        )
        self.assertEqual([t.pk for t in theirs.tags()], [there.pk])
        self.assertEqual(models.LessonTag.objects.filter(tag=there).count(), 2)

    def test_reassign_to_another_school_is_refused(self):  # P0 28
        lesson = self.make()
        with self.assertRaises(service.CodedError):
            department_service.delete_department(
                self.admin, self.dept, content="reassign", target_id=self.far_dept.pk
            )
        lesson.refresh_from_db()
        self.assertEqual(lesson.department_id, self.dept.pk)


# --- API ---------------------------------------------------------------------


def client(user):
    api = APIClient(raise_request_exception=False)
    api.force_authenticate(user)
    return api


def rows_of(response):
    body = data(response)
    return body["results"] if isinstance(body, dict) else body


def member_list(department):
    return reverse("department-lesson-list", kwargs={"department_id": department.pk})


def admin_list(department):
    return reverse(
        "admin-department-lesson-list", kwargs={"department_id": department.pk}
    )


def admin_detail(department, lesson):
    return reverse(
        "admin-department-lesson-detail",
        kwargs={"department_id": department.pk, "pk": lesson.pk},
    )


def assert_not_found(case, response):
    case.assertEqual(response.status_code, 404, response.content[:300])
    case.assertIn(NOT_FOUND, response.content.decode())


@all_on
class ApiTests(_DeptWorld):
    def test_member_and_admin_lists(self):
        published = self.make(title="Shared")
        mine = self.make(title="My draft", publish=False)
        self.make(title="Their draft", actor=self.editor2, publish=False)
        self.make(owner=self.other_dept, actor=self.outsider)
        cases = (
            (self.editor, member_list, {published.pk, mine.pk}),
            (self.reader, member_list, {published.pk}),
            (self.admin, admin_list, {published.pk}),
        )
        for user, url, expected in cases:
            with self.subTest(user=user.pk):
                response = client(user).get(url(self.dept))
                self.assertEqual(response.status_code, 200, response.content[:300])
                self.assertEqual(
                    {r["id"] for r in rows_of(response)}, {str(pk) for pk in expected}
                )

    def test_my_own_list_stays_personal(self):
        self.make()
        response = client(self.editor).get(reverse("lesson-list"))
        self.assertEqual(rows_of(response), [])

    def test_strangers_get_404_on_the_lists(self):
        for label, user in self.strangers().items():
            url = admin_list if user.user_type == "SCHOOL_ADMIN" else member_list
            with self.subTest(user=label):
                assert_not_found(self, client(user).get(url(self.dept)))

    def test_a_teacher_on_the_admin_prefix_is_403(self):
        self.assertEqual(
            client(self.editor).get(admin_list(self.dept)).status_code, 403
        )

    def test_members_use_the_lesson_routes(self):
        lesson = self.make()
        url = reverse("lesson-detail", kwargs={"pk": lesson.pk})
        self.assertEqual(client(self.reader).get(url).status_code, 200)
        saved = client(self.editor2).patch(
            url, {"title": "Halves"}, format="json", HTTP_IF_MATCH='"2"'
        )
        self.assertEqual(saved.status_code, 200, saved.content[:300])
        self.assertEqual(
            data(saved)["last_edited_by_name"], service._name(self.editor2)
        )
        refused = client(self.reader).patch(
            url, {"title": "X"}, format="json", HTTP_IF_MATCH='"3"'
        )
        self.assertEqual(refused.status_code, 403, refused.content[:300])
        self.assertEqual(envelope(refused)["reason_code"], "DEPARTMENT_EDIT_RESTRICTED")
        self.assertIn(EDITING_OFF, refused.content.decode())
        gone = client(self.editor2).delete(url)
        self.assertEqual(gone.status_code, 403, gone.content[:300])
        self.assertIn(wording.DELETE_NOT_ALLOWED, gone.content.decode())
        for label, user in self.strangers().items():
            if user.user_type == "SCHOOL_ADMIN":
                continue
            with self.subTest(user=label):
                assert_not_found(self, client(user).get(url))

    def test_owner_fields_stay_read_only(self):  # P0 27
        lesson = self.make()
        response = client(self.editor).patch(
            reverse("lesson-detail", kwargs={"pk": lesson.pk}),
            {"owner_type": "TEACHER", "department_id": str(self.other_dept.pk)},
            format="json",
            HTTP_IF_MATCH='"2"',
        )
        self.assertIn(response.status_code, (200, 400), response.content[:300])
        lesson.refresh_from_db()
        self.assertEqual(
            (lesson.owner_type, lesson.department_id), ("DEPARTMENT", self.dept.pk)
        )

    def test_the_admin_reads_saves_and_deletes(self):
        lesson = self.make()
        api = client(self.admin)
        url = admin_detail(self.dept, lesson)
        got = api.get(url)
        self.assertEqual(got.status_code, 200, got.content[:300])
        self.assertEqual(got["ETag"], '"2"')
        saved = api.patch(url, {"title": "Halves"}, format="json", HTTP_IF_MATCH='"2"')
        self.assertEqual(saved.status_code, 200, saved.content[:300])
        self.assertEqual(api.delete(url).status_code, 204)

    def test_the_admin_prefix_checks_the_lessons_department(self):
        lesson = self.make(owner=self.other_dept, actor=self.outsider)
        assert_not_found(self, client(self.admin).get(admin_detail(self.dept, lesson)))
        assert_not_found(
            self, client(self.far_admin).get(admin_detail(self.other_dept, lesson))
        )

    def test_share_is_a_copy_into_the_department(self):  # Q1 A
        own = service.create_lesson(
            self.editor, title="Mine", content=doc(), source="UPLOAD"
        )
        tag = tag_services.get_or_create_tag(self.editor, TagType.UNIT, "Cells")[0]
        own = service.update_lesson(
            own, self.editor, expected_version=1, tag_ids=[tag.pk]
        )
        url = reverse("lesson-copy", kwargs={"pk": own.pk})
        response = client(self.editor).post(
            url, {"department_id": str(self.dept.pk)}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        copy = models.Lesson.objects.get(pk=data(response)["id"])
        self.assertEqual((copy.department_id, copy.status), (self.dept.pk, "DRAFT"))
        (copied_tag,) = copy.tags()
        self.assertEqual(
            (copied_tag.department_id, copied_tag.name), (self.dept.pk, "Cells")
        )
        self.assertTrue(models.Lesson.objects.filter(pk=own.pk).exists())
        restricted = client(self.reader).post(
            reverse(
                "lesson-copy",
                kwargs={
                    "pk": service.create_lesson(
                        self.reader, title="R", content=doc(), source="UPLOAD"
                    ).pk
                },
            ),
            {"department_id": str(self.dept.pk)},
            format="json",
        )
        self.assertEqual(restricted.status_code, 403, restricted.content[:300])
        for target in (self.other_dept, self.far_dept):
            with self.subTest(target=target.pk):
                assert_not_found(
                    self,
                    client(self.editor).post(
                        url, {"department_id": str(target.pk)}, format="json"
                    ),
                )

    def test_copy_out_to_my_own_lessons(self):
        lesson = self.make()
        response = client(self.reader).post(
            reverse("lesson-copy", kwargs={"pk": lesson.pk}), {}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        copy = models.Lesson.objects.get(pk=data(response)["id"])
        self.assertEqual(
            (copy.owner_type, copy.teacher_id), ("TEACHER", self.reader.pk)
        )

    def test_upload_into_the_department(self):
        for user, name in (
            (self.editor, "department-lesson-upload"),
            (self.admin, "admin-department-lesson-upload"),
        ):
            with self.subTest(user=user.user_type):
                response = client(user).post(
                    reverse(name, kwargs={"department_id": self.dept.pk}),
                    {"file": word_file()},
                    format="multipart",
                )
                self.assertEqual(response.status_code, 201, response.content[:300])
                lesson = models.Lesson.objects.get(pk=data(response)["id"])
                self.assertEqual(lesson.department_id, self.dept.pk)
        refused = client(self.reader).post(
            reverse("department-lesson-upload", kwargs={"department_id": self.dept.pk}),
            {"file": word_file()},
            format="multipart",
        )
        self.assertEqual(refused.status_code, 403, refused.content[:300])
        stranger = client(self.outsider).post(
            reverse("department-lesson-upload", kwargs={"department_id": self.dept.pk}),
            {"file": word_file()},
            format="multipart",
        )
        assert_not_found(self, stranger)

    def test_a_member_downloads_a_department_lesson(self):  # P0 17
        lesson = self.make()
        url = reverse("lesson-download", kwargs={"pk": lesson.pk})
        url += "?file_type=docx"
        self.assertEqual(client(self.reader).get(url).status_code, 200)
        assert_not_found(self, client(self.outsider).get(url))

    def test_department_routes_are_dark_while_departments_are_off(self):
        with override_settings(DEPARTMENTS_ENABLED=False):
            for user, url in (
                (self.editor, member_list(self.dept)),
                (self.admin, admin_list(self.dept)),
            ):
                with self.subTest(user=user.user_type):
                    self.assertEqual(client(user).get(url).status_code, 404)


class ConcurrentDepartmentSaveTests(TransactionTestCase):  # BE-F-06, QA-D-06
    @all_on
    def test_two_members_race_and_the_loser_is_told_the_winners_name(self):
        school, admin, _, (one, two) = make_school_with_license(teachers=2)
        dept = make_department(school, "Maths")
        add_member(dept, one)
        add_member(dept, two)
        lesson = service.create_lesson(
            one, title="Race", content=doc(), source="UPLOAD", owner=dept
        )
        # Published, or the other member could not see it (Q16 B).
        lesson = service.update_lesson(
            lesson, one, expected_version=1, status=PUBLISHED
        )
        results, barrier = {}, threading.Barrier(2)

        def save(user):
            try:
                barrier.wait()
                service.update_lesson(
                    lesson, user, expected_version=2, title=str(user.pk)
                )
                results[user.pk] = "won"
            except service.CodedError as error:
                results[user.pk] = error.params["name"]
            except Exception as error:  # noqa: BLE001 - shown by the assert
                results[user.pk] = repr(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=save, args=(u,)) for u in (one, two)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winner = one if results.get(one.pk) == "won" else two
        loser = two if winner is one else one
        self.assertEqual(results[loser.pk], service._name(winner))
        lesson.refresh_from_db()
        self.assertEqual(
            (lesson.last_edited_by_id, lesson.title, lesson.version),
            (winner.pk, str(winner.pk), 3),
        )
