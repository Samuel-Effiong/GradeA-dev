"""Remove course Topics, push 1 (owner 2026-12-16, rulings 1B 3A; plan
docs/evidence/remove-topics/PLAN.md).

The API goes in one release: the topic routes answer the house 404, no
answer carries `topics`, `topic` or `topic_id`, and a topic field an old
caller still sends is ignored, not refused. Push 1 removes the model state
only: the column and the table stay in the database until the contract
migration (push 2), and the Celery tasks still accept a `topic_id` from a
message queued before the release.
"""

import inspect
import json
import uuid
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from rest_framework import status

from ai_processor.services import ai_processor
from ai_processor.tests import _completion
from assignments.models import Assignment, PendingAssignment
from assignments.tasks import update_assignment_background_task, upload_assignment_async
from assignments.tests_course_ownership_idor import (
    FAKE_TASK,
    CourseOwnershipFixture,
    _passthrough_extraction,
)
from assignments.tests_security import enroll, make_student
from assignments.views import AssignmentViewSet
from classrooms.models import Course
from students.models import BackgroundProcessingTask, BackgroundTaskType
from students.task_context import get_task_context

API = "/api/v1/"
STALE = str(uuid.uuid4())


class TopicRoutesAreGoneTest(CourseOwnershipFixture):
    def test_every_topic_route_is_the_house_404(self):
        assignment = self.assignment_b
        routes = (
            # The routers here take no trailing slash.
            ("get", f"{API}topics"),
            ("post", f"{API}topics"),
            ("get", f"{API}topics/{STALE}"),
            ("patch", f"{API}topics/{STALE}"),
            ("delete", f"{API}topics/{STALE}"),
            ("post", f"{API}course/{self.course_b.id}/topics"),
            (
                "patch",
                f"{API}assignments/{assignment.id}/associate-topic?topic_id={STALE}",
            ),
        )
        student = make_student("topics-student@example.com", self.school_b)
        enroll(student, self.course_b)
        for user in (self.teacher_b, student):
            self.as_user(user)
            for method, path in routes:
                with self.subTest(user=user.user_type, method=method, path=path):
                    response = getattr(self.client, method)(
                        path, {"name": "T"}, format="json"
                    )
                    self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class NoTopicInAnswersTest(CourseOwnershipFixture):
    def keys(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return json.dumps(response.json())

    def test_course_answers_carry_no_topics(self):
        self.as_user(self.teacher_b)
        for path in (f"{API}course", f"{API}course/{self.course_b.id}"):
            with self.subTest(path=path):
                self.assertNotIn('"topics"', self.keys(self.client.get(path)))
        student = make_student("topics-reader@example.com", self.school_b)
        enroll(student, self.course_b)
        self.as_user(student)
        cache.clear()
        response = self.client.get(reverse("course-my-courses"))
        self.assertNotIn('"topics"', self.keys(response))

    def test_assignment_answers_carry_no_topic(self):
        self.as_user(self.teacher_b)
        for path in (
            self.list_url(),
            self.detail_url(self.assignment_b),
        ):
            with self.subTest(path=path):
                self.assertNotIn('"topic"', self.keys(self.client.get(path)))
        student = make_student("topics-pupil@example.com", self.school_b)
        enroll(student, self.course_b)
        self.as_user(student)
        self.assertNotIn('"topic"', self.keys(self.client.get(self.list_url())))

    def test_a_stale_topic_names_on_a_course_edit_is_ignored(self):
        self.as_user(self.teacher_b)
        response = self.client.patch(
            f"{API}course/{self.course_b.id}",
            {"name": "Renamed", "topic_names": ["Fractions"]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Course.objects.get(pk=self.course_b.pk).name, "Renamed")
        self.assertNotIn("topics", response.json())


@patch(
    "assignments.views.AssignmentProcessingService.update_assignment_from_extraction",
    side_effect=_passthrough_extraction,
)
class StaleTopicFieldIsIgnoredTest(CourseOwnershipFixture):
    def setUp(self):
        super().setUp()
        self.as_user(self.teacher_b)

    def test_create(self, _extract):
        payload = self.create_payload(self.course_b, "Stale Topic Create")
        payload["topic"] = STALE
        response = self.client.post(self.list_url(), payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        self.assertTrue(Assignment.objects.filter(title="Stale Topic Create").exists())

    def test_create_async(self, _extract):
        payload = self.create_payload(self.course_b, "Stale Topic Async")
        payload["topic"] = STALE
        with patch("assignments.views.launch_processing_task", return_value=FAKE_TASK):
            response = self.client.post(
                reverse("assignment-create-async"), payload, format="json"
            )
        self.assertLess(response.status_code, 300, response.data)
        pending = PendingAssignment.objects.get(title="Stale Topic Async")
        self.assertFalse(hasattr(pending, "topic_id"))

    def test_patch_and_update_async(self, _extract):
        for url in (
            self.detail_url(self.assignment_b),
            reverse("assignment-update-async", kwargs={"pk": self.assignment_b.id}),
        ):
            with self.subTest(url=url):
                with patch(
                    "assignments.views.launch_processing_task", return_value=FAKE_TASK
                ):
                    response = self.client.patch(
                        url, {"topic": STALE, "title": "Kept"}, format="json"
                    )
                self.assertEqual(response.status_code, 200, response.data)

    def test_update_async_with_raw_input_queues_no_topic(self, _extract):
        with patch(
            "assignments.views.launch_processing_task", return_value=FAKE_TASK
        ) as launch:
            response = self.client.patch(
                reverse("assignment-update-async", kwargs={"pk": self.assignment_b.id}),
                {"topic": STALE, "raw_input": "Q1. Again"},
                format="json",
            )
        self.assertLess(response.status_code, 300, response.data)
        self.assertTrue(launch.called)
        self.assertNotIn("topic_id", launch.call_args.kwargs)

    def test_upload_async_queues_no_topic(self, _extract):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from billing.models import CreditBucket, CreditBucketType

        CreditBucket.objects.create(
            wallet=self.teacher_b.credit_wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=10_000_000,
            used_credits=0,
        )

        png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00"
            b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        with patch(
            "users.permissions.HasCreditBalance.has_permission", return_value=True
        ), patch(
            "assignments.views.launch_at_door", return_value=str(uuid.uuid4())
        ) as launch:
            response = self.client.post(
                reverse("assignment-upload-async"),
                {
                    "course": str(self.course_b.id),
                    "topic": STALE,
                    "assignments": SimpleUploadedFile(
                        "q.png", png, content_type="image/png"
                    ),
                },
                format="multipart",
            )
        self.assertLess(response.status_code, 300, response.content)
        self.assertTrue(launch.called)
        self.assertNotIn("topic_id", launch.call_args.kwargs)


class OldMessagesStillRunTest(TestCase):
    def test_the_tasks_still_accept_a_topic_id_until_push_2(self):
        for task in (update_assignment_background_task, upload_assignment_async):
            with self.subTest(task=task.name):
                self.assertIn("topic_id", inspect.signature(task.run).parameters)


class TaskContextTest(CourseOwnershipFixture):
    def test_no_topic_id_in_the_task_context(self):
        task = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher_b,
            task_type=BackgroundTaskType.ASSIGNMENT_REEXTRACTION,
            assignment=self.assignment_b,
        )
        context = get_task_context(task)
        self.assertEqual(
            context["additional_ids"]["assignment_id"], str(self.assignment_b.id)
        )
        self.assertNotIn("topic_id", context["additional_ids"])


class GenerationCourseContextTest(CourseOwnershipFixture):
    def test_the_course_context_lists_no_topics(self):
        context = AssignmentViewSet()._build_course_context(self.course_b)
        self.assertNotIn("topic", context.lower())
        self.assertIn(f"Course name: {self.course_b.name}", context)

    def test_the_system_message_drops_only_the_duplicate_topic_clause(self):
        execute = MagicMock(
            return_value=_completion(content=json.dumps({"title": "ok"}))
        )
        with patch.object(ai_processor, "execute_graded_task", execute):
            ai_processor.generate_assignment_from_prompt(
                user=object(), prompt="hi", course_context="Course name: Biology"
            )
        messages = execute.call_args.kwargs["messages"]
        framing = next(
            m["content"]
            for m in messages
            if m["role"] == "system" and "Course name: Biology" in m["content"]
        )
        self.assertNotIn("duplicates an existing one below", framing)
        self.assertIn(
            "Use it to ground any clarifying questions or topic suggestions you "
            "make, but do not assume the teacher's prompt must relate to it "
            "unless it plausibly does.",
            framing,
        )


class PushOneKeepsTheDatabaseTest(TestCase):
    """Push 1 keeps the schema: the columns (emptied) and the table stay
    until push 2, so a worker on the previous release keeps working through
    the deploy, and a rollback finds them."""

    def test_the_topic_column_and_table_are_still_in_the_database(self):
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
            self.assertIn("classrooms_topic", tables)
            for table in ("assignments_assignment", "assignments_pendingassignment"):
                columns = [
                    c.name
                    for c in connection.introspection.get_table_description(
                        cursor, table
                    )
                ]
                with self.subTest(table=table):
                    self.assertIn("topic_id", columns)

    def test_no_model_points_at_a_topic(self):
        """Only the dormant Topic model itself is left, so a course delete
        still removes its old topic rows; push 2 deletes it."""
        for model in (Assignment, PendingAssignment):
            with self.subTest(model=model.__name__):
                self.assertNotIn("topic", [f.name for f in model._meta.get_fields()])
        from classrooms.models import Topic

        self.assertEqual(
            [f.name for f in Topic._meta.get_fields() if f.is_relation],
            ["course"],
        )

    def test_deleting_a_course_with_old_topics_still_works(self):
        from classrooms.models import Session, Topic
        from users.models import CustomUser, UserTypes

        teacher = CustomUser.objects.create_user(
            email="dormant-topic@example.com",
            password="dormant-pass-123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
        )
        course = Course.objects.create(
            name="Old",
            teacher=teacher,
            session=Session.objects.create(name="T", teacher=teacher),
        )
        Topic.objects.create(name="Old topic", course=course)
        course.delete()
        self.assertFalse(Topic.objects.exists())

    def test_a_course_delete_frees_work_elsewhere_still_on_its_topics(self):
        """SM review 2026-12-16: an assignment (or a pending one) moved to
        course B still pointing at a topic of course A. With `topic` out of
        the model state Django no longer nulls that pointer, so deleting
        course A (its topics go with it) broke the foreign key at commit.
        The pointer is cleared instead and the work in course B stays."""
        from classrooms.models import Session, Topic
        from users.models import CustomUser, UserTypes

        teacher = CustomUser.objects.create_user(
            email="moved-topic@example.com",
            password="moved-pass-123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
        )
        session = Session.objects.create(name="T", teacher=teacher)
        course_a = Course.objects.create(name="A", teacher=teacher, session=session)
        course_b = Course.objects.create(name="B", teacher=teacher, session=session)
        topic = Topic.objects.create(name="Old topic", course=course_a)
        moved = Assignment.objects.create(
            course=course_b, title="Moved", raw_input="text"
        )
        pending = PendingAssignment.objects.create(
            processing_task=BackgroundProcessingTask.objects.create(
                requested_by=teacher,
                task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
            ),
            course=course_b,
            raw_input="text",
            raw_input_hash="h",
        )
        tables = ("assignments_assignment", "assignments_pendingassignment")
        with connection.cursor() as cursor:
            for table, row in zip(tables, (moved, pending), strict=True):
                cursor.execute(
                    f"UPDATE {table} SET topic_id = %s WHERE id = %s",  # nosec B608
                    [topic.pk, row.pk],
                )

        course_a.delete()
        connection.check_constraints()  # the foreign keys, as at commit

        with connection.cursor() as cursor:
            for table, row in zip(tables, (moved, pending), strict=True):
                with self.subTest(table=table):
                    cursor.execute(
                        f"SELECT topic_id FROM {table} WHERE id = %s",  # nosec B608
                        [row.pk],
                    )
                    self.assertEqual(cursor.fetchall(), [(None,)])
        self.assertFalse(Topic.objects.exists())
