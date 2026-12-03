"""The Swagger documentation of update-grade is checked against the
GENERATED schema, and every example in it against what the route really
answers (owner, 2026-12-02)."""

import copy
from typing import Any

from drf_spectacular import extensions
from rest_framework.test import APIClient

from students import question_scores_docs as docs
from students.models import StudentSubmission
from students.tests_question_scores import FEEDBACK, ScoresBase

PATH = "/api/v1/submissions/{id}/update-grade"
DETAIL_PATH = "/api/v1/submissions/{id}"

#: Values that differ between runs: compared by being present, not equal.
VARYING = {
    "id",
    "assignment",
    "student",
    "email",
    "raw_input",
    "regraded_at",
    "submission_date",
    "by",
    "at",
    "overridden_by",
    "overridden_at",
    "formatted_grade",  # the example shortens it
}


def mask(value):
    if isinstance(value, dict):
        return {k: ("<varies>" if k in VARYING else mask(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


def generated_schema():
    from drf_spectacular.generators import SchemaGenerator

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
        return SchemaGenerator().get_schema(request=None, public=True)
    finally:
        for ext, target in saved.items():
            ext.target_class = target


class TheGeneratedSchema(ScoresBase):
    schema: dict

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = generated_schema()

    def op(self):
        return self.schema["paths"][PATH]["patch"]

    def component(self, name):
        return self.schema["components"]["schemas"][name]

    def test_summary_and_a_full_description(self):
        op = self.op()
        self.assertEqual(op["summary"], docs.UPDATE_GRADE_SUMMARY)
        text = " ".join(op["description"].replace("**", "").split())
        for needle in (
            "At least one is required",
            "question number as text",
            "0 up to that question's maximum",
            "at most 2",
            "recalculated automatically from ALL the questions",
            "Total only",
            "reconciled",
            "All or nothing",
            "written feedback",
            "review flag",
            "notice",
        ):
            with self.subTest(needle):
                self.assertIn(needle, text)

    def test_the_body_is_typed_with_a_description_on_every_field(self):
        body = op_body = self.op()["requestBody"]["content"]["application/json"]
        ref = op_body["schema"]["$ref"].rsplit("/", 1)[1]
        properties = self.component(ref)["properties"]
        self.assertEqual(set(properties) - {"id"}, {"score", "question_scores"})
        for name in ("score", "question_scores"):
            with self.subTest(name):
                self.assertTrue(properties[name].get("description"))
        self.assertEqual(properties["question_scores"]["type"], "object")
        self.assertEqual(
            properties["question_scores"]["additionalProperties"]["type"], "number"
        )
        self.assertEqual(
            set(body["examples"]),
            {"QuestionScoresOnly", "TotalOnly", "Both"},
        )
        for name, example in body["examples"].items():
            with self.subTest(example=name):
                self.assertTrue(example["value"])

    def test_every_status_the_route_gives_is_documented(self):
        responses = self.op()["responses"]
        self.assertEqual(set(responses), {"200", "400", "401", "403", "404"})
        for code, response in responses.items():
            with self.subTest(code=code):
                self.assertTrue(response["description"])
        examples = responses["400"]["content"]["application/json"]["examples"]
        names = [*docs.REFUSALS, "Not a number (NaN or Infinity)"]
        self.assertEqual(
            [example["value"] for example in examples.values()],
            [docs.refusal_body(name) for name in names],
        )
        for code in ("401", "403", "404"):
            with self.subTest(code=code):
                self.assertIn(
                    "examples", responses[code]["content"]["application/json"]
                )
        self.assertIn("examples", responses["200"]["content"]["application/json"])

    def test_the_reply_schema_describes_the_new_fields(self):
        ref = self.op()["responses"]["200"]["content"]["application/json"]["schema"][
            "$ref"
        ].rsplit("/", 1)[1]
        detail = self.component(ref)["properties"]
        self.assertIn("manual_override", detail)
        for name in ("total_score", "by", "at", "reconciled"):
            self.assertTrue(
                self.component("ManualOverride")["properties"][name]["description"]
            )
        evaluation = self.component("QuestionEvaluation")["properties"]
        for name in (
            "ai_score_awarded",
            "overridden_by_teacher",
            "overridden_by",
            "overridden_at",
        ):
            with self.subTest(name):
                self.assertTrue(evaluation[name]["description"])

    def test_the_detail_route_describes_question_breakdown_and_manual_override(self):
        description = self.schema["paths"][DETAIL_PATH]["get"]["description"]
        for needle in ("question_breakdown", "manual_override", "reconciled"):
            self.assertIn(needle, description)


class TheExamplesAreWhatTheRouteAnswers(ScoresBase):
    def test_the_200_example_is_the_first_request_examples_real_reply(self):
        request = docs.REQUEST_EXAMPLES[0].value
        real = self.patch_grade(request)
        self.assertEqual(real.status_code, 200, real.content[:300])
        self.assertEqual(mask(real.json()), mask(docs.REPLY_EXAMPLE))

    def test_the_other_request_examples_are_accepted(self):
        total_only = self.patch_grade(docs.REQUEST_EXAMPLES[1].value)
        self.assertEqual(total_only.status_code, 200, total_only.content[:300])
        self.assertIs(self.row().feedback["manual_override"]["reconciled"], False)
        both = self.patch_grade(docs.REQUEST_EXAMPLES[2].value)
        self.assertEqual(both.status_code, 200, both.content[:300])

    def setup_for(self, name):
        """The submission each refusal example is made against."""
        feedback: Any = copy.deepcopy(FEEDBACK)
        kwargs = {}
        if name == "Total above the assignment's maximum":
            feedback["grading_summary"]["max_total_points"] = 20
            kwargs["max_points"] = 20
        elif name == "Question grade cannot be edited (old submission)":
            del feedback["question_evaluations"]
        elif name == "Not graded yet":
            feedback = None
        self.set_grade(
            feedback=feedback,
            score=13,
            max_points=kwargs.get("max_points", 25),
            score_percentage=52.0,
        )

    def test_each_400_example_is_a_real_refusal(self):
        for name, (request, text) in docs.REFUSALS.items():
            with self.subTest(name):
                self.setup_for(name)
                real = self.patch_grade(request)
                self.assertEqual(real.status_code, 400, real.content[:300])
                self.assertEqual(real.json()["message"], text)
                self.assertEqual(self.reference_masked(real), docs.refusal_body(name))

    def reference_masked(self, response):
        """The real body, a coded refusal's per-request reference set to the
        examples' one (owner 4B, 2026-12-03)."""
        body = response.json()
        fields = body.get("error", {}).get("field_errors", {})
        if "reference" in fields:
            self.assertTrue(fields["reference"])
            fields["reference"] = docs.EXAMPLE_REFERENCE
        return body

    def test_the_routes_own_refusals_are_coded_examples(self):
        # Owner 4B: every refusal the route gives itself is in the house
        # coded envelope; only the serializer's and the JSON parser's are not.
        not_the_routes = {
            "Total with more than 2 decimal places",
            "Not a number (NaN or Infinity)",
        }
        for name in [*docs.REFUSALS, "Not a number (NaN or Infinity)"]:
            with self.subTest(name):
                fields = docs.refusal_body(name)["error"]["field_errors"]
                if name in not_the_routes:
                    self.assertNotIn("reason_code", fields)
                else:
                    self.assertEqual(fields["error_class"], "USER")
                    self.assertIs(fields["retryable"], False)
                    self.assertEqual(fields["reference"], docs.EXAMPLE_REFERENCE)

    def test_the_nan_example(self):
        real = self.patch_grade(None, raw='{"question_scores": {"1": NaN}}')
        self.assertEqual(real.status_code, 400)
        self.assertEqual(
            real.json(), docs.refusal_body("Not a number (NaN or Infinity)")
        )

    def test_401_403_and_404(self):
        url = self.url()
        anon = APIClient()
        self.assertEqual(anon.patch(url, {"score": 1}, format="json").status_code, 401)
        self.assertEqual(
            anon.patch(url, {"score": 1}, format="json").json()["message"],
            docs.UNAUTHENTICATED,
        )
        self.client.force_authenticate(self.student)
        response = self.client.patch(url, {"score": 1}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["message"], docs.NOT_A_TEACHER)
        self.client.force_authenticate(self.teacher)
        gone = StudentSubmission.objects.get(pk=self.submission.pk)
        missing = url.replace(str(gone.pk), "00000000-0000-4000-8000-000000000000")
        response = self.client.patch(missing, {"score": 1}, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["message"], docs.NOT_FOUND)
