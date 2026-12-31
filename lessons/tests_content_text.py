"""Lesson content is text on the API (owner, 2026-12-31: "it should be text
as assignment is").

Every response that carries `content` sends the document as a JSON string,
as assignments send `raw_input`. A save takes that string, or the document
itself (the shape sent before). The column stays JSON, so what was read can
be sent back and nothing changes.
"""

import importlib
import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from lessons.tests_s6_department import _DeptWorld, all_on, client, doc
from lessons.tests_s9_versions import admin_url, member_url
from lessons.tests_upload_equations import fixture_docx
from students.tests_question_scores_docs import generated_schema
from tags._c1_test_fixtures import data, envelope

models = importlib.import_module("lessons.models")

TITLE = "Fractions"
#: A string nested deeper than this is refused (lessons.serializers).
MAX_LEVELS = 1000
NOT_A_DOCUMENT = "Expected a document."
RICH = {
    "type": "doc",
    "content": [
        {
            "type": "heading",
            "attrs": {"level": 2},
            "content": [{"type": "text", "text": 'Ümlaut "quotes" \\ ½ 分数'}],
        },
        {
            "type": "paragraph",
            "content": [
                {"type": "text", "text": "Bold", "marks": [{"type": "strong"}]},
                {"type": "math_inline", "attrs": {"latex": r"\frac{1}{2}"}},
            ],
        },
    ],
}


def nested(levels):
    """A document string with `levels` quotes one inside the other."""
    return (
        '{"type":"doc","content":['
        + '{"type":"blockquote","content":[' * levels
        + "]}" * levels
        + "]}"
    )


class _ContentWorld(_DeptWorld):
    def setUp(self):
        super().setUp()
        self.lesson = self.make()

    def routes(self):
        """(name, client, detail url) of the two route families."""
        return (
            (
                "teacher",
                client(self.editor),
                reverse("lesson-detail", kwargs={"pk": self.lesson.pk}),
            ),
            (
                "school admin",
                client(self.admin),
                reverse(
                    "admin-department-lesson-detail",
                    kwargs={"department_id": self.dept.pk, "pk": self.lesson.pk},
                ),
            ),
        )

    def save(self, api, url, content, **body):
        self.lesson.refresh_from_db()
        return api.patch(
            url,
            {"content": content, **body},
            format="json",
            HTTP_IF_MATCH='"%d"' % self.lesson.version,
        )

    def assert_text(self, response, document, status=200):
        self.assertEqual(response.status_code, status, response.content[:300])
        content = data(response)["content"]
        self.assertIsInstance(content, str)
        self.assertEqual(json.loads(content), document)
        return content


@all_on
class ReadTests(_ContentWorld):
    def test_detail_is_text_on_both_routes(self):
        for name, api, url in self.routes():
            with self.subTest(route=name):
                self.assert_text(api.get(url), doc())

    def test_a_version_and_a_restore_are_text_on_both_routes(self):
        urls = {
            "teacher": lambda **k: member_url(self.lesson, 1, **k),
            "school admin": lambda **k: admin_url(self.dept, self.lesson, 1, **k),
        }
        for name, api, _ in self.routes():
            with self.subTest(route=name):
                self.assert_text(api.get(urls[name]()), doc())
                self.lesson.refresh_from_db()
                restored = api.post(
                    urls[name](restore=True),
                    HTTP_IF_MATCH='"%d"' % self.lesson.version,
                )
                self.assert_text(restored, doc())

    def test_a_copy_is_text(self):
        copied = client(self.editor).post(
            reverse("lesson-copy", kwargs={"pk": self.lesson.pk})
        )
        self.assert_text(copied, doc(), status=201)

    def test_an_upload_is_text_on_every_upload_route(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        in_dept = {"department_id": self.dept.pk}
        for api, url in (
            (client(self.editor), reverse("lesson-upload")),
            (
                client(self.editor),
                reverse("department-lesson-upload", kwargs=in_dept),
            ),
            (
                client(self.admin),
                reverse("admin-department-lesson-upload", kwargs=in_dept),
            ),
        ):
            with self.subTest(url=url):
                file = SimpleUploadedFile("equations.docx", fixture_docx())
                response = api.post(url, {"file": file}, format="multipart")
                made = models.Lesson.objects.get(pk=data(response)["id"])
                self.assert_text(response, made.content, status=201)


@all_on
class SaveTests(_ContentWorld):
    def test_a_string_or_a_document_is_saved_as_the_document(self):
        for name, api, url in self.routes():
            for form, content in (("string", json.dumps(RICH)), ("object", RICH)):
                with self.subTest(route=name, form=form):
                    self.save(api, url, doc("Before."))
                    self.assert_text(self.save(api, url, content), RICH)
                    self.lesson.refresh_from_db()
                    self.assertEqual(self.lesson.content, RICH)
                    self.assertIn("Bold", self.lesson.content_text)
                    last = self.lesson.versions.order_by("-number").first()
                    self.assertEqual(last.content, RICH)

    def test_sending_back_what_was_read_changes_nothing(self):
        for name, api, url in self.routes():
            with self.subTest(route=name):
                self.save(api, url, RICH)
                read = self.assert_text(api.get(url), RICH)
                kept = self.lesson.versions.count()
                again = self.assert_text(self.save(api, url, read), RICH)
                self.assertEqual(again, read)
                self.assertEqual(self.lesson.versions.count(), kept)

    def test_a_string_that_is_not_a_document_is_refused(self):
        bad = {
            "not JSON": "Halves and quarters.",
            "cut short": json.dumps(RICH)[:-1],
            "blank": "",
            "null": "null",
            "a list": "[]",
            "a number": "5",
            "another node": '{"type": "paragraph"}',
            "a string in a string": json.dumps(json.dumps(RICH)),
            "not a number": '{"type": "doc", "x": NaN}',
            "too big a number": '{"type": "doc", "x": 1e999}',
            "a few levels too deep": nested(MAX_LEVELS),
            "deeper than the database takes": nested(6_000),
            "deeper than the parser takes": nested(20_000),
        }
        for name, api, url in self.routes():
            for label, content in bad.items():
                with self.subTest(route=name, content=label):
                    response = self.save(api, url, content, title="Changed")
                    self.assertEqual(response.status_code, 400, response.content[:300])
                    errors = response.json()["error"]["field_errors"]
                    self.assertEqual(errors, {"content": [NOT_A_DOCUMENT]})
        self.lesson.refresh_from_db()
        self.assertEqual((self.lesson.title, self.lesson.content), (TITLE, doc()))

    def test_a_deep_but_reasonable_document_is_saved(self):
        _, api, url = self.routes()[0]
        text = nested(200)
        self.assert_text(self.save(api, url, text), json.loads(text))

    def test_an_old_version_is_told_before_a_bad_string(self):
        _, api, url = self.routes()[0]
        response = api.patch(
            url, {"content": "bad"}, format="json", HTTP_IF_MATCH='"1"'
        )
        self.assertEqual(response.status_code, 412, response.content[:300])

    def test_the_size_limit_holds_for_a_string(self):
        _, api, url = self.routes()[0]
        with mock.patch("lessons.service.MAX_CONTENT_TEXT_BYTES", 10):
            response = self.save(api, url, json.dumps(doc("More than ten bytes.")))
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertEqual(envelope(response)["reason_code"], "LESSON_TOO_LARGE")


class DocsTests(TestCase):
    schema: dict

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = generated_schema()

    def content(self, body):
        """The `content` property of a request or a reply body."""
        ref = body["content"]["application/json"]["schema"]["$ref"]
        name = ref.rsplit("/", 1)[1]
        return self.schema["components"]["schemas"][name]["properties"]["content"]

    def test_content_is_a_string_on_read(self):
        for path in (
            "/api/v1/lessons/{id}",
            "/api/v1/lessons/{id}/versions/{number}",
            "/api/v1/school-admin/departments/{department_id}/lessons/{id}",
        ):
            with self.subTest(path=path):
                read = self.schema["paths"][path]["get"]
                field = self.content(read["responses"]["200"])
                self.assertEqual(field["type"], "string")
                self.assertIn("JSON string", field["description"])
                self.assertIn("content is text", read["description"])

    def test_content_is_a_string_or_an_object_on_save(self):
        for path in (
            "/api/v1/lessons/{id}",
            "/api/v1/school-admin/departments/{department_id}/lessons/{id}",
        ):
            with self.subTest(path=path):
                save = self.schema["paths"][path]["patch"]
                kinds = [k["type"] for k in self.content(save["requestBody"])["oneOf"]]
                self.assertEqual(kinds, ["string", "object"])
                reply = self.content(save["responses"]["200"])
                self.assertEqual(reply["type"], "string")
