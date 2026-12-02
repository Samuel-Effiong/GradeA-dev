"""S2 + S5 views (D/F2): upload a lesson file, export a lesson as PDF or Word.

Upload (BE-D-02, BE-D-03, Q2 A): POST /lessons/upload with one PDF or Word
file makes a DRAFT lesson with source UPLOAD, read without AI, inside the
zero-credit scope `lesson.create_upload`. Pictures are not imported; the
reply says so with W21. The request size cap runs before anything is read.

Export (BE-D-09, Q3 B, Q17 A): GET /lessons/{pk}/download?file_type=pdf|docx
(one endpoint, owner 2 Dec 2026; PDF by default), for a lesson the teacher may read (`lessons.access`), any
other id the house 404 with no render started (P0 row 17). The PDF renders
in the web process, cache-first on (lesson id, version); when the shared
renderer is full the answer is 503 with Retry-After and W19. Each export
records DATA_EXPORT (FR-A-01) with counts only, inside `lesson.export`.

Every route is dark while LESSONS_ENABLED is off, and teachers only.
"""

import importlib
import io
import uuid
import zipfile
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from rest_framework.test import APIClient

from assignments.pdf_renderer import PDFRendererBusy
from audit.models import AuditEvent
from billing.testing.zero_credit import assert_operation_is_zero_credit
from lessons import wording
from lessons.tests_text_extract import PNG_1PX, docx_bytes, pdf_bytes
from tags._c1_test_fixtures import World, data, envelope

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")
export_views = importlib.import_module("lessons.export_views")

flags_on = override_settings(LESSONS_ENABLED=True)
FAKE_PDF = b"%PDF-1.7 fake lesson"


def word_file(name="Photosynthesis.docx", pictures=0):
    def build(document):
        document.add_heading("Photosynthesis", level=1)
        document.add_paragraph("Plants make food from light.")
        for _ in range(pictures):
            document.add_picture(io.BytesIO(PNG_1PX))

    return SimpleUploadedFile(
        name,
        docx_bytes(build),
        content_type=(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
    )


def doc(text):
    return {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


class _World(TestCase):
    def setUp(self):
        self.w = World().build()
        self.teacher = self.w.teacher
        cache.clear()

    def client_for(self, user):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def upload(self, user=None, **body):
        body.setdefault("file", word_file())
        return self.client_for(user or self.teacher).post(
            reverse("lesson-upload"), body, format="multipart"
        )

    def make(self, title="Photosynthesis", teacher=None, text="Plants make food."):
        return service.create_lesson(
            teacher or self.teacher,
            title=title,
            content=doc(text),
            source=models.LessonSource.UPLOAD,
        )


@flags_on
class UploadTests(_World):
    def test_a_word_file_becomes_a_draft_lesson(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201, response.content[:400])
        body = data(response)
        lesson = models.Lesson.objects.get(pk=body["id"])
        self.assertEqual(lesson.teacher, self.teacher)
        self.assertEqual(lesson.source, models.LessonSource.UPLOAD)
        self.assertEqual(lesson.status, models.LessonStatus.DRAFT)
        self.assertEqual(lesson.title, "Photosynthesis")  # the file's name
        self.assertIn("Plants make food from light.", lesson.content_text)
        kinds = {node["type"] for node in lesson.content["content"]}
        self.assertIn("heading", kinds)
        self.assertEqual(response["ETag"], '"1"')
        self.assertEqual(body["pictures_dropped"], 0)
        self.assertIsNone(body["notice"])

    def test_upload_is_not_caught_by_the_lesson_detail_route(self):
        # lessons/{pk} accepts any segment; "upload" must reach its own view.
        url = reverse("lesson-upload")
        self.assertEqual(url, "/api/v1/lessons/upload")
        self.assertEqual(resolve(url).url_name, "lesson-upload")
        # A GET reaches the upload view (POST only: 405), not lesson-detail,
        # which would answer the house 404 for the id "upload".
        self.assertEqual(self.client_for(self.teacher).get(url).status_code, 405)

    def test_a_title_given_with_the_file_is_used(self):
        response = self.upload(title="  Week 3: plants ")
        self.assertEqual(data(response)["title"], "Week 3: plants")

    def test_a_pdf_is_accepted(self):
        def build(page, _):
            page.insert_text((72, 80), "Cells divide.", fontsize=11)

        file = SimpleUploadedFile("cells.pdf", pdf_bytes(build), "application/pdf")
        response = self.upload(file=file)
        self.assertEqual(response.status_code, 201, response.content[:400])
        self.assertEqual(data(response)["title"], "cells")

    def test_pictures_are_not_imported_and_the_reply_says_so(self):  # W21
        response = self.upload(file=word_file(pictures=2))
        self.assertEqual(response.status_code, 201, response.content[:400])
        body = data(response)
        self.assertEqual(body["pictures_dropped"], 2)
        self.assertEqual(body["notice"], wording.PICTURES_NOT_IMPORTED)

    def test_a_file_that_is_not_pdf_or_word_is_refused_with_w3(self):
        file = SimpleUploadedFile("notes.docx", b"just some text", "text/plain")
        response = self.upload(file=file)
        self.assertEqual(envelope(response)["reason_code"], "FILE_TYPE_UNSUPPORTED")
        self.assertIn(wording.FILE_TYPE_UNSUPPORTED, response.content.decode())
        self.assertFalse(models.Lesson.objects.exists())

    def test_a_scan_is_refused_with_w5_and_nothing_is_made(self):
        def build(page, _):
            page.insert_image(page.rect, stream=PNG_1PX)

        file = SimpleUploadedFile("scan.pdf", pdf_bytes(build), "application/pdf")
        response = self.upload(file=file)
        self.assertEqual(envelope(response)["reason_code"], "LESSON_FILE_NO_TEXT")
        self.assertIn(wording.FILE_NO_TEXT, response.content.decode())
        self.assertFalse(models.Lesson.objects.exists())

    def test_no_file_is_a_field_error(self):
        response = self.client_for(self.teacher).post(
            reverse("lesson-upload"), {}, format="multipart"
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertFalse(models.Lesson.objects.exists())

    def test_a_request_over_the_cap_is_refused_before_it_is_read(self):
        with override_settings(UPLOAD_REQUEST_MAX_BYTES=100), mock.patch(
            "lessons.upload_views.extract_lesson"
        ) as extract:
            response = self.upload()
        self.assertEqual(response.status_code, 413, response.content[:300])
        extract.assert_not_called()

    def test_the_lesson_limit_applies(self):
        with override_settings(LESSONS_PER_OWNER_LIMIT=1):
            self.make()
            response = self.upload()
        self.assertEqual(envelope(response)["reason_code"], "LESSON_LIMIT_REACHED")

    def test_upload_is_zero_credit(self):  # BE-D-03
        response = assert_operation_is_zero_credit(
            self, "lesson.create_upload", lambda: self.upload()
        )
        self.assertEqual(response.status_code, 201, response.content[:300])

    def test_only_teachers_may_upload(self):
        for user in (self.w.student, self.w.school_admin):
            with self.subTest(user=user.user_type):
                self.assertEqual(self.upload(user=user).status_code, 403)
        self.assertFalse(models.Lesson.objects.exists())


def download_url(pk, file_type):
    url = reverse("lesson-download", kwargs={"pk": pk})
    return f"{url}?file_type={file_type}"


@flags_on
class ExportTests(_World):
    def pdf_url(self, lesson_or_id):
        pk = getattr(lesson_or_id, "pk", lesson_or_id)
        return download_url(pk, "pdf")

    def docx_url(self, lesson_or_id):
        pk = getattr(lesson_or_id, "pk", lesson_or_id)
        return download_url(pk, "docx")

    def render_pdf(self, **kwargs):
        kwargs.setdefault("return_value", FAKE_PDF)
        return mock.patch.object(export_views, "render_lesson_pdf", **kwargs)

    def test_the_pdf_is_downloaded_with_the_lesson_title(self):
        lesson = self.make(title="Plants, week 3")
        with self.render_pdf() as render:
            response = self.client_for(self.teacher).get(self.pdf_url(lesson))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(b"".join(response.streaming_content), FAKE_PDF)
        self.assertIn('filename="Plants week 3.pdf"', response["Content-Disposition"])
        render.assert_called_once_with("Plants, week 3", lesson.content)

    def test_the_word_file_is_downloaded(self):
        lesson = self.make()
        response = self.client_for(self.teacher).get(self.docx_url(lesson))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        payload = b"".join(response.streaming_content)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(payload)))
        self.assertIn('filename="Photosynthesis.docx"', response["Content-Disposition"])

    def test_no_file_type_sends_the_pdf(self):
        lesson = self.make()
        with self.render_pdf():
            response = self.client_for(self.teacher).get(
                reverse("lesson-download", kwargs={"pk": lesson.pk})
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(b"".join(response.streaming_content), FAKE_PDF)

    def test_any_other_file_type_is_400_and_nothing_renders(self):
        lesson = self.make()
        api = self.client_for(self.teacher)
        with self.render_pdf() as render, mock.patch.object(
            export_views, "render_lesson_docx"
        ) as render_docx:
            for value in ("txt", "", "PDF"):
                with self.subTest(file_type=value):
                    response = api.get(download_url(lesson.pk, value))
                    self.assertEqual(response.status_code, 400, response.content[:300])
                    self.assertIn("is not a valid choice.", response.content.decode())
        render.assert_not_called()
        render_docx.assert_not_called()
        self.assertFalse(AuditEvent.objects.filter(action="DATA_EXPORT").exists())

    def test_a_bad_file_type_never_says_whether_a_lesson_exists(self):
        theirs = self.make(teacher=self.w.other_teacher)
        api = self.client_for(self.teacher)
        missing = api.get(self.pdf_url(uuid.uuid4()))
        for pk in (theirs.pk, uuid.uuid4(), "not-a-uuid"):
            for value in ("txt", ""):
                with self.subTest(pk=pk, file_type=value):
                    response = api.get(download_url(pk, value))
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.content, missing.content)
        refused = self.client_for(self.w.student).get(download_url(theirs.pk, "txt"))
        self.assertEqual(refused.status_code, 403)

    def test_the_two_old_paths_are_gone(self):
        lesson = self.make()
        base = reverse("lesson-detail", kwargs={"pk": lesson.pk})
        api = self.client_for(self.teacher)
        with self.render_pdf():
            for old in ("download-pdf", "download-docx"):
                self.assertEqual(api.get(f"{base}/{old}").status_code, 404)

    def test_a_title_in_another_script_keeps_its_name(self):
        lesson = self.make(title="Фотосинтез")
        with self.render_pdf():
            response = self.client_for(self.teacher).get(self.pdf_url(lesson))
        self.assertIn("filename*=UTF-8''", response["Content-Disposition"])
        self.assertIn('filename="lesson.pdf"', response["Content-Disposition"])

    def test_someone_elses_lesson_is_404_and_nothing_renders(self):  # row 17
        theirs = self.make(teacher=self.w.other_teacher)
        api = self.client_for(self.teacher)
        missing = api.get(self.pdf_url(uuid.uuid4()))
        with self.render_pdf() as render, mock.patch.object(
            export_views, "render_lesson_docx"
        ) as render_docx:
            for response in (
                api.get(self.pdf_url(theirs)),
                api.get(self.docx_url(theirs)),
                api.get(self.pdf_url("not-a-uuid")),
            ):
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.content, missing.content)
        render.assert_not_called()
        render_docx.assert_not_called()

    def test_the_pdf_is_cached_until_the_lesson_changes(self):
        lesson = self.make()
        api = self.client_for(self.teacher)
        with self.render_pdf() as render:
            api.get(self.pdf_url(lesson))
            api.get(self.pdf_url(lesson))
            self.assertEqual(render.call_count, 1)
            saved = api.patch(
                reverse("lesson-detail", kwargs={"pk": lesson.pk}),
                {"title": "Changed"},
                format="json",
                HTTP_IF_MATCH='"1"',
            )
            self.assertEqual(saved.status_code, 200, saved.content[:300])
            api.get(self.pdf_url(lesson))
        self.assertEqual(render.call_count, 2)
        self.assertEqual(render.call_args.args[0], "Changed")

    def test_busy_is_503_with_retry_after_and_w19(self):
        lesson = self.make()
        with self.render_pdf(side_effect=PDFRendererBusy("full")):
            response = self.client_for(self.teacher).get(self.pdf_url(lesson))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "5")
        self.assertIn(wording.PDF_BUSY, response.content.decode())
        self.assertFalse(
            AuditEvent.objects.filter(action="DATA_EXPORT").exists()
        )  # nothing left the system

    def test_each_export_is_recorded_with_counts_only(self):  # FR-A-01
        lesson = self.make(title="Secret title", text="Secret words")
        api = self.client_for(self.teacher)
        with self.render_pdf():
            api.get(self.pdf_url(lesson))
        api.get(self.docx_url(lesson))
        events = AuditEvent.objects.filter(action="DATA_EXPORT", target_type="Lesson")
        self.assertEqual(events.count(), 2)
        for event in events:
            self.assertEqual(str(event.target_id), str(lesson.pk))
            self.assertEqual(event.metadata["file_count"], 1)
            self.assertGreater(event.metadata["file_size_bytes"], 0)
            self.assertNotIn("Secret", str(event.metadata))

    def test_export_is_zero_credit(self):  # BE-D-06
        lesson = self.make()
        api = self.client_for(self.teacher)
        with self.render_pdf():
            pdf = assert_operation_is_zero_credit(
                self, "lesson.export", lambda: api.get(self.pdf_url(lesson))
            )
        docx = assert_operation_is_zero_credit(
            self, "lesson.export", lambda: api.get(self.docx_url(lesson))
        )
        self.assertEqual((pdf.status_code, docx.status_code), (200, 200))

    def test_only_teachers_may_export(self):
        lesson = self.make()
        for user in (self.w.student, self.w.school_admin):
            with self.subTest(user=user.user_type):
                for url in (self.pdf_url(lesson), self.docx_url(lesson)):
                    self.assertEqual(self.client_for(user).get(url).status_code, 403)


@override_settings(LESSONS_ENABLED=False)
class DarkTests(_World):
    def test_every_new_route_is_dark_while_lessons_are_off(self):
        lesson = self.make()
        unknown = APIClient().get("/api/v1/no-such-route")
        api = self.client_for(self.teacher)
        for response in (
            api.post(reverse("lesson-upload"), {"file": word_file()}),
            api.get(reverse("lesson-download", kwargs={"pk": lesson.pk})),
            api.get(download_url(lesson.pk, "pdf")),
            api.get(download_url(lesson.pk, "docx")),
            api.get(download_url(lesson.pk, "txt")),
        ):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.content, unknown.content)
        self.assertEqual(models.Lesson.objects.count(), 1)
