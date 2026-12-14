"""The Swagger documentation of the teacher tag routes: checked against the
GENERATED schema, and every example against what the route really answers
(a frontend report, 2026-12-14: GET /tags had no tag_type or q)."""

import importlib
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django.test import TestCase, override_settings
from drf_spectacular.extensions import OpenApiSerializerExtension
from rest_framework.serializers import Serializer
from rest_framework.utils.serializer_helpers import BindingDict

from lessons.tests_s6_department import doc
from students.tests_question_scores_docs import generated_schema
from tags import docs, services
from tags._c1_test_fixtures import World, client_for, fire
from tags.models import Tag, TagType

lesson_service = importlib.import_module("lessons.service")
lesson_models = importlib.import_module("lessons.models")

ON = override_settings(TAGS_ENABLED=True, LESSONS_ENABLED=True)
OPERATIONS = {
    "list": ("/api/v1/tags", "get"),
    "create": ("/api/v1/tags", "post"),
    "rename": ("/api/v1/tags/{id}", "patch"),
    "delete": ("/api/v1/tags/{id}", "delete"),
    "impact": ("/api/v1/tags/{id}/impact", "get"),
    "merge": ("/api/v1/tags/{id}/merge", "post"),
    "set": ("/api/v1/assignments/{id}/tags", "put"),
}
#: Text written for developers of this code, never for the API's readers.
INTERNAL = ("unknown URL does", "refused before authentication and before")


def schema_as_published():
    """The schema as the app publishes it with the tags on, whatever ran
    before in this process. Two things another test can leave behind:

    * PolymorphicAssignmentExtension, which the app never loads: only its
      own test does, and it then replaces the assignment list's fields.
    * The fields of a serializer INSTANCE named in extend_schema (the
      assignment list's). It keeps those of the first schema built, perhaps
      with the tags off. A property on the class is read before that saved
      copy and saves none, so nothing is left behind here either.
    """

    def fields(serializer):
        found = BindingDict(serializer)
        for key, value in serializer.get_fields().items():
            found[key] = value
        return found

    active = [
        extension
        for extension in OpenApiSerializerExtension._registry
        if extension.__name__ != "PolymorphicAssignmentExtension"
    ]
    with (
        patch.object(OpenApiSerializerExtension, "_registry", active),
        patch.object(Serializer, "fields", property(fields)),
    ):
        return generated_schema()


@ON
class TheGeneratedSchema(TestCase):
    schema: dict

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = schema_as_published()

    def op(self, name):
        path, method = OPERATIONS[name]
        return self.schema["paths"][path][method]

    def parameters(self, name, where="query"):
        return {
            p["name"]: p
            for p in self.op(name).get("parameters", [])
            if p["in"] == where
        }

    def body(self, name):
        content = self.op(name)["requestBody"]["content"]["application/json"]
        return self.component(content["schema"]), content

    def component(self, schema):
        return self.schema["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]

    def test_the_list_documents_its_query_parameters(self):
        found = self.parameters("list")
        self.assertEqual(set(found), {"tag_type", "q", "page", "page_size"})
        self.assertEqual(
            sorted(found["tag_type"]["schema"]["enum"]), sorted(TagType.values)
        )
        for name, parameter in found.items():
            with self.subTest(name):
                self.assertTrue(parameter["description"])
                self.assertFalse(parameter.get("required"))

    def test_delete_documents_the_required_count(self):
        found = self.parameters("delete")
        self.assertEqual(set(found), {"expected_count"})
        self.assertIs(found["expected_count"]["required"], True)
        self.assertEqual(
            found["expected_count"]["schema"], {"type": "integer", "minimum": 0}
        )
        self.assertIn("impact", found["expected_count"]["description"])

    def test_every_body_field_is_described(self):
        for name, fields in {
            "create": {"tag_type", "name", "lesson_id"},
            "rename": {"name"},
            "merge": {"into_tag_id", "expected_count"},
            "set": {"tag_ids"},
        }.items():
            component, _ = self.body(name)
            self.assertEqual(set(component["properties"]), fields, name)
            for field, schema in component["properties"].items():
                with self.subTest(operation=name, field=field):
                    self.assertTrue(schema.get("description"))

    def test_the_list_reply_is_a_page_of_rows(self):
        content = self.op("list")["responses"]["200"]["content"]["application/json"]
        page = self.component(content["schema"])["properties"]
        self.assertEqual(set(page), {"count", "next", "previous", "results"})
        row = self.component(page["results"]["items"])["properties"]
        self.assertEqual(
            set(row), {"id", "tag_type", "name", "lesson_id", "usage_count"}
        )

    def test_every_operation_has_a_summary_description_and_its_statuses(self):
        for name in OPERATIONS:
            with self.subTest(name):
                op = self.op(name)
                self.assertEqual(op["tags"], ["Tags"])
                self.assertTrue(op.get("summary"))
                self.assertTrue(op.get("description"))
                examples = docs.EXAMPLES[name]
                self.assertEqual(
                    set(op["responses"]), {str(e.status) for e in examples.values()}
                )
                for parameter in self.parameters(name, "path").values():
                    self.assertTrue(parameter.get("description"))

    def test_every_example_is_shown_whole_under_its_status(self):
        for name in OPERATIONS:
            responses = self.op(name)["responses"]
            for status, response in responses.items():
                with self.subTest(operation=name, status=status):
                    self.assertTrue(response["description"])
                    shown = [
                        example["value"]
                        for content in response.get("content", {}).values()
                        for example in content.get("examples", {}).values()
                    ]
                    self.assertEqual(
                        shown,
                        [
                            e.reply
                            for e in docs.EXAMPLES[name].values()
                            if str(e.status) == status and e.reply is not None
                        ],
                    )

    def test_the_request_examples_are_the_ones_that_succeed(self):
        for name in ("create", "rename", "merge", "set"):
            with self.subTest(name):
                _, content = self.body(name)
                self.assertEqual(
                    [e["value"] for e in content["examples"].values()],
                    [e.body for e in docs.EXAMPLES[name].values() if e.status < 300],
                )

    def test_every_reason_code_in_an_example_is_named_in_its_description(self):
        for name in OPERATIONS:
            for title, example in docs.EXAMPLES[name].items():
                fields = ((example.reply or {}).get("error") or {}).get("field_errors")
                code = (fields or {}).get("reason_code")
                if code:
                    with self.subTest(operation=name, example=title):
                        response = self.op(name)["responses"][str(example.status)]
                        self.assertIn(code, response["description"])

    def test_an_assignments_tags_field_is_a_list_of_tags(self):
        for path in ("/api/v1/assignments", "/api/v1/assignments/{id}"):
            with self.subTest(path):
                reply = self.schema["paths"][path]["get"]["responses"]["200"]
                component = self.component(
                    reply["content"]["application/json"]["schema"]
                )
                if "results" in component["properties"]:
                    component = self.component(
                        component["properties"]["results"]["items"]
                    )
                field = component["properties"]["tags"]
                self.assertEqual(field["type"], "array")
                self.assertEqual(
                    set(self.component(field["items"])["properties"]),
                    {"id", "tag_type", "name"},
                )

    def test_the_group_explains_the_flows(self):
        group = {t["name"]: t for t in self.schema["tags"]}["Tags"]
        for needle in (
            "GET /tags?q=",
            "PUT /assignments/{id}/tags",
            "GET /assignments?tags=",
            "GET /tags/{id}/impact",
            "expected_count",
            "TAG_CHANGED_SINCE_CHECK",
        ):
            with self.subTest(needle):
                self.assertIn(needle, group["description"])

    def test_no_route_shows_a_note_written_for_this_codes_developers(self):
        for path, methods in self.schema["paths"].items():
            for method, op in methods.items():
                text = " ".join(str(op.get("description", "")).split())
                for internal in INTERNAL:
                    with self.subTest(path=path, method=method):
                        self.assertNotIn(internal, text)


@ON
class TheExamplesAreWhatTheRoutesAnswer(TestCase):
    def setUp(self):
        w = World().build()
        self.clients = {
            "teacher": client_for(w.teacher),
            "student": client_for(w.student),
            "nobody": client_for(),
        }
        lesson = lesson_service.create_lesson(
            w.teacher,
            title=docs.LESSON_TAG["name"],
            content=doc(),
            source=lesson_models.LessonSource.UPLOAD,
        )
        self.lesson_id = str(lesson.pk)
        tags = {}
        for row in (docs.SUBJECT, docs.UNIT, docs.OTHER_UNIT, docs.LESSON_TAG):
            tags[row["id"]] = Tag.objects.create(
                pk=row["id"],
                teacher=w.teacher,
                tag_type=row["tag_type"],
                name=row["name"],
                normalized_name=row["name"].lower(),
                lesson=lesson if row["lesson_id"] else None,
            )
        a3 = w.assignment(w.course_a, "Plants")
        self.assignment_id = str(w.a1.pk)
        for assignment, ids in (
            (w.a1, [docs.SUBJECT_ID, docs.UNIT_ID, docs.LESSON_TAG_ID]),
            (w.a2, [docs.SUBJECT_ID, docs.UNIT_ID]),
            (a3, [docs.SUBJECT_ID]),
        ):
            services.set_assignment_tags(assignment, ids, teacher=w.teacher)

    def real_ids(self, value):
        """The examples' lesson and assignment ids, as this test's own."""
        text = json.dumps(value)
        text = text.replace(docs.LESSON_ID, self.lesson_id)
        return json.loads(text.replace(docs.ASSIGNMENT_ID, self.assignment_id))

    def answer(self, example):
        response = fire(
            self.clients[example.who],
            example.method,
            self.real_ids(example.path),
            self.real_ids(example.body),
        )
        if not response.content:
            return response.status_code, None
        body = response.json()
        if response.status_code == 201:
            self.assertTrue(body["data"]["id"])
            body["data"]["id"] = docs.NEW_TAG_ID
        fields = (body.get("error") or {}).get("field_errors", {})
        if "reference" in fields:
            self.assertTrue(fields["reference"])
            fields["reference"] = docs.EXAMPLE_REFERENCE
        text = json.dumps(body).replace("http://testserver", docs.EXAMPLE_HOST)
        return response.status_code, json.loads(text)

    def test_each_example(self):
        for operation, examples in docs.EXAMPLES.items():
            for name, example in examples.items():
                with self.subTest(operation=operation, example=name):
                    sid = transaction.savepoint()
                    status, body = self.answer(example)
                    transaction.savepoint_rollback(sid)
                    self.assertEqual(status, example.status, body)
                    self.assertEqual(body, self.real_ids(example.reply))

    def test_the_prefix_the_parameter_describes(self):
        for typed, found in (("ce", 1), (" CE", 1), ("ells", 0), ("", 4)):
            with self.subTest(typed):
                response = self.clients["teacher"].get("/api/v1/tags", {"q": typed})
                self.assertEqual(response.json()["data"]["count"], found)

    def test_the_page_sizes_the_parameter_describes(self):
        Tag.objects.bulk_create(
            Tag(
                teacher=Tag.objects.get(pk=docs.UNIT_ID).teacher,
                tag_type=TagType.UNIT,
                name=f"n{i}",
                normalized_name=f"n{i}",
            )
            for i in range(110)
        )
        for query, size in (({}, 20), ({"page_size": 500}, 100)):
            with self.subTest(query):
                body = self.clients["teacher"].get("/api/v1/tags", query).json()
                self.assertEqual(len(body["data"]["results"]), size)
                following = parse_qs(urlsplit(body["data"]["next"]).query)
                self.assertEqual(following["page"], ["2"])
