"""Tags on shared library assignments (owner go 2026-12-18): members set a
library entry's tags on save, as lessons do (`tag_ids` on PATCH and on the
add, now the school admin's POST only; no new route).

* `tag_ids` is the full new set; [] clears; leaving it out changes nothing.
  A tags-only save goes through If-Match and bumps the version.
* Allowed: this department's own SUBJECT, UNIT and LESSON tags. A LESSON tag
  being added must point at a published lesson of this department, visible
  to the actor; a link already on the entry is kept even if its tag is now
  hidden (as set_assignment_tags). Any other id (another department's, a
  teacher's, unknown, malformed) is the house 404.
* The cap is an assignment's (50, TOO_MANY_TAGS).
* Members who may edit (W10); the admin never edits (Q12 A) but adds with
  tags while `library_admin_may_author` is on. Members add by copy-in only
  (owner 2026-12-18), so the add cases here are the admin's.
* Zero credit; the audit records ids and counts only.
"""

import importlib
import uuid

from django.test import override_settings
from rest_framework.test import APIClient

from audit.models import AuditEvent
from billing.testing.zero_credit import assert_operation_is_zero_credit
from classrooms.tests_e2_fixtures import make_course
from lessons.tests_s6_department import _DeptWorld
from library.testing import make_entry
from library.tests_library import QUESTIONS
from tags.models import AssignmentTag, Tag, TagType
from tags.services import (
    MAX_TAGS_PER_ASSIGNMENT,
    get_or_create_department_tag,
    get_or_create_lesson_tag,
    get_or_create_tag,
)

models = importlib.import_module("library.models")
lesson_service = importlib.import_module("lessons.service")

all_on = override_settings(
    LESSONS_ENABLED=True, DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True
)


def body(response):
    payload = response.json()
    return payload.get("data", payload)


def reason(response):
    return response.json()["error"]["field_errors"]["reason_code"]


@all_on
class EntryTagsTests(_DeptWorld):
    def setUp(self):
        super().setUp()
        self.subject = get_or_create_department_tag(
            self.editor, self.dept, TagType.SUBJECT, "Maths"
        )[0]
        self.unit = get_or_create_department_tag(
            self.editor, self.dept, TagType.UNIT, "Fractions"
        )[0]
        self.entry = make_entry(
            self.dept,
            self.editor,
            title="Ratios warm-up",
            instructions="Answer all.",
            raw_input="1. 2:4?",
        )

    # --- helpers --------------------------------------------------------------

    def api(self, user):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def list_url(self):
        return f"/api/v1/departments/{self.dept.pk}/library"

    def detail_url(self, entry=None):
        return f"{self.list_url()}/{(entry or self.entry).pk}"

    def admin_add(self, title, tag_ids):
        """The school admin's add (authoring on) with valid content: members
        add by copy-in only since 2026-12-18."""
        if not self.dept.library_admin_may_author:
            self.dept.library_admin_may_author = True
            self.dept.save(update_fields=["library_admin_may_author"])
        return self.api(self.admin).post(
            self.admin_list_url(),
            {
                "title": title,
                "questions": QUESTIONS,
                "question_count": 1,
                "total_points": 10,
                "assignment_type": "OBJECTIVE",
                "tag_ids": [str(t) for t in tag_ids],
            },
            format="json",
        )

    def admin_list_url(self):
        return f"/api/v1/school-admin/departments/{self.dept.pk}/library"

    def patch(self, user, tag_ids, version=None, entry=None, url=None, **extra):
        entry = entry or self.entry
        if version is None:
            entry.refresh_from_db()
            version = entry.version
        return self.api(user).patch(
            url or self.detail_url(entry),
            {"tag_ids": [str(t) for t in tag_ids], **extra},
            format="json",
            HTTP_IF_MATCH='"%d"' % version,
        )

    def tag_ids(self, entry=None):
        return set(
            models.LibraryEntryTag.objects.filter(
                entry=entry or self.entry
            ).values_list("tag_id", flat=True)
        )

    def published_lesson_tag(self, title="Equivalent fractions"):
        lesson = self.make(title=title)
        return lesson, get_or_create_lesson_tag(self.dept, self.editor, lesson.pk)[0]

    # --- set, replace, clear --------------------------------------------------

    def test_set_replace_and_clear(self):
        response = self.patch(self.editor2, [self.subject.pk, self.unit.pk])
        self.assertEqual(response.status_code, 200, response.content[:400])
        self.assertEqual(self.tag_ids(), {self.subject.pk, self.unit.pk})
        self.assertEqual(
            {t["id"] for t in body(response)["tags"]},
            {str(self.subject.pk), str(self.unit.pk)},
        )
        self.assertEqual(response["ETag"], '"2"')  # a tags-only save bumps it

        self.assertEqual(self.patch(self.editor2, [self.unit.pk]).status_code, 200)
        self.assertEqual(self.tag_ids(), {self.unit.pk})

        self.assertEqual(self.patch(self.editor2, []).status_code, 200)
        self.assertEqual(self.tag_ids(), set())
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.version, 4)

    def test_leaving_tag_ids_out_changes_no_tag(self):
        self.patch(self.editor, [self.subject.pk])
        response = self.api(self.editor).patch(
            self.detail_url(), {"title": "Renamed"}, format="json", HTTP_IF_MATCH='"2"'
        )
        self.assertEqual(response.status_code, 200, response.content[:400])
        self.assertEqual(self.tag_ids(), {self.subject.pk})

    def test_the_admins_add_takes_tag_ids(self):
        response = self.admin_add("Tagged", [self.subject.pk])
        self.assertEqual(response.status_code, 201, response.content[:400])
        entry = models.LibraryEntry.objects.get(pk=body(response)["id"])
        self.assertEqual(self.tag_ids(entry), {self.subject.pk})

    # --- what may be set ------------------------------------------------------

    def test_another_departments_tag_is_404(self):
        theirs = get_or_create_department_tag(
            self.outsider, self.other_dept, TagType.SUBJECT, "Physics"
        )[0]
        response = self.patch(self.editor, [self.subject.pk, theirs.pk])
        self.assertEqual(response.status_code, 404, response.content[:400])
        self.assertEqual(self.tag_ids(), set())
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.version, 1)
        added = self.admin_add("X", [theirs.pk])
        self.assertEqual(added.status_code, 404, added.content[:400])
        self.assertFalse(models.LibraryEntry.objects.filter(title="X").exists())

    def test_a_teachers_tag_unknown_and_malformed_ids_are_404(self):
        mine = get_or_create_tag(self.editor, TagType.UNIT, "Fractions")[0]
        for tag_id in (mine.pk, uuid.uuid4(), "not-a-uuid"):
            with self.subTest(tag_id=tag_id):
                response = self.patch(self.editor, [tag_id])
                self.assertEqual(response.status_code, 404, response.content[:400])
                self.assertNotIn(str(tag_id), response.content.decode())
        self.assertEqual(self.tag_ids(), set())

    def test_a_published_own_department_lesson_tag_is_allowed(self):
        _, tag = self.published_lesson_tag()
        response = self.patch(self.editor2, [tag.pk])
        self.assertEqual(response.status_code, 200, response.content[:400])
        self.assertEqual(self.tag_ids(), {tag.pk})

    def test_a_lesson_tag_of_a_draft_is_404(self):
        lesson, tag = self.published_lesson_tag()
        lesson_service.update_lesson(
            lesson, self.editor, expected_version=lesson.version, status="DRAFT"
        )
        for actor in (self.editor2, self.editor):  # the creator too: not published
            with self.subTest(actor=actor.pk):
                response = self.patch(actor, [tag.pk])
                self.assertEqual(response.status_code, 404, response.content[:400])
        self.assertEqual(self.tag_ids(), set())

    def test_another_departments_lesson_tag_is_404(self):
        lesson = self.make(owner=self.other_dept, actor=self.outsider, title="Waves")
        tag = get_or_create_lesson_tag(self.other_dept, self.outsider, lesson.pk)[0]
        response = self.patch(self.editor, [tag.pk])
        self.assertEqual(response.status_code, 404, response.content[:400])

    def test_a_hidden_link_already_there_is_kept(self):
        lesson, tag = self.published_lesson_tag()
        self.patch(self.editor, [tag.pk])
        lesson_service.update_lesson(
            lesson, self.editor, expected_version=lesson.version, status="DRAFT"
        )
        # editor2 cannot see the tag now (not the lesson's creator), but a
        # save that keeps it, or names no tags, leaves the link in place.
        response = self.patch(self.editor2, [tag.pk, self.subject.pk])
        self.assertEqual(response.status_code, 200, response.content[:400])
        self.assertEqual(self.tag_ids(), {tag.pk, self.subject.pk})
        self.assertNotIn(str(tag.pk), {t["id"] for t in body(response)["tags"]})

    def test_over_the_cap_is_refused(self):
        ids = [uuid.uuid4() for _ in range(MAX_TAGS_PER_ASSIGNMENT + 1)]
        response = self.patch(self.editor, ids)
        self.assertEqual(response.status_code, 400, response.content[:400])
        self.assertEqual(reason(response), "TOO_MANY_TAGS")
        added = self.admin_add("Many", ids)
        self.assertEqual(added.status_code, 400, added.content[:400])
        self.assertEqual(reason(added), "TOO_MANY_TAGS")

    # --- who --------------------------------------------------------------------

    def test_a_restricted_member_is_403(self):
        response = self.patch(self.reader, [self.subject.pk])
        self.assertEqual(response.status_code, 403, response.content[:400])
        self.assertEqual(reason(response), "DEPARTMENT_EDIT_RESTRICTED")
        self.assertEqual(self.tag_ids(), set())

    def test_the_admins_patch_is_still_refused(self):
        url = f"{self.admin_list_url()}/{self.entry.pk}"
        response = self.patch(self.admin, [self.subject.pk], url=url)
        self.assertEqual(response.status_code, 403, response.content[:400])
        self.assertEqual(reason(response), "LIBRARY_ADMIN_MAY_NOT_EDIT")
        self.assertEqual(self.tag_ids(), set())

    def test_the_admin_adds_with_tags_while_authoring_is_on(self):
        response = self.admin_add("By the admin", [self.unit.pk])
        self.assertEqual(response.status_code, 201, response.content[:400])
        entry = models.LibraryEntry.objects.get(pk=body(response)["id"])
        self.assertEqual(self.tag_ids(entry), {self.unit.pk})

    def test_a_stale_if_match_with_tags_is_412(self):
        self.patch(self.editor, [self.subject.pk])
        response = self.patch(self.editor2, [self.unit.pk], version=1)
        self.assertEqual(response.status_code, 412, response.content[:400])
        self.assertEqual(reason(response), "LIBRARY_EDIT_CONFLICT")
        self.assertEqual(self.tag_ids(), {self.subject.pk})

    # --- the tags at work -------------------------------------------------------

    def test_search_by_a_newly_set_tag_finds_the_entry(self):
        self.patch(self.editor, [self.unit.pk])
        response = self.api(self.editor2).get(
            self.list_url(), {"tag_ids": [str(self.unit.pk)]}
        )
        self.assertEqual(response.status_code, 200, response.content[:400])
        rows = body(response)
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        self.assertEqual([row["id"] for row in rows], [str(self.entry.pk)])

    def test_copy_out_carries_the_new_tags(self):
        self.patch(self.editor, [self.unit.pk])
        course = make_course(self.editor2, "Algebra")
        response = self.api(self.editor2).post(
            "/api/v1/library/copy-out",
            {"entry_ids": [str(self.entry.pk)], "course_id": str(course.pk)},
            format="json",
        )
        result = body(response)["results"][0]
        self.assertTrue(result["ok"], response.content[:400])
        names = set(
            AssignmentTag.objects.filter(
                assignment_id=result["assignment_id"]
            ).values_list("tag__name", flat=True)
        )
        self.assertEqual(names, {"Fractions"})

    def test_zero_credit(self):
        assert_operation_is_zero_credit(
            self, "library.edit", lambda: self.patch(self.editor, [self.subject.pk])
        )
        assert_operation_is_zero_credit(
            self,
            "library.add",
            lambda: self.admin_add("Zero", [self.unit.pk]),
        )

    def test_the_audit_records_ids_and_counts_only(self):
        self.patch(self.editor, [self.subject.pk, self.unit.pk])
        edit = AuditEvent.objects.get(action="LIBRARY_EDIT")
        self.assertEqual(edit.metadata["fields"], ["tags"])
        self.assertEqual(edit.metadata["tag_count"], 2)
        self.admin_add("Audited", [self.unit.pk])
        add = AuditEvent.objects.filter(action="LIBRARY_ADD").latest("occurred_at")
        self.assertEqual(add.metadata["tag_count"], 1)
        for event in (edit, add):
            text = str(event.metadata)
            for name in ("Maths", "Fractions", "Audited"):
                self.assertNotIn(name, text)
        self.assertTrue(Tag.objects.filter(pk=self.unit.pk).exists())
