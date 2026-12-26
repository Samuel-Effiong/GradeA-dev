"""An assignment being made from typed text does not exist until it is ready
(owner, 2026-12-13).

create-async used to save a DRAFT before the AI had read the text, so it
showed in every list with no questions, and stayed there when processing
failed. Now the request writes a PendingAssignment, which no list, count,
dashboard or export reads, and the worker makes the Assignment, under the id
the 202 promised, in the one transaction that marks the task SUCCESS.

Only the AI call and the Celery dispatch are replaced.

    python manage.py test assignments.tests_pending_create
"""

import re
import uuid
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient

from assignments.models import Assignment, AssignmentStatus, PendingAssignment
from assignments.tasks import extract_assignment_background_task
from assignments.tests_rigor import RigorFixtureMixin
from assignments.tests_typed_assignment_format import (
    EXTRACT,
    TypedBase,
    give_credits,
    payload,
)
from audit.enums import AuditAction, AuditOutcome
from audit.models import AuditEvent
from classrooms.models import Course, CourseCategory
from students.models import BackgroundProcessingTask, BackgroundTaskType
from students.task_tracking import (
    attach_celery_task,
    cancel_processing_task,
    create_processing_task,
)
from users.models import CustomUser, UserTypes

TEXT = "Q1. Explain SECRET-TEXT-MARKER. (10 points)"
LAUNCH = "assignments.views.launch_processing_task"
STALE_AFTER = timedelta(hours=6)


def sweep():
    return import_module("assignments.pending").sweep()


class PendingBase(TypedBase):
    def setUp(self):
        super().setUp()
        give_credits(self.teacher)
        self.launched = []

    def launch(self, task, row, *args, **kwargs):
        """The dispatch, without a broker: the message is kept for run()."""
        celery_id = str(uuid.uuid4())
        attach_celery_task(row.id, celery_id)
        self.launched.append((args, {**kwargs, "processing_task_id": str(row.id)}))
        return SimpleNamespace(id=celery_id)

    def post(self, title="Mine", url="assignment-create-async", **extra):
        body = {"course": str(self.course.id), "raw_input": TEXT, **extra}
        if title is not None:
            body["title"] = title
        with patch(LAUNCH, side_effect=self.launch):
            with patch(EXTRACT, side_effect=lambda *a, **k: payload()):
                return self.client.post(reverse(url), body, format="json")

    def create(self, **kwargs):
        """The 202's body and the task row."""
        response = self.post(**kwargs)
        self.assertEqual(response.status_code, 202, response.content[:300])
        row = BackgroundProcessingTask.objects.get(
            celery_task_id=response.data["task_id"]
        )
        return response.data, row

    def run_task(self, answer=None, message=-1):
        """Deliver the message; returns the AI mock. `answer` is an error to
        raise, or something to call while the AI is working."""

        def ai(*args, **kwargs):
            if isinstance(answer, BaseException):
                raise answer
            if answer is not None:
                answer()
            return payload()

        args, kwargs = self.launched[message]
        with patch(EXTRACT, side_effect=ai) as mock:
            extract_assignment_background_task.apply(args=args, kwargs=kwargs)
        return mock

    def detail(self, pk, client=None):
        url = reverse("assignment-detail", args=[str(pk)])
        return (client or self.client).get(url)

    def assert_gone(self, row, status):
        row.refresh_from_db()
        self.assertEqual(row.status, status)
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(PendingAssignment.objects.exists())

    def events(self, outcome):
        return AuditEvent.objects.filter(
            action=AuditAction.ASSIGNMENT_CREATE, outcome=outcome
        )


class WhileProcessing(PendingBase):
    def test_no_assignment_exists_so_nothing_can_show_one(self):
        body, row = self.create()
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(self.events(AuditOutcome.SUCCESS).exists())
        self.assertEqual(
            str(PendingAssignment.objects.get().id), str(body["assignment_id"])
        )
        self.assertIsNone(row.assignment_id)
        listed = self.client.get(reverse("assignment-list"))
        self.assertNotIn("Mine", str(listed.data))

    def test_the_teacher_can_read_it_by_its_id(self):
        body, _ = self.create(status="PUBLISHED")
        reply = self.detail(body["assignment_id"])
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.data["id"], str(body["assignment_id"]))
        self.assertEqual(reply.data["title"], "Mine")
        self.assertEqual(reply.data["status"], "DRAFT")
        self.assertEqual(reply.data["requested_status"], "PUBLISHED")
        self.assertIsNotNone(reply.data["created_at"])

    @override_settings(TAGS_ENABLED=True)
    def test_it_has_no_tags_yet(self):
        body, _ = self.create()
        self.assertEqual(self.detail(body["assignment_id"]).data["tags"], [])

    def test_every_other_action_on_it_is_a_404(self):
        body, _ = self.create()
        url = reverse("assignment-detail", args=[str(body["assignment_id"])])
        self.assertEqual(self.client.patch(url, {"title": "x"}).status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertTrue(PendingAssignment.objects.exists())

    def test_nobody_else_can_read_it(self):
        body, _ = self.create()
        for user_type in (UserTypes.TEACHER, UserTypes.STUDENT):
            with self.subTest(user_type):
                other = CustomUser.objects.create_user(
                    email=f"{user_type.lower()}.other@example.com",
                    password="testpass123",  # pragma: allowlist secret
                    user_type=user_type,
                )
                client = APIClient()
                client.force_authenticate(user=other)
                reply = self.detail(body["assignment_id"], client)
                self.assertEqual(reply.status_code, 404)

    def test_the_task_status_names_the_promised_assignment(self):
        body, _ = self.create()
        url = reverse("task-task-status", args=[str(body["task_id"])])
        context = self.client.get(url).data
        self.assertEqual(context["resource_id"], str(body["assignment_id"]))
        self.assertEqual(
            context["additional_ids"],
            {
                "assignment_id": str(body["assignment_id"]),
                "course_id": str(self.course.id),
            },
        )

    def test_a_teacher_who_lost_the_course_cannot_read_or_cancel_the_task(self):
        # H-38: the task's course is reached through the pending row.
        body, row = self.create()
        Course.objects.filter(pk=self.course.pk).update(teacher=None)
        for name in ("task-task-status", "task-cancel"):
            url = reverse(name, args=[str(body["task_id"])])
            call = self.client.post if "cancel" in name else self.client.get
            self.assertEqual(call(url).status_code, 404, name)
        self.assertEqual(self.detail(body["assignment_id"]).status_code, 404)

    def test_the_text_is_not_logged(self):
        with self.assertLogs(level="DEBUG") as logs:
            self.create()
            self.run_task(OSError("provider down"))
        self.assertNotIn("SECRET-TEXT-MARKER", "\n".join(logs.output))


class OnSuccess(PendingBase):
    def test_it_appears_once_ready_under_the_promised_id(self):
        due = timezone.now() + timedelta(days=9)
        body, row = self.create(status="PUBLISHED", due_date=due.isoformat())
        self.run_task()
        assignment = Assignment.objects.get()
        self.assertEqual(str(assignment.id), str(body["assignment_id"]))
        self.assertTrue(assignment.questions)
        self.assertEqual(assignment.status, AssignmentStatus.PUBLISHED)
        self.assertIsNone(assignment.requested_status)
        self.assertEqual(assignment.title, "Mine")
        self.assertEqual(assignment.due_date, due)
        self.assertIsNotNone(assignment.raw_input_hash)
        self.assertFalse(PendingAssignment.objects.exists())
        row.refresh_from_db()
        self.assertEqual((row.status, row.assignment), ("SUCCESS", assignment))
        self.assertEqual(self.detail(assignment.id).status_code, 200)
        self.assertIn("Mine", str(self.client.get(reverse("assignment-list")).data))

    def test_it_is_audited_once_when_it_is_made(self):
        body, _ = self.create()
        self.run_task()
        event = self.events(AuditOutcome.SUCCESS).get()
        self.assertEqual(str(event.target_id), str(body["assignment_id"]))
        self.assertEqual(event.actor_id, self.teacher.id)
        self.assertEqual(event.metadata["course_id"], str(self.course.id))
        self.assertFalse(self.events(AuditOutcome.FAILURE).exists())

    def test_a_category_deleted_meanwhile_leaves_it_unfiled(self):
        category = CourseCategory.objects.create(name="Essays", course=self.course)
        self.create()
        PendingAssignment.objects.update(category=category)
        self.run_task(category.delete)
        self.assertIsNone(Assignment.objects.get().category)

    def test_the_save_and_the_success_mark_are_one_transaction(self):
        _, row = self.create()
        with patch(
            "assignments.pending.update_processing_task", side_effect=OSError("db")
        ):
            self.run_task()
        self.assertFalse(Assignment.objects.exists())


class OnFailure(PendingBase):
    def test_it_never_appears_and_the_same_text_can_be_sent_again(self):
        body, row = self.create()
        self.run_task(OSError("provider down"))
        self.assert_gone(row, "FAILURE")
        self.assertTrue(row.error)
        self.assertEqual(self.detail(body["assignment_id"]).status_code, 404)
        _, again = self.create()
        self.run_task()
        again.refresh_from_db()
        self.assertEqual(again.status, "SUCCESS")
        self.assertEqual(Assignment.objects.count(), 1)

    def test_the_failure_is_audited_with_ids_and_the_code_only(self):
        from assignments.exceptions import AssignmentExtractionFailedError

        body, _ = self.create()
        self.run_task(AssignmentExtractionFailedError())
        event = self.events(AuditOutcome.FAILURE).get()
        self.assertEqual(str(event.target_id), str(body["assignment_id"]))
        self.assertEqual(event.reason_code, "ASSIGNMENT_EXTRACTION_FAILED")
        self.assertEqual(event.metadata, {"course_id": str(self.course.id)})

    def test_the_failure_is_recorded_under_the_tasks_reference(self):
        # Error reference (owner OK, 2026-12-26): tasks/status gives the
        # row's trace_id as `reference`; the failure event must carry it,
        # not an id minted where the task ended.
        from assignments.exceptions import AssignmentExtractionFailedError

        _, row = self.create()
        self.run_task(AssignmentExtractionFailedError())
        row.refresh_from_db()
        self.assertIsNotNone(row.trace_id)
        event = self.events(AuditOutcome.FAILURE).get()
        self.assertEqual(event.trace_id, row.trace_id)

    def test_an_unreachable_broker_answers_503_and_leaves_nothing(self):
        with patch.object(
            extract_assignment_background_task,
            "delay",
            side_effect=RedisConnectionError("down"),
        ):
            response = self.client.post(
                reverse("assignment-create-async"),
                {"course": str(self.course.id), "raw_input": TEXT, "title": "Mine"},
                format="json",
            )
        self.assertEqual(response.status_code, 503)
        self.assert_gone(BackgroundProcessingTask.objects.get(), "FAILURE")
        self.create()

    def test_a_course_lost_before_the_run_stops_it_before_the_ai_call(self):
        _, row = self.create()
        Course.objects.filter(pk=self.course.pk).update(teacher=None)
        self.run_task().assert_not_called()
        self.assert_gone(row, "FAILURE")
        self.assertEqual(row.error, "This course wasn't found.")

    def test_a_course_lost_during_the_run_fails_it(self):
        def lose():
            Course.objects.filter(pk=self.course.pk).update(teacher=None)

        for name, during in (("teacher", lose), ("deleted", self.course.delete)):
            with self.subTest(name):
                _, row = self.create()
                self.run_task(during)
                self.assert_gone(row, "FAILURE")
                self.assertEqual(row.error, "This course wasn't found.")
                Course.objects.filter(pk=self.course.pk).update(teacher=self.teacher)

    def test_a_taken_id_fails_it_and_leaves_the_other_assignment_alone(self):
        body, row = self.create()

        def take_the_id():
            Assignment.objects.create(
                id=body["assignment_id"], title="Other", course=self.course
            )

        self.run_task(take_the_id)
        row.refresh_from_db()
        self.assertEqual(row.status, "FAILURE")
        self.assertEqual(Assignment.objects.get().title, "Other")
        self.assertFalse(PendingAssignment.objects.exists())

    def test_the_same_assignment_made_meanwhile_is_the_duplicate_refusal(self):
        _, row = self.create()
        digest = PendingAssignment.objects.get().raw_input_hash

        def make_it():
            Assignment.objects.create(
                title="Mine", course=self.course, raw_input_hash=digest
            )

        self.run_task(make_it)
        row.refresh_from_db()
        self.assertEqual(row.reason_code, "ASSIGNMENT_ALREADY_EXISTS")
        self.assertEqual(Assignment.objects.count(), 1)


class OnCancel(PendingBase):
    def test_cancelled_while_queued_or_running_it_never_appears(self):
        _, queued = self.create()
        cancel_processing_task(queued)
        self.assert_gone(queued, "CANCELLED")
        self.run_task().assert_not_called()
        self.assert_gone(queued, "CANCELLED")

        _, running = self.create()
        self.run_task(lambda: cancel_processing_task(running))
        self.assert_gone(running, "CANCELLED")
        self.assertFalse(self.events(AuditOutcome.FAILURE).exists())

    def test_a_cancel_after_it_is_ready_keeps_it(self):
        _, row = self.create()
        self.run_task()
        cancel_processing_task(row)
        self.assertEqual(Assignment.objects.count(), 1)

    def test_a_row_made_before_this_change_is_kept_once_it_has_questions(self):
        for questions, kept in ((None, False), (payload()["questions"], True)):
            with self.subTest(kept=kept):
                assignment = self.make_assignment()
                Assignment.objects.update(questions=questions)
                row = create_processing_task(
                    requested_by=self.teacher,
                    task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
                    assignment=assignment,
                )
                cancel_processing_task(row)
                self.assertEqual(Assignment.objects.exists(), kept)


class Duplicates(PendingBase):
    def envelope(self, response, code):
        self.assertEqual(response.status_code, 409, response.content[:300])
        envelope = response.json()["error"]["field_errors"]
        self.assertEqual(envelope["reason_code"], code)
        return envelope

    def test_one_still_processing_is_refused_with_its_task(self):
        body, _ = self.create()
        for url in ("assignment-create-async", "assignment-list"):
            with self.subTest(url):
                envelope = self.envelope(
                    self.post(url=url), "ASSIGNMENT_STILL_PROCESSING"
                )
                self.assertEqual(envelope["params"], {"task_id": str(body["task_id"])})
        self.assertEqual(PendingAssignment.objects.count(), 1)
        self.assertEqual(BackgroundProcessingTask.objects.count(), 1)

    def test_the_task_is_named_only_to_the_teacher_who_started_it(self):
        self.create()
        other = CustomUser.objects.create_user(
            email="new.owner@example.com",
            password="testpass123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
        )
        give_credits(other)
        Course.objects.filter(pk=self.course.pk).update(teacher=other)
        self.client.force_authenticate(user=other)
        envelope = self.envelope(self.post(), "ASSIGNMENT_STILL_PROCESSING")
        self.assertEqual(envelope["params"], {})

    def test_one_that_is_ready_is_the_refusal_it_was(self):
        self.create()
        self.run_task()
        self.envelope(self.post(), "ASSIGNMENT_ALREADY_EXISTS")
        self.assertFalse(PendingAssignment.objects.exists())
        self.assertEqual(BackgroundProcessingTask.objects.count(), 1)

    def test_one_whose_task_ended_is_replaced(self):
        # The billing hold sweep fails a task without going through
        # update_processing_task, so its pending row can outlive it.
        for url in ("assignment-create-async", "assignment-list"):
            with self.subTest(url):
                _, row = self.create(title=url)
                BackgroundProcessingTask.objects.filter(pk=row.pk).update(
                    status="FAILURE"
                )
                self.assertEqual(self.post(title=url, url=url).status_code, 202)

    def test_untitled_or_different_ones_are_not_duplicates(self):
        for title in (None, None, "One", "Two"):
            self.assertEqual(self.post(title=title).status_code, 202)


class Redelivery(PendingBase):
    def test_a_failed_one_is_not_brought_back(self):
        _, row = self.create()
        self.run_task(OSError("provider down"))
        row.refresh_from_db()
        before = (row.status, row.error, row.reason_code)
        self.run_task().assert_not_called()
        self.assert_gone(row, "FAILURE")
        self.assertEqual((row.status, row.error, row.reason_code), before)

    def test_one_failed_by_the_sweep_during_the_ai_call_is_not_saved(self):
        _, row = self.create()

        def swept():
            BackgroundProcessingTask.objects.update(
                updated_at=timezone.now() - STALE_AFTER - timedelta(minutes=1)
            )
            sweep()

        self.run_task(swept)
        self.assert_gone(row, "FAILURE")
        self.assertIn("stopped unexpectedly", row.error)

    def test_a_finished_one_is_not_read_again(self):
        self.create()
        self.run_task()
        self.run_task().assert_not_called()
        self.assertEqual(self.events(AuditOutcome.SUCCESS).count(), 1)

    def test_work_queued_before_this_change_still_runs(self):
        assignment = Assignment.objects.create(title="Old", course=self.course)
        row = create_processing_task(
            requested_by=self.teacher,
            task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
            assignment=assignment,
        )
        args = (str(self.teacher.id), str(assignment.id), [{"type": "text"}])
        self.launched.append((args, {"processing_task_id": str(row.id)}))
        self.run_task().assert_called_once()
        row.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(row.status, "SUCCESS")
        self.assertTrue(assignment.questions)


class Sweep(PendingBase):
    def age(self, row, by):
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            updated_at=timezone.now() - by
        )

    def test_it_fails_what_stopped_and_leaves_what_is_still_moving(self):
        _, stuck = self.create(title="Stuck")
        _, live = self.create(title="Live")
        _, ended = self.create(title="Ended")
        self.age(stuck, STALE_AFTER + timedelta(minutes=1))
        self.age(live, STALE_AFTER - timedelta(minutes=5))
        BackgroundProcessingTask.objects.filter(pk=ended.pk).update(status="FAILURE")
        self.assertEqual(sweep(), {"stopped": 1, "cleared": 1})
        self.assertEqual(PendingAssignment.objects.get().title, "Live")
        stuck.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual((stuck.status, live.status), ("FAILURE", "PENDING"))
        self.assertIn("stopped unexpectedly", stuck.error)
        self.assertEqual(self.events(AuditOutcome.FAILURE).count(), 2)

    def test_a_task_that_moves_after_it_was_listed_is_left_alone(self):
        _, row = self.create()
        self.age(row, STALE_AFTER + timedelta(minutes=1))
        with patch("assignments.pending._stale_ids", return_value=[row.pk]):
            self.age(row, timedelta(0))
            self.assertEqual(sweep()["stopped"], 0)
        self.assertTrue(PendingAssignment.objects.exists())

    def test_an_empty_table_costs_one_query(self):
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(sweep(), {"stopped": 0, "cleared": 0})
        self.assertLessEqual(len(queries), 1)


class Deletion(PendingBase):
    def test_the_text_goes_with_the_course(self):
        self.create()
        self.course.delete()
        self.assertFalse(PendingAssignment.objects.exists())

    def test_the_text_goes_with_the_teacher(self):
        self.create()
        self.teacher.delete()
        self.assertFalse(PendingAssignment.objects.exists())


class DispatchedAfterTheCommit(RigorFixtureMixin, TransactionTestCase):
    """The worker can only find rows that are committed."""

    def test_the_message_goes_out_once_the_rows_are_saved(self):
        course = self.make_course()
        give_credits(course.teacher)
        seen = []

        def launch(task, row, *args, **kwargs):
            seen.append(transaction.get_connection().in_atomic_block)
            return SimpleNamespace(id=str(uuid.uuid4()))

        client = APIClient()
        client.force_authenticate(user=course.teacher)
        with patch(LAUNCH, side_effect=launch):
            response = client.post(
                reverse("assignment-create-async"),
                {"course": str(course.id), "raw_input": TEXT, "title": "Mine"},
                format="json",
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(seen, [False])


class OnlyTheCreatePathReadsIt(SimpleTestCase):
    """A list or a count that read PendingAssignment would show it again."""

    ALLOWED = {
        "assignments/models.py",
        "assignments/pending.py",
        "assignments/migrations/0046_pendingassignment.py",
    }

    def test_no_other_module_names_the_model(self):
        root = Path(settings.BASE_DIR)
        found = set()
        for path in root.glob("*/**/*.py"):
            name = path.relative_to(root).as_posix()
            if path.name.startswith("test") or "/tests" in name:
                continue
            if re.search(r"\bPendingAssignment\b", path.read_text(errors="ignore")):
                found.add(name)
        self.assertEqual(found, self.ALLOWED)
