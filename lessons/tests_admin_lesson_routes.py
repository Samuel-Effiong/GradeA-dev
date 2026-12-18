"""The school admin's department lesson search and download (owner go
2026-12-18).

GET /school-admin/departments/{id}/lessons/search runs GET /lessons/search's
filters, rows and pagination over that one department: its published
lessons and the admin's own drafts (Q16 B). A hidden department LESSON tag
(its lesson went back to draft) matches nothing, as in library search.

GET /school-admin/departments/{id}/lessons/{pk}/download is GET
/lessons/{pk}/download for a lesson the admin reaches as on the admin read
route: another author's draft, a personal lesson, or another department or
school is the house 404. Both are dark unless LESSONS_ENABLED and
DEPARTMENTS_ENABLED are on; a teacher or member on the admin prefix is 403.
"""

import importlib
import io
import uuid
import zipfile
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from assignments.pdf_renderer import PDFRendererBusy
from audit.models import AuditEvent
from billing.testing.zero_credit import assert_operation_is_zero_credit
from lessons import wording
from lessons.tests_s6_department import NOT_FOUND, _DeptWorld, all_on, client, rows_of

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")
tag_services = importlib.import_module("tags.services")
export_views = importlib.import_module("lessons.export_views")

FAKE_PDF = b"%PDF-1.7 fake lesson"


def search_url(department):
    return reverse(
        "admin-department-lesson-search", kwargs={"department_id": department.pk}
    )


def download_url(department, lesson_id, file_type=None):
    url = reverse(
        "admin-department-lesson-download",
        kwargs={"department_id": department.pk, "pk": lesson_id},
    )
    return url if file_type is None else f"{url}?file_type={file_type}"


def ids(case, response):
    case.assertEqual(response.status_code, 200, response.content[:400])
    return {row["id"] for row in rows_of(response)}


class _AdminWorld(_DeptWorld):
    def setUp(self):
        super().setUp()
        cache.clear()

    def render_pdf(self, **kwargs):
        kwargs.setdefault("return_value", FAKE_PDF)
        return mock.patch.object(export_views, "render_lesson_pdf", **kwargs)


@all_on
class AdminSearchTests(_AdminWorld):
    def test_the_admin_finds_the_departments_lessons_and_own_drafts(self):
        published = self.make(title="Fractions")
        own_draft = self.make(title="Fraction drill", actor=self.admin, publish=False)
        self.make(title="Fraction notes", actor=self.editor2, publish=False)
        self.make(title="Fraction lab", owner=self.other_dept, actor=self.outsider)
        self.make(title="Fraction home", owner=self.editor)
        found = ids(self, client(self.admin).get(search_url(self.dept)))
        self.assertEqual(found, {str(published.pk), str(own_draft.pk)})

    def test_the_department_filter_holds(self):  # the plant
        mine = self.make(title="Maths one")
        other = self.make(
            title="Science one", owner=self.other_dept, actor=self.outsider
        )
        self.assertEqual(
            ids(self, client(self.admin).get(search_url(self.dept))), {str(mine.pk)}
        )
        self.assertEqual(
            ids(self, client(self.admin).get(search_url(self.other_dept))),
            {str(other.pk)},
        )

    def test_the_lesson_search_filters_apply(self):
        algebra = self.make(title="Algebra basics")
        self.make(title="Geometry basics")
        draft = self.make(title="Algebra draft", actor=self.admin, publish=False)
        api = client(self.admin)
        self.assertEqual(
            ids(self, api.get(search_url(self.dept), {"q": "algebra"})),
            {str(algebra.pk), str(draft.pk)},
        )
        self.assertEqual(
            ids(self, api.get(search_url(self.dept), {"status": "DRAFT"})),
            {str(draft.pk)},
        )
        refused = api.get(search_url(self.dept), {"status": "LOST"})
        self.assertEqual(refused.status_code, 400, refused.content[:300])

    def test_rows_and_pagination_match_lesson_search(self):
        for n in range(3):
            self.make(title=f"Lesson {n}")
        response = client(self.admin).get(search_url(self.dept), {"page_size": 2})
        self.assertEqual(response.status_code, 200, response.content[:300])
        rows = rows_of(response)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["department_id"], str(self.dept.pk))
        self.assertIn("excerpt", rows[0])

    def test_scope_and_department_id_are_not_filters_here(self):
        mine = self.make(title="Maths one")
        self.make(title="Science one", owner=self.other_dept, actor=self.outsider)
        found = ids(
            self,
            client(self.admin).get(
                search_url(self.dept),
                {"scope": "mine", "department_id": str(self.other_dept.pk)},
            ),
        )
        self.assertEqual(found, {str(mine.pk)})

    def test_a_hidden_lesson_tag_matches_nothing(self):
        pointed = self.make(title="Ratios")
        tag, _ = tag_services.get_or_create_lesson_tag(
            self.dept, self.editor, pointed.pk
        )
        tagged = self.make(title="Ratio practice")
        # By hand: the lesson service refuses a LESSON tag on a lesson (C3,
        # Q2 A), so this row stands for one that got there anyway; the
        # search must still hide a tag its viewer may not see.
        models.LessonTag.objects.create(lesson=tagged, tag=tag)
        api = client(self.admin)
        shown = ids(self, api.get(search_url(self.dept), {"tag_ids": [str(tag.pk)]}))
        self.assertEqual(shown, {str(tagged.pk)})
        service.update_lesson(pointed, self.editor, expected_version=2, status="DRAFT")
        hidden = ids(self, api.get(search_url(self.dept), {"tag_ids": [str(tag.pk)]}))
        self.assertEqual(hidden, set())

    def test_another_school_or_an_unknown_department_is_404(self):
        self.make()
        for url in (
            search_url(self.far_dept),
            reverse(
                "admin-department-lesson-search",
                kwargs={"department_id": uuid.uuid4()},
            ),
            reverse("admin-department-lesson-search", kwargs={"department_id": "nope"}),
        ):
            with self.subTest(url=url):
                response = client(self.admin).get(url)
                self.assertEqual(response.status_code, 404, response.content[:300])
                self.assertIn(NOT_FOUND, response.content.decode())
        far = client(self.far_admin).get(search_url(self.dept))
        self.assertEqual(far.status_code, 404, far.content[:300])

    def test_teachers_and_members_are_403_and_anonymous_401(self):
        for user in (self.editor, self.reader, self.outsider, self.individual):
            with self.subTest(user=user.pk):
                response = client(user).get(search_url(self.dept))
                self.assertEqual(response.status_code, 403, response.content[:300])
        anonymous = APIClient().get(search_url(self.dept))
        self.assertEqual(anonymous.status_code, 401)

    def test_search_is_not_caught_by_the_admin_detail_route(self):
        response = client(self.admin).get(search_url(self.dept))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIsInstance(rows_of(response), list)


@all_on
class AdminDownloadTests(_AdminWorld):
    def test_the_admin_downloads_a_pdf_and_a_word_file(self):
        lesson = self.make(title="Fractions, week 3")
        api = client(self.admin)
        with self.render_pdf() as render:
            pdf = api.get(download_url(self.dept, lesson.pk, "pdf"))
            default = api.get(download_url(self.dept, lesson.pk))
        self.assertEqual(pdf.status_code, 200, pdf.content[:300])
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertEqual(b"".join(pdf.streaming_content), FAKE_PDF)
        self.assertIn('filename="Fractions week 3.pdf"', pdf["Content-Disposition"])
        self.assertEqual(default["Content-Type"], "application/pdf")
        self.assertEqual(render.call_count, 1)  # the second came from the cache
        docx = api.get(download_url(self.dept, lesson.pk, "docx"))
        self.assertEqual(docx.status_code, 200, docx.content[:300])
        self.assertTrue(
            zipfile.is_zipfile(io.BytesIO(b"".join(docx.streaming_content)))
        )

    def test_the_admins_own_draft_downloads(self):
        draft = self.make(actor=self.admin, publish=False)
        response = client(self.admin).get(download_url(self.dept, draft.pk, "docx"))
        self.assertEqual(response.status_code, 200, response.content[:300])

    def test_a_lesson_the_admin_cannot_reach_is_404_and_nothing_renders(self):
        theirs = self.make(actor=self.editor2, publish=False)
        personal = self.make(owner=self.editor)
        elsewhere = self.make(owner=self.other_dept, actor=self.outsider)
        far = self.make(owner=self.far_dept, actor=self.far_teacher)
        api = client(self.admin)
        cases = {
            "another author's draft": download_url(self.dept, theirs.pk),
            "personal": download_url(self.dept, personal.pk),
            "another department": download_url(self.dept, elsewhere.pk),
            "the right lesson, the wrong department": download_url(
                self.other_dept, self.make().pk
            ),
            "another school": download_url(self.far_dept, far.pk),
            "unknown": download_url(self.dept, uuid.uuid4()),
            "malformed": download_url(self.dept, "not-a-uuid"),
            "bad file_type too": download_url(self.dept, theirs.pk, "txt"),
        }
        with self.render_pdf() as render, mock.patch.object(
            export_views, "render_lesson_docx"
        ) as render_docx:
            for label, url in cases.items():
                with self.subTest(case=label):
                    response = api.get(url)
                    self.assertEqual(response.status_code, 404, response.content[:300])
                    self.assertIn(NOT_FOUND, response.content.decode())
        render.assert_not_called()
        render_docx.assert_not_called()
        far_admin = client(self.far_admin).get(download_url(self.dept, self.make().pk))
        self.assertEqual(far_admin.status_code, 404)

    def test_a_bad_file_type_is_400_and_nothing_renders(self):
        lesson = self.make()
        with self.render_pdf() as render:
            for value in ("txt", "", "PDF"):
                with self.subTest(file_type=value):
                    response = client(self.admin).get(
                        download_url(self.dept, lesson.pk, value)
                    )
                    self.assertEqual(response.status_code, 400, response.content[:300])
        render.assert_not_called()
        self.assertFalse(AuditEvent.objects.filter(action="DATA_EXPORT").exists())

    def test_busy_is_503_with_retry_after(self):
        lesson = self.make()
        with self.render_pdf(side_effect=PDFRendererBusy("full")):
            response = client(self.admin).get(download_url(self.dept, lesson.pk))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "5")
        self.assertIn(wording.PDF_BUSY, response.content.decode())
        self.assertFalse(AuditEvent.objects.filter(action="DATA_EXPORT").exists())

    def test_download_is_zero_credit(self):
        lesson = self.make()
        api = client(self.admin)
        with self.render_pdf():
            pdf = assert_operation_is_zero_credit(
                self,
                "lesson.export",
                lambda: api.get(download_url(self.dept, lesson.pk, "pdf")),
            )
        docx = assert_operation_is_zero_credit(
            self,
            "lesson.export",
            lambda: api.get(download_url(self.dept, lesson.pk, "docx")),
        )
        self.assertEqual((pdf.status_code, docx.status_code), (200, 200))

    def test_each_download_is_recorded_with_counts_only(self):
        lesson = self.make(title="Secret title")
        with self.render_pdf():
            client(self.admin).get(download_url(self.dept, lesson.pk))
        client(self.admin).get(download_url(self.dept, lesson.pk, "docx"))
        events = AuditEvent.objects.filter(action="DATA_EXPORT", target_type="Lesson")
        self.assertEqual(events.count(), 2)
        for event in events:
            self.assertEqual(str(event.target_id), str(lesson.pk))
            self.assertEqual(str(event.actor_id), str(self.admin.pk))
            self.assertEqual(event.metadata["file_count"], 1)
            self.assertNotIn("Secret", str(event.metadata))

    def test_teachers_and_members_are_403(self):
        lesson = self.make()
        for user in (self.editor, self.reader, self.individual):
            with self.subTest(user=user.pk):
                response = client(user).get(download_url(self.dept, lesson.pk))
                self.assertEqual(response.status_code, 403, response.content[:300])


class DarkTests(_AdminWorld):
    def test_both_routes_are_dark_unless_lessons_and_departments_are_on(self):
        with all_on:
            lesson = self.make()
        unknown = APIClient().get("/api/v1/no-such-route")
        for flags in (
            {"LESSONS_ENABLED": False, "DEPARTMENTS_ENABLED": True},
            {"LESSONS_ENABLED": True, "DEPARTMENTS_ENABLED": False},
        ):
            with self.subTest(flags=flags), override_settings(**flags):
                for url in (
                    search_url(self.dept),
                    download_url(self.dept, lesson.pk),
                ):
                    response = client(self.admin).get(url)
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.content, unknown.content)
