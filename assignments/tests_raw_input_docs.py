"""Swagger says what the student's assignment page really sends: both
documents are text (a JSON string), or null (owner, 2026-12-31)."""

import json
from unittest import mock

from django.test import SimpleTestCase
from drf_spectacular.openapi import AutoSchema

from assignments.serializers import AssignmentDetailStudentSerializer
from students.tests_question_scores_docs import generated_schema

FIELDS = ("assignment_raw_input", "student_submission_raw_input")


class StudentDetailDocsTests(SimpleTestCase):
    def test_the_example_shows_each_document_as_a_json_string(self):
        reply = generated_schema()["paths"]["/api/v1/assignments/{id}"]["get"]
        examples = reply["responses"]["200"]["content"]["application/json"]["examples"]
        (example,) = (
            one["value"]
            for one in examples.values()
            if one.get("summary", "") == "Student Detail View"
        )
        for name in FIELDS:
            with self.subTest(field=name):
                self.assertIsInstance(example[name], str)
                self.assertEqual(json.loads(example[name])["type"], "doc")

    def test_the_schema_type_is_a_string_or_null(self):
        # The page's 200 names the teacher's serializer, so the student's
        # fields are read from the serializer itself.
        fields = AssignmentDetailStudentSerializer().fields
        schema = AutoSchema()
        schema.view = mock.Mock(versioning_class=None)
        for name in FIELDS:
            with self.subTest(field=name):
                found = schema._map_serializer_field(fields[name], "response")
                self.assertEqual(
                    (found["type"], found.get("nullable")), ("string", True)
                )
