"""POST /auth/google-auth is documented as it behaves (owner 2026-12-12, docs
only): the frontend sends an authorization code, an existing account signs in
however it was registered, and the 401 and 429 refusals are listed."""

from drf_spectacular import extensions
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APITestCase

PATH = "/api/v1/auth/google-auth"


class GoogleAuthDocsTests(APITestCase):
    operation: dict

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
            schema = SchemaGenerator().get_schema(request=None, public=True)
        finally:
            for ext, target in saved.items():
                ext.target_class = target
        cls.operation = schema["paths"][PATH]["post"]

    def _response(self, status):
        return self.operation["responses"][status]["description"]

    def test_the_description_says_a_code_is_exchanged(self):
        text = self.operation["description"]
        self.assertIn("authorization `code`", text)
        self.assertIn("however it was registered", text)
        self.assertNotIn("registration method is `GOOGLE`", text)
        self.assertNotIn("sent from the frontend", text)

    def test_the_400_lists_only_real_refusals(self):
        text = self._response("400")
        self.assertNotIn("registered via standard Email", text)
        self.assertIn("individual teacher account", text)

    def test_the_401_and_429_are_listed(self):
        self.assertIn("ACCOUNT_LOCKED_BY_ADMIN", self._response("401"))
        self.assertIn("deactivated", self._response("401"))
        self.assertIn("20/hour", self._response("429"))
        self.assertIn("Retry-After", self._response("429"))
