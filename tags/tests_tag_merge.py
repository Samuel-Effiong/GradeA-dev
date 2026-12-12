"""D/F2: tag merge (BE-C-05, FR-C-05; owner 2026-11-30).

Merge two tags of the same type in the same scope (a teacher's own, or a
department's). Every item on the old tag moves to the kept tag; an item
carrying both keeps one link, and if either link was USER the kept link is
USER (a backfill reverse must not strip a tag the teacher chose). The old
tag is removed. The count shown first (GET impact) is checked on confirm,
as delete does. One TAG_MERGE event with ids, the type and the count.
"""

import importlib
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from audit.models import AuditEvent
from billing import zero_credit
from billing.testing.zero_credit import assert_operation_is_zero_credit
from tags._c1_test_fixtures import World, client_for, data, envelope, fire, flag_on
from tags.models import AssignmentTag, LinkSource, Tag, TagType

services = importlib.import_module("tags.services")

TAG_MERGE = "TAG_MERGE"  # AuditAction.TAG_MERGE
NOT_FOUND = "We couldn't find that item. It may have been deleted."


class _MergeWorld(TestCase):
    def setUp(self):
        self.w = World().build()
        self.old = self.make("Cell")
        self.kept = self.make("Cells")
        # a1 carries old only, a2 carries both.
        self.link(self.old, self.w.a1)
        self.link(self.old, self.w.a2)
        self.link(self.kept, self.w.a2)

    def make(self, name, tag_type=TagType.UNIT, teacher=None):
        return services.get_or_create_tag(teacher or self.w.teacher, tag_type, name)[0]

    def link(self, tag, assignment, source=LinkSource.USER):
        return AssignmentTag.objects.create(
            assignment=assignment, tag=tag, source=source
        )

    def links(self):
        return sorted(
            (str(a), str(t), s)
            for a, t, s in AssignmentTag.objects.values_list(
                "assignment_id", "tag_id", "source"
            )
        )

    def assertCode(self, caught, code):
        self.assertEqual(caught.exception.reason_code, code)


class MergeServiceTests(_MergeWorld):
    def test_items_move_to_the_kept_tag_and_the_old_tag_goes(self):
        moved = services.merge_tags(
            self.old, self.kept, expected_count=2, actor=self.w.teacher
        )
        self.assertEqual(moved, 2)
        self.assertFalse(Tag.objects.filter(pk=self.old.pk).exists())
        self.assertEqual(
            sorted(
                AssignmentTag.objects.filter(tag=self.kept).values_list(
                    "assignment_id", flat=True
                )
            ),
            sorted([self.w.a1.pk, self.w.a2.pk]),
        )
        self.assertEqual(AssignmentTag.objects.filter(assignment=self.w.a2).count(), 1)

    def test_one_event_with_ids_type_and_count_and_no_names(self):
        services.merge_tags(self.old, self.kept, expected_count=2, actor=self.w.teacher)
        (event,) = AuditEvent.objects.filter(action=TAG_MERGE)
        self.assertEqual(str(event.actor_id), str(self.w.teacher.pk))
        self.assertEqual(event.target_type, "Tag")
        self.assertEqual(str(event.target_id), str(self.old.pk))
        self.assertEqual(
            event.metadata,
            {"tag_type": "UNIT", "affected_count": 2, "kept_tag_id": str(self.kept.pk)},
        )
        self.assertNotIn("Cell", str(event.metadata))

    def test_user_wins_when_an_item_carries_both(self):
        AssignmentTag.objects.filter(tag=self.kept, assignment=self.w.a2).update(
            source=LinkSource.TOPIC_BACKFILL
        )
        AssignmentTag.objects.filter(tag=self.old, assignment=self.w.a1).update(
            source=LinkSource.TOPIC_BACKFILL
        )
        services.merge_tags(self.old, self.kept, expected_count=2)
        sources = dict(
            AssignmentTag.objects.filter(tag=self.kept).values_list(
                "assignment_id", "source"
            )
        )
        # a2: old USER + kept TOPIC_BACKFILL -> USER. a1 moves as it was.
        self.assertEqual(
            sources,
            {self.w.a2.pk: LinkSource.USER, self.w.a1.pk: LinkSource.TOPIC_BACKFILL},
        )

    def test_a_backfill_link_never_downgrades_a_user_link(self):
        AssignmentTag.objects.filter(tag=self.old, assignment=self.w.a2).update(
            source=LinkSource.TOPIC_BACKFILL
        )
        services.merge_tags(self.old, self.kept, expected_count=2)
        self.assertEqual(
            AssignmentTag.objects.get(tag=self.kept, assignment=self.w.a2).source,
            LinkSource.USER,
        )

    def test_a_changed_count_is_refused_and_nothing_changes(self):
        before = self.links()
        with self.assertRaises(services.CodedError) as caught:
            services.merge_tags(self.old, self.kept, expected_count=1)
        self.assertCode(caught, "TAG_CHANGED_SINCE_CHECK")
        self.assertEqual(self.links(), before)
        self.assertTrue(Tag.objects.filter(pk=self.old.pk).exists())
        self.assertFalse(AuditEvent.objects.filter(action=TAG_MERGE).exists())

    def test_merging_a_tag_into_itself_is_refused(self):
        with self.assertRaises(services.CodedError) as caught:
            services.merge_tags(self.old, self.old, expected_count=2)
        self.assertCode(caught, "TAG_MERGE_SAME")

    def test_merging_across_types_is_refused(self):
        subject = self.make("Biology", TagType.SUBJECT)
        with self.assertRaises(services.CodedError) as caught:
            services.merge_tags(self.old, subject, expected_count=2)
        self.assertCode(caught, "TAG_MERGE_TYPE_MISMATCH")
        self.assertEqual(
            Tag.objects.filter(pk__in=[self.old.pk, subject.pk]).count(), 2
        )

    def test_merging_across_scopes_is_not_found(self):
        foreign = self.make("Cells", teacher=self.w.other_teacher)
        with self.assertRaises(services.Http404):
            services.merge_tags(self.old, foreign, expected_count=2)
        self.assertTrue(Tag.objects.filter(pk=self.old.pk).exists())

    def test_the_teachers_cached_lists_are_refreshed(self):
        with patch("assignments.signals.bump_assignment_course_scopes_bulk") as bump:
            services.merge_tags(self.old, self.kept, expected_count=2)
        bumped = {course for call in bump.call_args_list for course in call.args[0]}
        self.assertEqual(bumped, {self.w.course_a.pk})

    def test_merge_is_zero_credit(self):
        self.assertIn("tag.merge", zero_credit.ZERO_CREDIT_OPERATIONS)
        assert_operation_is_zero_credit(
            self,
            "tag.merge",
            lambda: services.merge_tags(self.old, self.kept, expected_count=2),
        )


@flag_on
class MergeApiTests(_MergeWorld):
    def setUp(self):
        super().setUp()
        self.api = client_for(self.w.teacher)

    def merge(self, tag, into, expected_count, client=None):
        body = {"into_tag_id": str(into.pk)}
        if expected_count is not None:
            body["expected_count"] = expected_count
        return fire(client or self.api, "post", f"tags/{tag.pk}/merge", body)

    def test_preview_then_merge(self):
        preview = fire(self.api, "get", f"tags/{self.old.pk}/impact")
        count = data(preview)["affected_count"]
        self.assertEqual(count, 2)
        response = self.merge(self.old, self.kept, count)
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(
            data(response),
            {
                "affected_count": 2,
                "tag": {
                    "id": str(self.kept.pk),
                    "tag_type": "UNIT",
                    "name": "Cells",
                    "lesson_id": None,  # C3
                },
            },
        )
        self.assertEqual(
            reverse("tag-merge", kwargs={"pk": self.old.pk}),
            f"/api/v1/tags/{self.old.pk}/merge",
        )

    def test_a_stale_count_is_a_409(self):
        response = self.merge(self.old, self.kept, 5)
        self.assertEqual(response.status_code, 409, response.content[:300])
        self.assertEqual(envelope(response)["reason_code"], "TAG_CHANGED_SINCE_CHECK")

    def test_the_count_is_required(self):
        response = self.merge(self.old, self.kept, None)
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertTrue(Tag.objects.filter(pk=self.old.pk).exists())

    def test_same_and_type_refusals_are_coded(self):
        subject = self.make("Biology", TagType.SUBJECT)
        for into, code in (
            (self.old, "TAG_MERGE_SAME"),
            (subject, "TAG_MERGE_TYPE_MISMATCH"),
        ):
            with self.subTest(code=code):
                response = self.merge(self.old, into, 2)
                self.assertEqual(response.status_code, 400, response.content[:300])
                self.assertEqual(envelope(response)["reason_code"], code)

    def test_another_teachers_tag_on_either_side_is_the_house_404(self):
        theirs = self.make("Cells", teacher=self.w.other_teacher)
        for tag, into in ((self.old, theirs), (theirs, self.kept)):
            with self.subTest(tag=tag.name, into=into.name):
                response = self.merge(tag, into, 2)
                self.assertEqual(response.status_code, 404, response.content[:300])
                self.assertIn(NOT_FOUND, response.content.decode())
        self.assertEqual(Tag.objects.filter(pk__in=[self.old.pk, theirs.pk]).count(), 2)

    def test_a_malformed_kept_id_is_the_house_404(self):
        response = fire(
            self.api,
            "post",
            f"tags/{self.old.pk}/merge",
            {"into_tag_id": "nope", "expected_count": 2},
        )
        self.assertIn(response.status_code, (400, 404), response.content[:300])
        self.assertTrue(Tag.objects.filter(pk=self.old.pk).exists())

    def test_only_teachers(self):
        for user in (self.w.student, self.w.school_admin):
            with self.subTest(user=user.user_type):
                response = self.merge(self.old, self.kept, 2, client=client_for(user))
                self.assertEqual(response.status_code, 403, response.content[:300])
        self.assertTrue(Tag.objects.filter(pk=self.old.pk).exists())
