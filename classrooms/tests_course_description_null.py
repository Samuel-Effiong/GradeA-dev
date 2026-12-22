"""A course's description accepts null and stores "" (owner, 2026-12-22).

The frontend's course form sends "description": null when the box is empty
and got a 400. The column stays NOT NULL (TextField(blank=True)): null on
create and PATCH (the route offers no PUT; a full update is tested
through the serializer) is stored and returned as "". Leaving the field out,
"" and real text behave as before. The docs show null on the request only;
the reply is always text.
"""

from types import SimpleNamespace

from django.core.cache import cache
from django.test import TestCase
from django.urls import path
from drf_spectacular.generators import SchemaGenerator
from rest_framework.generics import RetrieveUpdateAPIView

from classrooms.models import Course, Session
from classrooms.serializers import CourseSerializer
from tags._c1_test_fixtures import World, client_for, data, fire


class DescriptionNullTests(TestCase):
    def setUp(self):
        cache.clear()
        self.w = World().build()
        self.course = self.w.course_a
        self.course.description = "Old words"
        self.course.save(update_fields=["description"])
        self.client_t = client_for(self.w.teacher)
        self.path = f"course/{self.course.pk}"
        self.session = str(Session.objects.get(courses=self.course).pk)

    def create(self, name="Period 9", **extra):
        return fire(
            self.client_t,
            "post",
            "course",
            {"name": name, "session": self.session, **extra},
        )

    def stored(self, pk):
        return Course.objects.get(pk=pk).description

    def test_create_with_null_stores_empty_text(self):
        response = self.create(description=None)
        self.assertEqual(response.status_code, 201, response.content)
        body = data(response)
        self.assertEqual(body["description"], "")
        self.assertEqual(self.stored(body["id"]), "")

    def test_create_without_it_or_with_empty_text_is_unchanged(self):
        for name, extra in (("Period 10", {}), ("Period 11", {"description": ""})):
            response = self.create(name, **extra)
            self.assertEqual(response.status_code, 201, response.content)
            self.assertEqual(data(response)["description"], "")

    def test_a_real_description_still_saves(self):
        response = self.create(description="Biology, period 9")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.stored(data(response)["id"]), "Biology, period 9")

    def test_patch_with_null_clears_it(self):
        response = fire(self.client_t, "patch", self.path, {"description": None})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(data(response)["description"], "")
        self.assertEqual(self.stored(self.course.pk), "")

    def test_patch_without_it_leaves_it(self):
        response = fire(self.client_t, "patch", self.path, {"name": "Renamed"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.stored(self.course.pk), "Old words")

    def test_a_full_update_with_null_clears_it(self):
        # The course route offers no PUT (405); a full, non-partial update
        # through the serializer is what one would run.
        serializer = CourseSerializer(
            self.course,
            data={
                "name": self.course.name,
                "session": self.session,
                "description": None,
            },
            context={"request": SimpleNamespace(user=self.w.teacher)},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.assertEqual(serializer.data["description"], "")
        self.assertEqual(self.stored(self.course.pk), "")


class _CourseDocs(RetrieveUpdateAPIView):
    queryset = Course.objects.all()
    serializer_class = CourseSerializer


class DescriptionSchemaTests(TestCase):
    def test_null_is_documented_on_the_request_only(self):
        schema = SchemaGenerator(
            patterns=[path("course/<uuid:pk>", _CourseDocs.as_view())]
        ).get_schema(request=None, public=True)
        components = schema["components"]["schemas"]
        sent = components["CourseRequest"]["properties"]["description"]
        reply = components["Course"]["properties"]["description"]
        self.assertTrue(sent.get("nullable"), sent)
        self.assertEqual(sent["type"], "string")
        self.assertEqual(reply["type"], "string")
        self.assertNotIn("nullable", reply)
