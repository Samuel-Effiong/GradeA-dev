"""D/F2 S7: the department's shared assignment library (plan §8, owner Q6 B,
Q7 A, Q10 A, Q11 B, Q12 A).

A library entry holds its own copy of an assignment's content (one field
list shared with E2 copy) and nothing from a course or from grading. Live
members read and copy out (a restricted member too); members who may edit
add, copy in (own assignments only, row 26) and edit (If-Match, LB1/LB2).
The teacher who added an entry, or the school admin, removes it (Q11 B,
LB3). The school admin reads and removes; adds only while the department's
`library_admin_may_author` is on (data, off by default, W8); never edits
(LB4). A caller who cannot see the department gets the house 404; a
restricted member's write is 403 DEPARTMENT_EDIT_RESTRICTED (W10).
Everything is zero-credit and audited with ids only. Dark while
DEPARTMENTS_ENABLED is off.
"""

import datetime
import importlib
import uuid
from datetime import timezone as dt_timezone

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from assignments.models import Assignment, AssignmentStatus
from audit.models import AuditEvent
from billing.models import SchoolCreditAllocation
from billing.testing.zero_credit import assert_operation_is_zero_credit
from classrooms.tests_e2_fixtures import (
    enroll,
    make_assignment,
    make_course,
    make_student,
    make_teacher,
)
from departments import registry
from departments import wording as dept_wording
from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from students.models import StudentSubmission
from tags.models import AssignmentTag, OwnerType, Tag, TagType
from tags.services import get_or_create_department_tag, get_or_create_tag

copying = importlib.import_module("assignments.copy")
models = importlib.import_module("library.models")
library_service = importlib.import_module("library.service")
wording = importlib.import_module("library.wording")

flags_on = override_settings(DEPARTMENTS_ENABLED=True)
CANARY = "CANARY-student-answer-7f3a"
QUESTIONS = [
    {
        "question_number": 1,
        "question_text": "2+2?",
        "question_type": "OBJECTIVE",
        "points": 10,
        "options": ["3", "4"],
        "rubric": [{"level": "full", "points": 10, "description": "4"}],
        "model_answer": "4",
    }
]


def body(response):
    payload = response.json()
    return payload.get("data", payload)


def error(response):
    """The coded body of an error response (F7, users/renderers.py)."""
    return response.json()["error"]["field_errors"]


class _Library(TestCase):
    def setUp(self):
        self.school, self.admin, self.license, staff = make_school_with_license(
            teachers=3
        )
        self.t1, self.t2, self.t3 = staff
        self.dept = make_department(self.school, "Maths")
        self.other_dept = make_department(self.school, "Science")
        add_member(self.dept, self.t1)
        add_member(self.dept, self.t2)
        add_member(self.dept, self.t3, can_edit=False)
        self.course1 = make_course(self.t1, "Algebra 1")
        self.a1 = make_assignment(
            self.course1,
            "Fractions quiz",
            instructions="Show your work.",
            questions=QUESTIONS,
            question_count=1,
            assignment_type="OBJECTIVE",
            self_assessment="How sure are you?",
            custom_ai_prompt="Be kind.",
        )
        self.a1.raw_input_hash = "h" * 64
        self.a1.save()
        unit = get_or_create_tag(self.t1, TagType.UNIT, "Fractions")[0]
        AssignmentTag.objects.create(assignment=self.a1, tag=unit)
        self.student = make_student()
        enroll(self.student, self.course1)
        StudentSubmission.objects.create(
            assignment=self.a1, student=self.student, answers={"q1": CANARY}
        )
        self.course2 = make_course(self.t2, "Algebra 2")
        self.a2 = make_assignment(self.course2, "Colleague's quiz")

    # --- clients and routes -------------------------------------------------

    def api(self, user):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def list_url(self, dept=None):
        return f"/api/v1/departments/{(dept or self.dept).pk}/library"

    def detail_url(self, entry, dept=None):
        return f"/api/v1/departments/{(dept or self.dept).pk}/library/{entry.pk}"

    def admin_list_url(self, dept=None):
        return f"/api/v1/school-admin/departments/{(dept or self.dept).pk}/library"

    def admin_detail_url(self, entry, dept=None):
        dept = dept or self.dept
        return f"/api/v1/school-admin/departments/{dept.pk}/library/{entry.pk}"

    def copy_in(self, user, ids, dept=None):
        return self.api(user).post(
            f"/api/v1/departments/{(dept or self.dept).pk}/library/copy-in",
            {"assignment_ids": [str(i) for i in ids]},
            format="json",
        )

    def copy_out(self, user, entries, course):
        return self.api(user).post(
            "/api/v1/library/copy-out",
            {
                "entry_ids": [str(getattr(e, "pk", e)) for e in entries],
                "course_id": str(course.pk),
            },
            format="json",
        )

    def entry(self, user=None, assignment=None):
        response = self.copy_in(user or self.t1, [(assignment or self.a1).pk])
        result = body(response)["results"][0]
        self.assertTrue(result["ok"], response.content[:400])
        return models.LibraryEntry.objects.get(pk=result["entry_id"])

    def new_entry_body(self, **extra):
        payload = {
            "title": "Ratios warm-up",
            "instructions": "Answer all.",
            "raw_input": "1. What is 2:4 simplified?",
            "questions": QUESTIONS,
            "question_count": 1,
            "total_points": 10,
            "assignment_type": "OBJECTIVE",
        }
        payload.update(extra)
        return payload


class SharedFieldListTests(TestCase):
    def test_one_content_field_list_for_copy_and_the_library(self):  # §8.4
        entry_fields = {f.name for f in models.LibraryEntry._meta.get_fields()}
        assignment_fields = {f.name for f in Assignment._meta.get_fields()}
        for name in copying.CONTENT_FIELDS:
            self.assertIn(name, entry_fields)
            self.assertIn(name, assignment_fields)
        self.assertNotIn("relative_weight", copying.CONTENT_FIELDS)
        self.assertNotIn("category", copying.CONTENT_FIELDS)

    def test_an_entry_has_no_course_teacher_or_grading_column(self):
        names = {f.name for f in models.LibraryEntry._meta.get_fields()}
        self.assertFalse(
            names & {"course", "teacher", "session", "due_date", "category", "status"}
        )


@flags_on
class CopyInTests(_Library):
    def test_a_member_copies_in_their_own_assignment(self):
        response = self.copy_in(self.t1, [self.a1.pk])
        self.assertEqual(response.status_code, 200, response.content[:400])
        result = body(response)["results"][0]
        entry = models.LibraryEntry.objects.get(pk=result["entry_id"])
        self.assertEqual(entry.department_id, self.dept.pk)
        for name in copying.CONTENT_FIELDS:
            self.assertEqual(getattr(entry, name), getattr(self.a1, name), name)
        self.assertEqual(entry.version, 1)
        self.assertEqual(entry.added_by_id, self.t1.pk)
        tag = entry.tags().get()
        self.assertEqual(
            (tag.owner_type, tag.department_id), ("DEPARTMENT", self.dept.pk)
        )
        self.assertEqual(tag.name, "Fractions")
        event = AuditEvent.objects.get(action="LIBRARY_ADD", target_id=str(entry.pk))
        self.assertEqual(event.target_type, "LibraryEntry")
        self.assertEqual(event.metadata["assignment_id"], str(self.a1.pk))
        self.assertEqual(str(event.department_id), str(self.dept.pk))
        self.a1.refresh_from_db()
        self.assertEqual(self.a1.title, "Fractions quiz")

    def test_a_colleagues_assignment_cannot_be_copied_in(self):  # row 26
        response = self.copy_in(self.t1, [self.a2.pk, uuid.uuid4()])
        for result in body(response)["results"]:
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason_code"], copying.SOURCE_UNAVAILABLE)
            self.assertEqual(result["error"], copying.W8_SOURCE_UNAVAILABLE)
        self.assertFalse(models.LibraryEntry.objects.exists())

    def test_one_failure_never_stops_the_rest_and_a_repeat_gets_copy(self):
        response = self.copy_in(self.t1, [self.a2.pk, self.a1.pk])
        self.assertEqual([r["ok"] for r in body(response)["results"]], [False, True])
        again = body(self.copy_in(self.t1, [self.a1.pk]))["results"][0]
        self.assertEqual(again["title"], "Fractions quiz (copy)")
        self.assertEqual(body(response)["succeeded_count"], 1)

    def test_more_than_fifty_is_refused(self):
        ids = [uuid.uuid4() for _ in range(copying.BULK_LIMIT + 1)]
        response = self.copy_in(self.t1, ids)
        self.assertEqual(response.status_code, 400)
        self.assertIn(copying.W10_BULK_LIMIT, response.content.decode())

    def test_restricted_members_get_403_others_404(self):  # row 9
        restricted = self.copy_in(self.t3, [self.a1.pk])
        self.assertEqual(restricted.status_code, 403)
        self.assertEqual(error(restricted)["reason_code"], "DEPARTMENT_EDIT_RESTRICTED")
        self.assertIn(dept_wording.EDITING_OFF, restricted.content.decode())
        not_member = self.copy_in(self.t1, [self.a1.pk], dept=self.other_dept)
        outsider = self.copy_in(make_teacher(), [self.a1.pk])
        self.assertEqual((not_member.status_code, outsider.status_code), (404, 404))
        self.assertEqual(not_member.content, outsider.content)

    def test_student_data_never_reaches_the_library(self):  # row 15
        entry = self.entry()
        text = self.api(self.t2).get(self.detail_url(entry)).content.decode()
        self.assertNotIn(CANARY, text)
        self.assertNotIn(
            CANARY, str(models.LibraryEntry.objects.filter(pk=entry.pk).values()[0])
        )

    def test_copy_in_is_zero_credit(self):
        assert_operation_is_zero_credit(
            self, "library.add", lambda: self.copy_in(self.t1, [self.a1.pk])
        )

    def test_the_department_limit_applies(self):  # Q18, W15
        self.entry()
        with override_settings(LIBRARY_ENTRIES_PER_DEPARTMENT_LIMIT=1):
            result = body(self.copy_in(self.t2, [self.a2.pk]))["results"][0]
            created = self.api(self.t1).post(
                self.list_url(), self.new_entry_body(), format="json"
            )
        self.assertEqual(result["reason_code"], "LIBRARY_LIMIT_REACHED")
        self.assertEqual(created.status_code, 409)
        self.assertIn(
            "You've reached the limit of 1 assignments. Delete some, then try again.",
            created.content.decode(),
        )


@flags_on
class AddNewTests(_Library):
    def test_a_member_adds_a_new_entry(self):
        response = self.api(self.t2).post(
            self.list_url(),
            self.new_entry_body(department_id=str(self.other_dept.pk), version=9),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content[:400])
        entry = models.LibraryEntry.objects.get(pk=body(response)["id"])
        self.assertEqual(entry.department_id, self.dept.pk)  # row 27
        self.assertEqual(entry.version, 1)
        self.assertEqual(response["ETag"], '"1"')
        self.assertEqual(
            entry.added_by_name, f"{self.t2.first_name} {self.t2.last_name}".strip()
        )
        self.assertTrue(entry.raw_input_hash)

    def test_a_title_is_required(self):
        response = self.api(self.t2).post(
            self.list_url(), self.new_entry_body(title=" "), format="json"
        )
        self.assertEqual(response.status_code, 400)


@flags_on
class EditTests(_Library):
    def patch(self, user, entry, payload, if_match=None, url=None):
        headers = {} if if_match is None else {"HTTP_IF_MATCH": if_match}
        return self.api(user).patch(
            url or self.detail_url(entry), payload, format="json", **headers
        )

    def test_a_member_saves_with_if_match(self):
        entry = self.entry()
        response = self.patch(self.t2, entry, {"title": "Fractions, v2"}, '"1"')
        self.assertEqual(response.status_code, 200, response.content[:400])
        entry.refresh_from_db()
        self.assertEqual((entry.title, entry.version), ("Fractions, v2", 2))
        self.assertEqual(entry.last_edited_by_id, self.t2.pk)
        self.assertEqual(response["ETag"], '"2"')
        event = AuditEvent.objects.get(action="LIBRARY_EDIT")
        self.assertEqual(event.metadata["fields"], ["title"])
        self.assertNotIn("Fractions", str(event.metadata))

    def test_a_stale_save_is_412_and_none_is_428(self):
        entry = self.entry()
        self.patch(self.t2, entry, {"title": "A"}, '"1"')
        stale = self.patch(self.t1, entry, {"title": "B"}, '"1"')
        self.assertEqual(stale.status_code, 412, stale.content[:300])
        self.assertEqual(error(stale)["reason_code"], "LIBRARY_EDIT_CONFLICT")
        self.assertIn(
            "saved a newer version of this library assignment", stale.content.decode()
        )
        entry.refresh_from_db()
        when = entry.last_edited_at.astimezone(dt_timezone.utc)
        self.assertIn(  # owner answer B: UTC, as W6
            when.strftime("at %-I:%M %p UTC on %b %-d, %Y."), stale.content.decode()
        )
        self.assertEqual(
            error(stale)["params"]["time"], entry.last_edited_at.isoformat()
        )
        missing = self.patch(self.t1, entry, {"title": "B"})
        self.assertEqual(missing.status_code, 428)
        self.assertEqual(error(missing)["reason_code"], "LIBRARY_VERSION_REQUIRED")
        entry.refresh_from_db()
        self.assertEqual(entry.title, "A")

    def test_restricted_members_read_but_cannot_save(self):  # row 9
        entry = self.entry()
        self.assertEqual(self.api(self.t3).get(self.detail_url(entry)).status_code, 200)
        response = self.patch(self.t3, entry, {"title": "X"}, '"1"')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(error(response)["reason_code"], "DEPARTMENT_EDIT_RESTRICTED")

    def test_department_and_version_in_the_body_change_nothing(self):  # row 27
        entry = self.entry()
        self.patch(
            self.t1,
            entry,
            {"department_id": str(self.other_dept.pk), "version": 40, "title": "T"},
            '"1"',
        )
        entry.refresh_from_db()
        self.assertEqual((entry.department_id, entry.version), (self.dept.pk, 2))

    def test_the_school_admin_cannot_edit(self):  # Q12 A, LB4
        entry = self.entry()
        response = self.patch(
            self.admin, entry, {"title": "X"}, '"1"', url=self.admin_detail_url(entry)
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(error(response)["reason_code"], "LIBRARY_ADMIN_MAY_NOT_EDIT")

    def test_edit_is_zero_credit(self):
        entry = self.entry()
        assert_operation_is_zero_credit(
            self,
            "library.edit",
            lambda: self.patch(self.t1, entry, {"title": "Z"}, '"1"'),
        )


@flags_on
class DeleteTests(_Library):
    def test_the_teacher_who_added_it_removes_it(self):  # Q11 B
        entry = self.entry(self.t1)
        response = self.api(self.t1).delete(self.detail_url(entry))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(models.LibraryEntry.objects.exists())
        event = AuditEvent.objects.get(action="LIBRARY_DELETE")
        self.assertEqual(str(event.target_id), str(entry.pk))

    def test_another_member_may_not_remove_it(self):  # LB3
        entry = self.entry(self.t1)
        response = self.api(self.t2).delete(self.detail_url(entry))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(error(response)["reason_code"], "LIBRARY_DELETE_NOT_ALLOWED")
        self.assertTrue(models.LibraryEntry.objects.exists())

    def test_the_school_admin_removes_it(self):  # Q12 A
        entry = self.entry(self.t1)
        response = self.api(self.admin).delete(self.admin_detail_url(entry))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(models.LibraryEntry.objects.exists())

    def test_a_restricted_adder_may_not_remove_it(self):
        entry = self.entry(self.t1)
        membership = self.dept.memberships.get(teacher=self.t1)
        membership.can_edit = False
        membership.save()
        response = self.api(self.t1).delete(self.detail_url(entry))
        self.assertEqual(error(response)["reason_code"], "DEPARTMENT_EDIT_RESTRICTED")


@flags_on
class CopyOutTests(_Library):
    def test_a_member_copies_an_entry_into_their_course(self):
        entry = self.entry(self.t1)
        destination = make_course(self.t2)
        response = self.copy_out(self.t2, [entry], destination)
        self.assertEqual(response.status_code, 200, response.content[:400])
        result = body(response)["results"][0]
        self.assertTrue(result["ok"], result)
        new = Assignment.objects.get(pk=result["assignment_id"])
        self.assertEqual(new.course_id, destination.pk)
        self.assertEqual(new.status, AssignmentStatus.DRAFT)
        self.assertIsNone(new.due_date)
        for name in copying.CONTENT_FIELDS:
            self.assertEqual(getattr(new, name), getattr(entry, name), name)
        tag = Tag.objects.get(assignment_links__assignment=new)
        self.assertEqual(
            (tag.owner_type, tag.teacher_id), (OwnerType.TEACHER, self.t2.pk)
        )
        event = AuditEvent.objects.get(action="LIBRARY_COPY")
        self.assertEqual(event.metadata["direction"], "OUT")
        self.assertEqual(event.metadata["assignment_id"], str(new.pk))
        self.assertEqual(event.metadata["course_id"], str(destination.pk))

    def test_the_copy_and_the_entry_are_independent(self):  # BE-G-06
        entry = self.entry(self.t1)
        result = body(self.copy_out(self.t1, [entry], self.course1))["results"][0]
        new = Assignment.objects.get(pk=result["assignment_id"])
        questions = list(new.questions or [])
        questions[0]["question_text"] = "changed"
        new.questions = questions
        new.save()
        entry.refresh_from_db()
        self.assertEqual(entry.questions[0]["question_text"], "2+2?")

    def test_editing_the_entry_after_a_copy_out_leaves_the_copy_alone(self):
        # BE-G-06, the other direction: a library save never reaches a copy.
        entry = self.entry(self.t1)
        result = body(self.copy_out(self.t1, [entry], self.course1))["results"][0]
        new = Assignment.objects.get(pk=result["assignment_id"])
        before = (new.title, new.questions, new.instructions)
        changed = [dict(QUESTIONS[0], question_text="changed")]
        library_service.update_entry(
            entry,
            self.t1,
            expected_version=entry.version,
            fields={"title": "Renamed", "questions": changed},
        )
        entry.refresh_from_db()
        self.assertEqual(entry.title, "Renamed")
        new.refresh_from_db()
        self.assertEqual((new.title, new.questions, new.instructions), before)

    def test_a_copy_out_carries_nothing_from_the_sources_submissions(self):  # row 15
        # a1 is published, has a submission holding CANARY and was overridden.
        self.a1.status = AssignmentStatus.PUBLISHED
        self.a1.was_overridden = True
        self.a1.save()
        entry = self.entry(self.t1)
        destination = make_course(self.t2)
        result = body(self.copy_out(self.t2, [entry], destination))["results"][0]
        self.assertTrue(result["ok"], result)
        new = Assignment.objects.get(pk=result["assignment_id"])
        self.assertNotIn(CANARY, str(Assignment.objects.filter(pk=new.pk).values()[0]))
        self.assertFalse(StudentSubmission.objects.filter(assignment=new).exists())
        self.assertEqual(new.status, AssignmentStatus.DRAFT)
        self.assertFalse(new.was_overridden)
        self.assertIsNone(new.overridden_at)
        self.assertIsNone(new.scheduled_grading_at)

    def test_a_restricted_member_may_copy_out(self):  # FR-F-07
        entry = self.entry(self.t1)
        result = body(self.copy_out(self.t3, [entry], make_course(self.t3)))["results"][
            0
        ]
        self.assertTrue(result["ok"], result)

    def test_unreachable_course_and_unreadable_entry_fail_per_item(self):  # row 14
        entry = self.entry(self.t1)
        refused = body(self.copy_out(self.t2, [entry], self.course1))["results"][0]
        self.assertEqual(refused["reason_code"], copying.DESTINATION_REFUSED)
        self.assertEqual(refused["error"], copying.W9_DESTINATION_REFUSED)
        outsider = make_teacher()
        gone = body(
            self.copy_out(outsider, [entry, uuid.uuid4()], make_course(outsider))
        )
        for result in gone["results"]:
            self.assertEqual(result["reason_code"], copying.SOURCE_UNAVAILABLE)
        self.assertEqual(Assignment.objects.count(), 2)

    def test_a_removed_member_loses_the_library_at_once(self):
        entry = self.entry(self.t1)
        self.dept.memberships.filter(teacher=self.t2).delete()
        result = body(self.copy_out(self.t2, [entry], self.course2))["results"][0]
        self.assertEqual(result["reason_code"], copying.SOURCE_UNAVAILABLE)
        self.assertEqual(self.api(self.t2).get(self.list_url()).status_code, 404)

    def test_a_teacher_left_off_a_new_license_loses_it(self):  # row 29
        entry = self.entry(self.t1)
        SchoolCreditAllocation.objects.filter(user=self.t2).update(is_active=False)
        self.assertEqual(self.api(self.t2).get(self.detail_url(entry)).status_code, 404)

    def test_copy_out_is_zero_credit(self):
        entry = self.entry(self.t1)
        assert_operation_is_zero_credit(
            self,
            "library.copy_out",
            lambda: self.copy_out(self.t1, [entry], self.course1),
        )


@flags_on
class ReadTests(_Library):
    def test_members_list_entries_with_exact_fields(self):
        entry = self.entry()
        response = self.api(self.t3).get(self.list_url())
        self.assertEqual(response.status_code, 200)
        rows = body(response)
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        self.assertEqual([r["id"] for r in rows], [str(entry.pk)])
        self.assertEqual(
            set(rows[0]),
            {
                "id",
                "title",
                "assignment_type",
                "total_points",
                "question_count",
                "version",
                "added_by_name",
                "added_at",
                "last_edited_by_name",
                "last_edited_at",
                "tags",
            },
        )

    def test_no_teacher_or_student_data_in_any_response(self):  # row 16
        entry = self.entry()
        api = self.api(self.t2)
        text = (
            api.get(self.list_url()).content + api.get(self.detail_url(entry)).content
        ).decode()
        for canary in (self.t1.email, self.course1.name, self.student.email, CANARY):
            self.assertNotIn(canary, text)

    def test_nonmembers_other_schools_and_individuals_get_404(self):  # rows 3, 4, 7
        entry = self.entry()
        other_school, other_admin, _, (stranger, _x) = make_school_with_license()
        for user, url in (
            (self.t1, self.list_url(self.other_dept)),
            (stranger, self.list_url()),
            (make_teacher(), self.detail_url(entry)),
            (other_admin, self.admin_list_url()),
            (other_admin, self.admin_detail_url(entry)),
        ):
            with self.subTest(user=user.email, url=url):
                self.assertEqual(self.api(user).get(url).status_code, 404)

    def test_an_entry_of_another_department_is_404(self):
        entry = self.entry()
        add_member(self.other_dept, self.t1)
        response = self.api(self.t1).get(self.detail_url(entry, dept=self.other_dept))
        self.assertEqual(response.status_code, 404)

    def test_roles_are_checked_before_any_lookup(self):  # row 8
        entry = self.entry()
        student = make_student()
        for user, url in (
            (student, self.list_url()),
            (student, self.admin_list_url()),
            (self.admin, self.list_url()),
            (self.t1, self.admin_list_url()),
        ):
            with self.subTest(user=user.user_type, url=url):
                self.assertEqual(self.api(user).get(url).status_code, 403)
        self.assertEqual(
            self.copy_out(self.admin, [entry], self.course1).status_code, 403
        )


@flags_on
class SearchTests(_Library):
    """FR-F-13 (plan §7.2): the library list takes the lesson search filters
    (lessons.search) on the entry's own fields, inside the department."""

    def add(self, title, text="Plain.", tags=(), user=None):
        entry = library_service.create_entry(
            user or self.t1,
            self.dept,
            title=title,
            fields={"instructions": text, "raw_input": f"{title} {text}"},
        )
        for tag in tags:
            models.LibraryEntryTag.objects.create(entry=entry, tag=tag)
        return entry

    def ids(self, params, user=None, url=None):
        response = self.api(user or self.t2).get(url or self.list_url(), params)
        self.assertEqual(response.status_code, 200, response.content[:400])
        rows = body(response)
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        return [row["id"] for row in rows]

    def test_text_search_covers_title_then_text(self):
        in_text = self.add("Shapes", "Volcanoes erupt when pressure builds.")
        in_title = self.add("Volcanoes", "Mountains.")
        self.add("Rivers", "Water flows.")
        expected = [str(in_title.pk), str(in_text.pk)]
        self.assertEqual(self.ids({"q": "volcanoes"}), expected)
        self.assertEqual(self.ids({"q": "volc"}), [str(in_title.pk)])
        self.assertEqual(
            self.ids({"q": "volcanoes"}, self.admin, self.admin_list_url()), expected
        )
        # Question texts are searched; the stored keys and rubrics are not.
        asked = self.add("Sums")
        models.LibraryEntry.objects.filter(pk=asked.pk).update(
            questions=[{"question_text": "Name a glacier", "points": 5}]
        )
        self.assertEqual(self.ids({"q": "glacier"}), [str(asked.pk)])
        self.assertEqual(self.ids({"q": "question_text"}), [])
        for q in ('"unclosed', "a & | !", "-", "or or"):
            with self.subTest(q=q):
                self.assertEqual(
                    self.api(self.t2).get(self.list_url(), {"q": q}).status_code, 200
                )

    def test_subject_and_unit_tag_filters(self):
        subject = get_or_create_department_tag(
            self.t1, self.dept, TagType.SUBJECT, "Algebra"
        )[0]
        unit = get_or_create_department_tag(self.t1, self.dept, TagType.UNIT, "Unit 1")[
            0
        ]
        both = self.add("Both", tags=(subject, unit))
        only = self.add("Subject only", tags=(subject,))
        self.add("Untagged")
        self.assertEqual(
            set(self.ids({"tag_ids": [str(subject.pk)]})), {str(both.pk), str(only.pk)}
        )
        self.assertEqual(self.ids({"tag_ids": [str(unit.pk)]}), [str(both.pk)])
        self.assertEqual(
            self.ids({"tag_ids": [str(subject.pk), str(unit.pk)]}), [str(both.pk)]
        )

    def test_a_tag_from_outside_the_department_never_matches(self):
        mine = get_or_create_tag(self.t1, TagType.UNIT, "Fractions")[0]
        theirs = get_or_create_department_tag(
            self.t1, self.other_dept, TagType.UNIT, "Fractions"
        )[0]
        entry = self.add("Fractions")
        # Even a link forced past the service never makes a foreign tag match.
        for tag in (mine, theirs):
            models.LibraryEntryTag.objects.create(entry=entry, tag=tag)
            with self.subTest(owner=tag.owner_type):
                self.assertEqual(self.ids({"tag_ids": [str(tag.pk)]}), [])
        self.assertEqual(self.ids({"tag_ids": [str(uuid.uuid4())]}), [])

    def test_last_edited_date_filters(self):
        old = self.add("Old")
        new = self.add("New")
        long_ago = timezone.now() - datetime.timedelta(days=40)
        models.LibraryEntry.objects.filter(pk=old.pk).update(last_edited_at=long_ago)
        since = (timezone.now() - datetime.timedelta(days=7)).date().isoformat()
        self.assertEqual(self.ids({"edited_from": since}), [str(new.pk)])
        until = (long_ago + datetime.timedelta(days=1)).date().isoformat()
        self.assertEqual(self.ids({"edited_to": until}), [str(old.pk)])

    def test_bad_filters_are_400(self):
        for params in (
            {"edited_from": "yesterday"},
            {"edited_to": "2026-13-40"},
            {"q": "x" * 201},
            {"tag_ids": ["not-a-uuid"]},
            {"tag_ids": [str(uuid.uuid4()) for _ in range(11)]},
        ):
            with self.subTest(params=list(params)):
                response = self.api(self.t2).get(self.list_url(), params)
                self.assertEqual(response.status_code, 400, response.content[:300])

    def test_usable_at_four_hundred_entries(self):  # FR-F-13
        now = timezone.now()
        models.LibraryEntry.objects.bulk_create(
            models.LibraryEntry(
                department=self.dept,
                title=f"Entry {n}",
                instructions=f"Volcano {n}",
                raw_input_hash=f"{n:064d}",
                last_edited_at=now,
            )
            for n in range(400)
        )
        with CaptureQueriesContext(connection) as queries:
            response = self.api(self.t2).get(self.list_url(), {"q": "volcano"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body(response)["count"], 400)
        # One page's rows, never the department's: bounded by the page size.
        self.assertLessEqual(len(queries), 20 + 12)


@flags_on
class AdminAuthoringTests(_Library):
    def test_the_admin_reads_and_may_add_only_when_the_value_is_on(self):  # row 19
        self.entry()
        api = self.api(self.admin)
        self.assertEqual(api.get(self.admin_list_url()).status_code, 200)
        refused = api.post(self.admin_list_url(), self.new_entry_body(), format="json")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(error(refused)["reason_code"], "LIBRARY_ADMIN_MAY_NOT_ADD")
        self.assertIn(
            "School admins can't add assignments to the shared library.",
            refused.content.decode(),
        )
        self.dept.library_admin_may_author = True
        self.dept.save(update_fields=["library_admin_may_author"])
        created = api.post(self.admin_list_url(), self.new_entry_body(), format="json")
        self.assertEqual(created.status_code, 201, created.content[:300])

    def test_the_value_is_off_by_default(self):
        self.assertFalse(make_department(self.school).library_admin_may_author)


@flags_on
class RegistryTests(_Library):
    def test_count_move_and_delete(self):  # row 20
        self.entry()
        clash = models.LibraryEntry.objects.get()
        self.assertEqual(registry.counts(self.dept).get("library_entries"), 1)
        kind = next(k for k in registry.kinds() if k.key == "library_entries")
        # The target already holds an entry with the same title and content.
        models.LibraryEntry.objects.create(
            department=self.other_dept,
            title=clash.title,
            **{name: getattr(clash, name) for name in copying.CONTENT_FIELDS},
            added_by_name="x",
            last_edited_by_name="x",
            last_edited_at=clash.last_edited_at,
        )
        self.assertEqual(kind.move(self.dept, self.other_dept), 1)
        titles = sorted(
            models.LibraryEntry.objects.filter(department=self.other_dept).values_list(
                "title", flat=True
            )
        )
        self.assertEqual(titles, ["Fractions quiz", "Fractions quiz (copy)"])
        self.assertEqual(kind.delete(self.other_dept), 2)
        self.assertFalse(models.LibraryEntry.objects.exists())

    def test_the_move_and_the_delete_are_zero_credit(self):  # BE-D-06, FR-B-10
        self.entry()
        moved = assert_operation_is_zero_credit(
            self,
            "library.department_move",
            lambda: library_service.move_department_entries(self.dept, self.other_dept),
        )
        self.assertEqual(moved, 1)
        deleted = assert_operation_is_zero_credit(
            self,
            "library.delete",
            lambda: library_service.delete_department_entries(self.other_dept),
        )
        self.assertEqual(deleted, 1)


@override_settings(DEPARTMENTS_ENABLED=False)
class DarkTests(_Library):
    def test_every_route_is_dark_while_departments_are_off(self):
        unknown = APIClient().get("/api/v1/no-such-route")
        fake = uuid.uuid4()
        for user, method, url in (
            (self.t1, "get", self.list_url()),
            (self.t1, "post", f"{self.list_url()}/copy-in"),
            (self.t1, "get", f"{self.list_url()}/{fake}"),
            (self.t1, "post", "/api/v1/library/copy-out"),
            (self.admin, "get", self.admin_list_url()),
            (self.admin, "get", f"{self.admin_list_url()}/{fake}"),
        ):
            with self.subTest(url=url):
                response = getattr(self.api(user), method)(url)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.content, unknown.content)
