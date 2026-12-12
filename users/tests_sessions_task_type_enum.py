"""GET /tasks/sessions documents task_type as a dropdown (owner 2026-12-11,
docs only): its enum is BatchUploadType.values, read from the model, and the
filter's behavior (any case; an unknown value matches nothing) is unchanged."""

from drf_spectacular import extensions
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APITestCase

from students.models import BatchUploadType

PATH = "/api/v1/tasks/sessions"


class SessionsTaskTypeEnumTests(APITestCase):
    schema: dict

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # As classrooms.tests_e2_swagger: generating a schema can re-point an
        # extension's target_class, so each is put back afterwards.
        registered = {
            ext
            for base in (
                extensions.OpenApiAuthenticationExtension,
                extensions.OpenApiSerializerExtension,
                extensions.OpenApiSerializerFieldExtension,
                extensions.OpenApiViewExtension,
                extensions.OpenApiFilterExtension,
            )
            for ext in base._registry
        }
        saved = {ext: ext.__dict__.get("target_class") for ext in registered}
        try:
            cls.schema = SchemaGenerator().get_schema(request=None, public=True)
        finally:
            for ext, target in saved.items():
                ext.target_class = target

    def _task_type(self):
        params = self.schema["paths"][PATH]["get"].get("parameters", [])
        found = [p for p in params if p["name"] == "task_type"]
        self.assertEqual(len(found), 1, params)
        return found[0]

    def test_task_type_is_a_dropdown_of_the_model_values(self):
        param = self._task_type()
        self.assertEqual(param["in"], "query")
        self.assertFalse(param.get("required", False))
        self.assertEqual(param["schema"]["type"], "string")
        # drf-spectacular lists enum values sorted; the set is the model's.
        self.assertEqual(param["schema"]["enum"], sorted(BatchUploadType.values))
        self.assertEqual(
            sorted(BatchUploadType.values), ["assignment", "grade", "submission"]
        )

    def test_task_type_says_how_it_matches(self):
        description = self._task_type().get("description", "").lower()
        self.assertIn("any case", description)
        self.assertIn("unknown value", description)
        self.assertIn("empty list", description)
