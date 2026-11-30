"""FE-C-04 gaps on the S13 `tags` filter (owner go 2026-11-30, beta).

1. A cap: more than MAX_TAGS_PER_ASSIGNMENT distinct ids can never all be
   carried by one assignment, so the answer is an empty list, decided before
   any tag table is read (no new wording, no 400).
2. One query: the filter adds no query of its own to the list.
3. Swagger: the `tags` parameter has a developer description.
"""

import uuid

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from assignments.tests_tag_filter import LIST, ids
from tags._c1_test_fixtures import World, client_for, data, flag_on
from tags.models import AssignmentTag, Tag, TagType
from tags.services import MAX_TAGS_PER_ASSIGNMENT


@flag_on
class TagFilterGapTests(TestCase):
    def setUp(self):
        cache.clear()
        self.w = World().build()
        self.api = client_for(self.w.teacher)
        self.t1 = self.tag(self.w.teacher, "Cells")
        self.t2 = self.tag(self.w.teacher, "Genes")
        self.link(self.w.a1, self.t1, self.t2)
        self.link(self.w.a2, self.t1)

    def tag(self, teacher, name):
        return Tag.objects.create(
            owner_type="TEACHER",
            teacher=teacher,
            tag_type=TagType.UNIT,
            name=name,
            normalized_name=name.lower(),
        )

    def link(self, assignment, *tags):
        for tag in tags:
            AssignmentTag.objects.create(assignment=assignment, tag=tag)

    def get(self, query):
        return self.api.get(f"{LIST}?{query}")

    def queries(self, query):
        cache.clear()
        with CaptureQueriesContext(connection) as captured:
            response = self.get(query)
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response, [q["sql"] for q in captured.captured_queries]

    def test_more_than_the_cap_is_an_empty_list_without_reading_tags(self):
        wanted = [str(uuid.uuid4()) for _ in range(MAX_TAGS_PER_ASSIGNMENT + 1)]
        response, sql = self.queries("tags=" + ",".join(wanted))
        self.assertEqual(ids(response), [])
        self.assertEqual(data(response)["count"], 0)
        touching_tags = [s for s in sql if '"tags_' in s]
        self.assertEqual(touching_tags, [], touching_tags)

    def test_the_cap_itself_still_matches(self):
        many = [self.t1, self.t2] + [
            self.tag(self.w.teacher, f"Extra{i}")
            for i in range(MAX_TAGS_PER_ASSIGNMENT - 2)
        ]
        self.link(self.w.a1, *many[2:])
        query = "tags=" + ",".join(str(t.pk) for t in many)
        self.assertEqual(ids(self.get(query)), [str(self.w.a1.pk)])

    def test_repeats_beyond_the_cap_count_once(self):
        query = "tags=" + ",".join([str(self.t1.pk)] * (MAX_TAGS_PER_ASSIGNMENT + 10))
        self.assertCountEqual(
            ids(self.get(query)), [str(self.w.a1.pk), str(self.w.a2.pk)]
        )

    def test_the_filter_adds_no_query(self):
        _, plain = self.queries("")
        _, filtered = self.queries(f"tags={self.t1.pk},{self.t2.pk}")
        self.assertEqual(len(filtered), len(plain), filtered)

    def test_a_foreign_tag_still_matches_nothing_in_one_query(self):
        foreign = self.tag(self.w.other_teacher, "Forces")
        self.link(self.w.a1, foreign)  # even linked to my assignment
        _, plain = self.queries("")
        response, sql = self.queries(f"tags={self.t1.pk},{foreign.pk}")
        self.assertEqual(ids(response), [])
        # An empty page skips the per-page reads; the point is no extra query.
        self.assertLessEqual(len(sql), len(plain), sql)
        self.assertEqual(ids(self.get(f"tags={foreign.pk}")), [])

    def test_pagination_count_matches_the_filtered_rows(self):
        for i in range(3):
            extra = self.w.assignment(self.w.course_a, f"Paged{i}")
            self.link(extra, self.t1)
        cache.clear()
        body = data(self.get(f"tags={self.t1.pk}&page_size=2"))
        self.assertEqual(body["count"], 5)
        self.assertEqual(len(body["results"]), 2)

    def test_swagger_describes_the_parameter(self):
        from drf_spectacular import extensions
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

        def restore():
            for ext, target in saved.items():
                ext.target_class = target

        self.addCleanup(restore)
        schema = SchemaGenerator().get_schema(request=None, public=True)
        params = {p["name"]: p for p in schema["paths"][LIST]["get"]["parameters"]}
        description = params["tags"].get("description", "")
        self.assertIn(str(MAX_TAGS_PER_ASSIGNMENT), description)
        self.assertIn("all", description.lower())
