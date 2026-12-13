"""A course's subject is added to every new assignment in it (owner GO
2026-12-13; plan team/PLAN_COURSE_SUBJECT_2026-12-13.md §3 and §6).

* One hook, whatever made the assignment: typed, uploaded, an AI draft, a
  copy, a copy from the library, or Django admin. It runs after the commit.
* Once: a teacher's removal holds. It never fails the assignment, costs no
  credits and is audited as automatic.
* Merging a course's subject moves the course to the kept tag; deleting it
  leaves the course without one; cached course pages follow.
"""

import base64
import importlib
import uuid
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assignments import tests_e4_reference as drafts
from assignments.models import Assignment, AssignmentStatus
from assignments.tasks import upload_assignment_async
from assignments.tests_pending_create import PendingBase
from assignments.tests_typed_assignment_format import EXTRACT, payload
from audit.models import AuditEvent
from AutoGrader.reason_codes import CodedError
from AutoGrader.testing.concurrency import run_concurrently
from billing.testing.zero_credit import assert_operation_is_zero_credit
from classrooms.models import Course
from classrooms.tests_e2_fixtures import copy_on
from library.tests_library import _Library, body
from tags._c1_test_fixtures import World, client_for, data, fire, flag_off, flag_on
from tags.models import AssignmentTag, LinkSource, Tag, TagType

services = importlib.import_module("tags.services")

PREPARE = "assignments.services.AssignmentProcessingService.prepare_ai_content"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def subject(teacher, name="Biology"):
    return services.get_or_create_tag(teacher, TagType.SUBJECT, name)[0]


def tags_of(assignment):
    pk = getattr(assignment, "pk", assignment)
    return set(
        AssignmentTag.objects.filter(assignment_id=pk).values_list(
            "tag__name", flat=True
        )
    )


def give(course, tag):
    Course.objects.filter(pk=course.pk).update(subject_tag=tag)


# --- every way to make an assignment -------------------------------------------


@flag_on
class TypedAndUploadedTests(PendingBase):
    def setUp(self):
        super().setUp()
        self.tag = subject(self.teacher)
        give(self.course, self.tag)

    def file(self):
        return SimpleUploadedFile("q.png", PNG, content_type="image/png")

    def upload_async(self, while_reading=None):
        def ai(*args, **kwargs):
            if while_reading:
                while_reading()
            return payload()

        with patch(PREPARE, return_value=[{"type": "text", "text": "x"}]):
            with patch(EXTRACT, side_effect=ai):
                upload_assignment_async.apply(
                    kwargs={
                        "user_id": str(self.teacher.id),
                        "course_id": str(self.course.id),
                        "topic_id": None,
                        "session_id": None,
                        "file_payload": {
                            "name": "q.png",
                            "content_type": "image/png",
                            "content_b64": base64.b64encode(PNG).decode(),
                        },
                        "prompt_text": "Analyze the assignment",
                        "file_name": "q.png",
                    }
                )
        return Assignment.objects.get()

    def test_typed(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.post(url="assignment-list")
        self.assertEqual(response.status_code, 202, response.content[:300])
        self.assertEqual(tags_of(Assignment.objects.get()), {"Biology"})

    def test_typed_in_the_background_only_once_ready(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.create()
        self.assertFalse(AssignmentTag.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.run_task()
        self.assertEqual(tags_of(Assignment.objects.get()), {"Biology"})

    def test_uploaded(self):
        with patch(PREPARE, return_value=[{"type": "text", "text": "x"}]):
            with patch(EXTRACT, side_effect=lambda *a, **k: payload()):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        reverse("assignment-upload"),
                        {"course": str(self.course.id), "assignments": self.file()},
                        format="multipart",
                    )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(tags_of(Assignment.objects.get()), {"Biology"})

    def test_uploaded_in_the_background(self):
        with self.captureOnCommitCallbacks(execute=True):
            made = self.upload_async()
        self.assertEqual(tags_of(made), {"Biology"})

    def test_a_subject_changed_while_the_file_is_read_is_the_one_used(self):
        new = subject(self.teacher, "Chemistry")
        with self.captureOnCommitCallbacks(execute=True):
            made = self.upload_async(lambda: give(self.course, new))
        self.assertEqual(tags_of(made), {"Chemistry"})


@copy_on
@flag_on
class DraftAndCopyTests(TestCase):
    def setUp(self):
        self.w = World().build()
        self.teacher = self.w.teacher
        self.tag = subject(self.teacher)
        self.course = self.w.course(self.teacher, "Period 2")
        give(self.course, self.tag)
        self.client_t = client_for(self.teacher)

    def test_a_copy_keeps_its_own_tags_and_gains_the_subject(self):
        own = services.get_or_create_tag(self.teacher, TagType.UNIT, "Cells")[0]
        services.set_assignment_tags(self.w.a1, [own.pk], teacher=self.teacher)
        with self.captureOnCommitCallbacks(execute=True):
            response = fire(
                self.client_t,
                "post",
                f"assignments/{self.w.a1.pk}/copy",
                {"course_id": str(self.course.pk)},
            )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            tags_of(Assignment.objects.get(course=self.course)), {"Cells", "Biology"}
        )
        self.assertEqual(tags_of(self.w.a1), {"Cells"})

    def test_a_bulk_copy_that_already_has_it_gets_one_link(self):
        services.set_assignment_tags(self.w.a1, [self.tag.pk], teacher=self.teacher)
        copying = importlib.import_module("assignments.copy")
        with self.captureOnCommitCallbacks(execute=True):
            results = copying.bulk_copy(
                [self.w.a1.pk, self.w.a2.pk], self.course.pk, actor=self.teacher
            )
        self.assertTrue(all(row["ok"] for row in results), results)
        made = Assignment.objects.filter(course=self.course)
        self.assertEqual(
            list(
                AssignmentTag.objects.filter(assignment__in=made).values_list(
                    "tag_id", flat=True
                )
            ),
            [self.tag.pk] * 2,
        )

    def test_made_in_django_admin_or_anywhere_else(self):
        with self.captureOnCommitCallbacks(execute=True):
            made = self.w.assignment(self.course)
        self.assertEqual(tags_of(made), {"Biology"})


@override_settings(TAGS_ENABLED=True, LESSONS_ENABLED=True)
class LessonDraftTests(drafts.GenerateRouteBase):
    def test_a_saved_draft_keeps_both_the_lesson_and_the_subject(self):
        give(self.course, subject(self.teacher))
        response, _ = self.post(
            {"prompt": "Make a quiz.", "reference_lesson_id": str(self.lesson.pk)}
        )
        self.assertEqual(response.status_code, 201, response.content)
        with self.captureOnCommitCallbacks(execute=True):
            saved = self.client.post(
                reverse(
                    drafts.SAVE, kwargs={"message_id": response.data["message_id"]}
                ),
                {"status": AssignmentStatus.DRAFT},
                format="json",
            )
        self.assertEqual(saved.status_code, 201, saved.content)
        self.assertEqual(tags_of(saved.data["id"]), {self.lesson.title, "Biology"})


@override_settings(DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True)
class LibraryTests(_Library):
    def test_a_copy_from_the_library(self):
        entry = body(self.copy_in(self.t1, [self.a1.pk]))["results"][0]["entry_id"]
        give(self.course2, subject(self.t2))
        with self.captureOnCommitCallbacks(execute=True):
            result = body(self.copy_out(self.t2, [entry], self.course2))["results"][0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(tags_of(result["assignment_id"]), {"Fractions", "Biology"})


# --- the rules of the hook ------------------------------------------------------


@flag_on
class HookTests(TestCase):
    def setUp(self):
        cache.clear()
        self.w = World().build()
        self.teacher, self.course = self.w.teacher, self.w.course_a
        self.tag = subject(self.teacher)
        give(self.course, self.tag)

    def make(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.w.assignment(self.course)

    def test_once_only_so_a_removal_holds(self):
        made = self.make()
        services.set_assignment_tags(made, [], teacher=self.teacher)
        with self.captureOnCommitCallbacks(execute=True):
            made.refresh_from_db()
            made.title = "Edited"
            made.save()
            fire(
                client_for(self.teacher),
                "patch",
                f"assignments/{made.pk}",
                {"title": "Edited again"},
            )
        self.assertEqual(tags_of(made), set())

    def test_changing_the_course_subject_leaves_existing_assignments(self):
        made = self.make()
        with self.captureOnCommitCallbacks(execute=True):
            fire(
                client_for(self.teacher),
                "patch",
                f"course/{self.course.pk}",
                {"subject_tag_id": str(subject(self.teacher, "Chemistry").pk)},
            )
        self.assertEqual(tags_of(made), {"Biology"})
        self.assertEqual(tags_of(self.w.a1), set())

    def test_moving_to_another_course_adds_nothing(self):  # owner, Q1 B
        other = self.w.course(self.teacher)
        made = self.w.assignment(other)
        with self.captureOnCommitCallbacks(execute=True):
            response = fire(
                client_for(self.teacher),
                "patch",
                f"assignments/{made.pk}",
                {"course": str(self.course.pk)},
            )
        self.assertEqual(response.status_code, 200, response.content)
        made.refresh_from_db()
        self.assertEqual(made.course_id, self.course.pk)
        self.assertEqual(tags_of(made), set())

    def test_an_error_leaves_the_assignment_saved_and_logs_ids_only(self):
        with patch("tags.services._refresh_assignment_lists", side_effect=ValueError):
            with self.assertLogs("tags.services", "ERROR") as logs:
                made = self.make()
        self.assertTrue(Assignment.objects.filter(pk=made.pk).exists())
        self.assertEqual(tags_of(made), set())
        self.assertIn(str(made.pk), logs.output[0])
        self.assertNotIn(made.title, "".join(logs.output))
        self.assertNotIn("Biology", "".join(logs.output))

    def test_one_automatic_event_and_a_chosen_link(self):
        made = self.make()
        event = AuditEvent.objects.get(action="ASSIGNMENT_TAGS_SET")
        self.assertEqual(str(event.target_id), str(made.pk))
        self.assertEqual(str(event.actor_id), str(self.teacher.pk))
        self.assertEqual(
            event.metadata, {"course_id": str(self.course.pk), "automatic": True}
        )
        self.assertEqual(event.before, {"tag_ids": []})
        self.assertEqual(event.after, {"tag_ids": [str(self.tag.pk)]})
        self.assertEqual(AssignmentTag.objects.get().source, LinkSource.USER)

    def test_it_costs_nothing(self):
        made = self.w.assignment(self.course)
        assert_operation_is_zero_credit(
            self, "tag.course_subject", lambda: services.add_course_subject(made.pk)
        )
        self.assertEqual(tags_of(made), {"Biology"})

    def between_read_and_lock(self, *changes):
        """Run the hook with one of `changes` made just before each of its
        tag locks; returns the assignment and how many locks it tried."""
        made = self.w.assignment(self.course)
        real, left, calls = services.lock_course_subject, list(changes), []

        def lock(teacher, tag_id):
            calls.append(tag_id)
            if left:
                left.pop(0)()
            return real(teacher, tag_id)

        with patch("tags.services.lock_course_subject", lock):
            with self.assertNoLogs("tags.services", "ERROR"):
                services.add_course_subject(made.pk)
        return made, len(calls)

    def test_a_merge_after_the_read_still_adds_the_kept_tag(self):
        kept = subject(self.teacher, "Science")
        made, locks = self.between_read_and_lock(
            lambda: services.merge_tags(self.tag, kept, 0)
        )
        self.assertEqual((tags_of(made), locks), ({"Science"}, 2))
        event = AuditEvent.objects.get(action="ASSIGNMENT_TAGS_SET")
        self.assertEqual(event.after, {"tag_ids": [str(kept.pk)]})

    def test_a_delete_after_the_read_adds_nothing(self):
        made, locks = self.between_read_and_lock(
            lambda: services.delete_tag(self.tag, 0)
        )
        self.assertEqual((tags_of(made), locks), (set(), 1))

    def test_it_looks_again_only_once(self):
        second, third = subject(self.teacher, "B"), subject(self.teacher, "C")
        made, locks = self.between_read_and_lock(
            lambda: services.merge_tags(self.tag, second, 0),
            lambda: services.merge_tags(second, third, 0),
        )
        self.assertEqual((tags_of(made), locks), (set(), 2))

    def test_a_full_assignment_is_left_alone(self):
        made = self.w.assignment(self.course)
        own = [
            services.get_or_create_tag(self.teacher, TagType.UNIT, f"U{n}")[0].pk
            for n in range(services.MAX_TAGS_PER_ASSIGNMENT)
        ]
        services.set_assignment_tags(made, own, teacher=self.teacher)
        services.add_course_subject(made.pk)
        self.assertEqual(len(tags_of(made)), services.MAX_TAGS_PER_ASSIGNMENT)
        self.assertNotIn("Biology", tags_of(made))

    def test_nothing_without_a_subject_of_the_courses_own_teacher(self):
        for tag in (None, subject(self.w.other_teacher)):
            give(self.course, tag)
            self.assertEqual(tags_of(self.make()), set())

    def test_nothing_while_tags_are_off(self):
        with flag_off:
            made = self.make()
        self.assertEqual(tags_of(made), set())

    def test_a_loaded_fixture_gets_nothing(self):
        now = timezone.now()
        row = Assignment(course=self.course, title="Loaded", total_points=1)
        row.created_at = row.updated_at = now
        with self.captureOnCommitCallbacks(execute=True):
            row.save_base(raw=True, force_insert=True)
        self.assertEqual(tags_of(row), set())

    def test_the_assignment_list_shows_it_at_once(self):
        client = client_for(self.teacher)

        def shown(pk):
            rows = data(fire(client, "get", "assignments"))["results"]
            row = next(r for r in rows if r["id"] == str(pk))
            return [t["name"] for t in row["tags"]]

        made = self.w.assignment(self.course)
        self.assertEqual(shown(made.pk), [])  # cached without it
        services.add_course_subject(made.pk)
        self.assertEqual(shown(made.pk), ["Biology"])


# --- the course when its tag changes -------------------------------------------


@flag_on
class TagChangeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.w = World().build()
        self.teacher, self.course = self.w.teacher, self.w.course_a
        self.tag = subject(self.teacher)
        give(self.course, self.tag)
        self.client_t = client_for(self.teacher)
        self.assertEqual(self.shown(), "Biology")  # cached

    def shown(self):
        names = set()
        row = data(fire(self.client_t, "get", f"course/{self.course.pk}"))
        rows = data(fire(self.client_t, "get", "course"))["results"]
        for found in (row, rows[0]):
            names.add(found["subject"] and found["subject"]["name"])
        self.assertEqual(len(names), 1)
        return names.pop()

    def test_a_rename_shows_at_once(self):
        services.rename_tag(self.tag, "Life science")
        self.assertEqual(self.shown(), "Life science")

    def test_a_merge_moves_the_course_and_shows_at_once(self):
        kept = subject(self.teacher, "Science")
        self.assertEqual(services.tag_impact(self.tag), 0)
        services.merge_tags(self.tag, kept, 0)
        self.course.refresh_from_db()
        self.assertEqual(self.course.subject_tag_id, kept.pk)
        self.assertEqual(self.shown(), "Science")

    def test_a_delete_empties_only_the_subject(self):
        other = self.w.course(self.teacher)
        give(other, subject(self.teacher, "Chemistry"))
        self.assertEqual(services.delete_tag(self.tag, 0), 0)
        self.course.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(self.course.subject_tag_id)
        self.assertIsNotNone(other.subject_tag_id)

    def test_a_deleted_subject_leaves_the_page_at_once(self):
        services.delete_tag(self.tag, 0)
        self.assertIsNone(self.shown())

    def test_deleting_the_teacher_takes_the_course_and_the_tag(self):
        self.teacher.delete()
        self.assertFalse(Course.objects.filter(pk=self.course.pk).exists())
        self.assertFalse(Tag.objects.filter(pk=self.tag.pk).exists())


class RaceTests(TransactionTestCase):
    """Two real connections: the hook against a delete, and against a merge."""

    ROUNDS = 25

    def race(self, change, after):
        with flag_on:
            w = World().build()
            for number in range(self.ROUNDS):
                with flag_off:
                    made = w.assignment(w.course_a)
                tag = subject(w.teacher, f"Old {number}")
                kept = subject(w.teacher, f"Kept {number}")
                give(w.course_a, tag)

                def worker(i, tag=tag, kept=kept, made=made):
                    if i == 0:
                        return services.add_course_subject(made.pk)
                    return change(tag, kept)

                _, errors = run_concurrently(worker, 2, test=self)
                course = Course.objects.get(pk=w.course_a.pk)
                for error in errors:
                    self.assertIsInstance(error, CodedError)
                    self.assertEqual(error.reason_code, "TAG_CHANGED_SINCE_CHECK")
                links = set(
                    AssignmentTag.objects.filter(assignment=made).values_list(
                        "tag_id", flat=True
                    )
                )
                if errors:  # the hook went first: the count had changed
                    self.assertEqual(links, {tag.pk})
                    self.assertEqual(course.subject_tag_id, tag.pk)
                else:
                    # The change went first: the assignment has the subject the
                    # course has now (the kept tag), or none after a delete.
                    self.assertEqual(course.subject_tag_id, after and kept.pk)
                    self.assertEqual(links, {kept.pk} if after else set())

    def test_against_a_delete(self):
        self.race(lambda tag, kept: services.delete_tag(tag, 0), after=None)

    def test_against_a_merge(self):
        self.race(lambda tag, kept: services.merge_tags(tag, kept, 0), after=True)

    def test_the_tag_is_added_in_its_own_transaction_after_the_commit(self):
        with flag_on:
            w = World().build()
            give(w.course_a, subject(w.teacher))
            with transaction.atomic():
                made = w.assignment(w.course_a)
                self.assertEqual(tags_of(made), set())
            self.assertEqual(tags_of(made), {"Biology"})
            self.assertFalse(connection.in_atomic_block)

    def test_an_assignment_gone_by_then_is_no_error(self):
        with flag_on, self.assertNoLogs("tags.services", "ERROR"):
            self.assertIsNone(services.add_course_subject(uuid.uuid4()))
