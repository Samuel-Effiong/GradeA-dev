"""A cancelled task costs what the AI had done by then (owner, 2026-12-13;
billing.cancel_charge), on every AI route, with holds on and off:

* cancelled before the AI starts: nothing, and the hold is returned;
* cancelled while the AI works: every call that finished and the one running
  then, at their real cost; no new call, nothing saved;
* a failure that isn't a cancel: nothing, also when a cancel follows it;
* never twice, also when the worker dies and the message comes again.

The teacher pays, also for a student's cancel, and reads what it cost; a
student never does. Only the provider and the Celery messages are replaced.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from celery.exceptions import Reject, Retry
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import OperationalError
from rest_framework.test import APIClient

from ai_processor.services import AIProcessor, _ProviderClient, ai_processor
from assignments import tasks
from assignments.models import Assignment
from assignments.services import AssignmentProcessingService
from assignments.tests_pending_create import payload
from assignments.tests_upload_batch_billing import charges, upload_file
from billing import cancel_charge
from billing.holds import check_invariants, metered_unit, sweep_stale_holds
from billing.models import CreditWallet
from billing.testing.holds import ai_response
from billing.tests.test_batch_queue import BatchBase
from classrooms.models import StudentCourse
from classrooms.tasks import student_summary_async
from lessons import generation
from lessons.models import Lesson
from lessons.tasks import generate_lesson_async
from students.exceptions import TaskCancelledError
from students.models import BackgroundProcessingTask, StudentSubmission
from students.services import GRADING_CLAIM_STALE_AFTER
from students.task_tracking import create_processing_task

COST = 1250
NOT_KNOWN = "Cancelled. You'll be charged only for the work the AI had already done."
NOT_CHARGED = "Cancelled. You weren't charged."
USAGE_NOTE = (
    "Cancelled while the AI was working. You were charged for the work it had "
    "already done."
)
TODAYS_REPLY = "Background task cancellation requested successfully."
KEYS = {"charge_pending", "credits_charged", "charge_message"}
QUESTION = [
    {"question_number": 1, "question_text": "Q?", "points": 10, "model_answer": "4"}
]


def charged_text(credits):
    return (
        f"Cancelled. You were charged {credits} for the work the AI had already done."
    )


class WorkerKilled(BaseException):
    """The worker process ends here: no handler of the task runs."""


class _Routes(BatchBase):
    """One paper, and any AI task for it. Each AI step makes `self.steps`
    calls; `self.during[n]` runs while call n is at the provider."""

    holds_on = True

    def setUp(self):
        super().setUp()
        self.enterContext(
            override_settings(BILLING_HOLDS_ENABLED=self.holds_on, LESSONS_ENABLED=True)
        )
        self.revoke = self.enterContext(
            patch("students.task_tracking.celery_app.control.revoke")
        )
        self.enterContext(patch("students.services._formatted_grade_task"))
        self.enterContext(patch("students.services.student_summary_async"))
        self.enterContext(patch("time.sleep"))
        self.during, self.calls, self.steps = {}, 0, 1

        def provider(*args, **kwargs):
            self.calls += 1
            self.during.get(self.calls, lambda: None)()
            return ai_response(COST)

        self.enterContext(
            patch.object(AIProcessor, "_AIProcessor__ai_model", side_effect=provider)
        )
        processor = type(ai_processor)
        answers = {
            "answers": [{"question_number": 1, "answer_html": "READ"}],
            "extraction_confidence": 90,
            "student_name": "S 0",
        }
        graded = {
            "grading_summary": {
                "total_score": 8,
                "max_total_points": 10,
                "percentage": 80.0,
            },
            "grading_confidence": 90,
            "question_evaluations": [],
        }
        assignment = {
            "title": "T",
            "instructions": "I",
            "questions": payload()["questions"],
        }
        for owner, name, result in (
            (processor, "extract_grade_with_retry", graded),
            (processor, "extract_answer_with_retry", answers),
            (processor, "formatted_grade", {"text": "WORDED"}),
            (processor, "generate_student_summary", "SUMMARY"),
            (AssignmentProcessingService, "extract_assignment_data", assignment),
        ):
            self.enterContext(
                patch.object(owner, name, side_effect=self.ai_step(result))
            )
        document = {
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "x"}]}
            ],
        }
        self.enterContext(patch.object(generation, "build_messages", return_value=[]))
        self.enterContext(patch.object(generation, "parse", return_value={}))
        self.enterContext(
            patch.object(generation, "to_document", return_value=("T", document))
        )

    def ai_step(self, result):
        def step(*args, processing_task_id=None, **kwargs):
            for _ in range(self.steps):
                AIProcessor.execute_graded_task(
                    ai_processor,
                    self.teacher,
                    "Grading Assignment",
                    "grade_assignment",
                    user_prompt="p",
                    prompt_version="cancel",
                    processing_task_id=processing_task_id,
                )
            return result

        return step

    # -- the tasks -----------------------------------------------------------

    def start(self, kind):
        self.kind = kind
        self.classroom(10_000_000, 1, ai_ready=True, tag=f"cc-{kind}"[:28])
        Assignment.objects.filter(pk=self.assignment.pk).update(questions=QUESTION)
        self.assignment.refresh_from_db()
        self.paper = self.assignment.submissions.get()
        StudentSubmission.objects.filter(pk=self.paper.pk).update(
            answers=[{"question_number": 1, "answer_html": "OLD"}]
        )
        self.owner = self.teacher
        about: dict = {"assignment": self.assignment, "submission": self.paper}
        teacher, paper = str(self.teacher.pk), str(self.paper.pk)
        assignment = str(self.assignment.pk)
        text = [{"type": "text", "text": "x"}]
        kinds: dict = {
            "grading": (
                "submission_grading",
                tasks.grade_engine_async,
                (teacher, paper),
                about,
            ),
            "answer_text": (
                "answer_extraction",
                tasks.extract_answer_background_task,
                (paper, "text", teacher),
                about,
            ),
            "assignment_text": (
                "assignment_reextraction",
                tasks.update_assignment_background_task,
                (teacher, assignment, text),
                {"assignment": self.assignment},
            ),
            "feedback": (
                "formatted_grade",
                tasks.formatted_grade_async,
                (paper, "p"),
                about,
            ),
            "summary": (
                "student_summary",
                student_summary_async,
                (str(self.paper.student_id), teacher, str(self.course.pk)),
                {"meta": {"student_id": str(self.paper.student_id)}},
            ),
            "lesson": (
                "lesson_generation",
                generate_lesson_async,
                (),
                {"meta": {"form": {"grade_level": "5", "topic": "x"}}},
            ),
        }
        if kind == "student_upload":
            row = self.student_upload()
        else:
            task_type, self.task, self.args, extra = kinds[kind]
            row = create_processing_task(
                requested_by=self.teacher, task_type=task_type, **extra
            )
            BackgroundProcessingTask.objects.filter(pk=row.pk).update(
                celery_task_id=f"c-{row.pk}"
            )
            self.kwargs = {"processing_task_id": str(row.pk)}
        row.refresh_from_db()
        self.row = row
        self.before = self.state()
        return row

    def student_upload(self):
        """The student's own upload, through its route: held at the door."""
        self.task = tasks.upload_answers_engine_async
        self.owner = self.paper.student
        sent = []

        def apply_async(args=(), kwargs=None, task_id=None, **options):
            sent.append((args, kwargs or {}))
            return SimpleNamespace(id=task_id or "celery-student")

        with (
            patch("assignments.upload_door._estimate_for", return_value=5_000),
            patch.object(self.task, "apply_async", apply_async),
            patch.object(self.task, "delay", lambda *a, **k: apply_async(a, k)),
        ):
            response = self.as_owner().post(
                reverse(
                    "student-submission-upload-async",
                    kwargs={"assignment_id": self.assignment.pk},
                ),
                {"answer": upload_file("a.png")},
                format="multipart",
            )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.args, self.kwargs = sent[0]
        return BackgroundProcessingTask.objects.get(task_type="answer_extraction")

    def work(self):
        result = self.task.apply(args=self.args, kwargs=self.kwargs).result
        return result if isinstance(result, Exception) else None

    def as_owner(self):
        client = APIClient()
        client.force_authenticate(user=self.owner)
        return client

    def cancel(self):
        celery_id = BackgroundProcessingTask.objects.get(pk=self.row.pk).celery_task_id
        response = self.as_owner().post(
            reverse("task-cancel", kwargs={"task_id": celery_id})
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.answer = response.json()["data"]

    def status(self):
        row = BackgroundProcessingTask.objects.get(pk=self.row.pk)
        response = self.as_owner().get(
            reverse("task-task-status", kwargs={"task_id": row.celery_task_id})
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertNotIn(cancel_charge.META_KEY, response.content.decode())
        return response.json()["data"]

    def usage(self):
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        body = client.get(reverse("credit-usage-log-list")).json()
        body = body.get("data", body)
        return [log["note"] for log in body.get("results", body)]

    # -- what must be true at the end ----------------------------------------

    def state(self):
        paper = StudentSubmission.objects.get(pk=self.paper.pk)
        return (
            paper.answers,
            paper.graded_at,
            paper.formatted_grade,
            paper.attempt_count,
            Assignment.objects.get(pk=self.assignment.pk).questions,
            StudentCourse.objects.get(
                student=self.paper.student, course=self.course
            ).ai_summary,
            Lesson.objects.count(),
        )

    def assert_cancelled(self, error, *charged):
        """Nothing saved, the books agree, and the teacher paid `charged`."""
        self.assertIsInstance(error, TaskCancelledError)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "CANCELLED")
        self.assertEqual(self.state(), self.before)
        self.assert_books(*charged)

    def assert_books(self, *charged):
        live, refunded = charges(self.teacher)
        self.assertEqual(live, sorted(charged))
        if self.holds_on:
            self.assertEqual(refunded, [])
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertEqual(wallet.reserved_credits, 0)
        self.assertEqual(check_invariants(wallet), [])

    def assert_told(self, reply, pending, credits, text):
        self.assertEqual(
            {key: reply[key] for key in KEYS},
            {
                "charge_pending": pending,
                "credits_charged": credits,
                "charge_message": text,
            },
        )


#: Every AI route. The teacher's uploads (with a hold taken at the door) have
#: the same checks in tests_late_upload_cancel and tests_late_answer_upload_cancel.
ROUTES = (
    "grading",
    "answer_text",
    "assignment_text",
    "feedback",
    "summary",
    "lesson",
    "student_upload",
)


class ChargeOnCancelTests(_Routes):
    def each(self, check):
        for kind in ROUTES:
            with self.subTest(route=kind):
                self.during, self.calls, self.steps = {}, 0, 1
                self.revoke.reset_mock()
                BackgroundProcessingTask.objects.all().delete()
                check(kind)

    def test_before_the_ai_starts_it_costs_nothing(self):
        def check(kind):
            self.start(kind)
            self.cancel()
            self.assert_books()  # the hold is back at once
            if self.owner == self.teacher:
                self.assert_told(self.answer, False, 0, NOT_CHARGED)
            # Only a message no worker has taken is dropped.
            self.revoke.assert_called_once_with(self.row.celery_task_id)
            self.assert_cancelled(self.work())
            self.assertEqual(self.calls, 0)
            self.assertEqual(self.usage(), [])

        self.each(check)

    def test_during_the_call_it_costs_that_call(self):
        def check(kind):
            self.start(kind)
            self.during[1] = self.cancel
            self.assert_cancelled(self.work(), COST)
            self.revoke.assert_not_called()
            self.assertEqual(self.calls, 1)
            if self.owner == self.teacher:
                self.assert_told(self.answer, True, None, NOT_KNOWN)
                self.assert_told(
                    self.status(), False, 1.25, charged_text("1.25 AI credits")
                )
            self.assertEqual(self.usage(), [USAGE_NOTE])
            # The message comes again: no call, no second charge.
            self.assert_cancelled(self.work(), COST)
            self.assertEqual(self.calls, 1)

        self.each(check)

    def test_a_running_call_that_fails_after_the_cancel_costs_nothing(self):
        def check(kind):
            self.start(kind)

            def cancelled_then_down():
                self.cancel()
                raise httpx.ReadTimeout("down")

            self.during[1] = cancelled_then_down
            self.assert_cancelled(self.work())
            self.assertEqual(self.calls, 1)
            if self.owner == self.teacher:
                self.assert_told(self.status(), False, 0, NOT_CHARGED)

        self.each(check)

    def test_a_failure_that_is_not_a_cancel_costs_nothing(self):
        def check(kind):
            self.start(kind)
            self.steps = 2

            def down():
                raise httpx.ReadTimeout("down")

            # Every try: an answer upload is tried again by Celery.
            # A lesson is one call.
            first = 1 if kind == "lesson" else 2
            self.during = {n: down for n in range(first, 12, 2)}
            error = self.work()
            self.assertIsNotNone(error)
            self.assertNotIsInstance(error, TaskCancelledError)
            self.row.refresh_from_db()
            self.assertEqual((self.row.status, self.state()), ("FAILURE", self.before))
            self.assert_books()
            reply = self.status()
            if self.owner == self.teacher:
                self.assert_told(reply, False, None, None)

        self.each(check)


class ChargeOnCancelWithHoldsOffTests(ChargeOnCancelTests):
    holds_on = False


class SeveralCallsTests(_Routes):
    """A paper that takes three calls."""

    def setUp(self):
        super().setUp()
        self.start("grading")
        self.steps = 3

    @property
    def two_calls(self):
        # Holds on: one settlement; off: one charge for each call.
        return (2 * COST,) if self.holds_on else (COST, COST)

    def test_the_finished_calls_and_the_running_one_are_charged_and_no_new_one(self):
        self.during[2] = self.cancel
        self.assert_cancelled(self.work(), *self.two_calls)
        self.assertEqual(self.calls, 2)
        self.assert_told(self.status(), False, 2.5, charged_text("2.5 AI credits"))
        if self.holds_on:
            job = self.row.job
            self.assertEqual(
                (
                    job.status,
                    job.completed_items,
                    job.failed_items,
                    job.consumed_credits,
                ),
                ("SETTLED", 0, 1, 2 * COST),
            )

    def test_a_running_call_that_fails_is_left_out(self):
        def cancelled_then_down():
            self.cancel()
            raise httpx.ReadTimeout("down")

        self.during[3] = cancelled_then_down
        self.assert_cancelled(self.work(), *self.two_calls)

    def test_the_paper_can_be_graded_again_once_the_running_call_ends(self):
        def grading_now():
            self.paper.refresh_from_db()
            return self.paper.grading_state

        for failing in (False, True):
            with self.subTest(failing=failing):
                self.calls, states = 0, []

                def cancel(failing=failing, states=states):
                    self.cancel()
                    states.append(grading_now())
                    if failing:
                        raise httpx.ReadTimeout("down")

                self.during = {1: cancel}
                self.assertIsInstance(self.work(), TaskCancelledError)
                self.assertEqual(states + [grading_now()], ["RUNNING", "FAILED"])
                self.start_again()
        self.during, self.steps = {}, 1
        self.assertIsNone(self.work())
        self.assertEqual(grading_now(), "DONE")

    def start_again(self):
        row = create_processing_task(
            requested_by=self.teacher,
            task_type="submission_grading",
            assignment=self.assignment,
            submission=self.paper,
        )
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            celery_task_id=f"c-{row.pk}"
        )
        self.row, self.kwargs = row, {"processing_task_id": str(row.pk)}

    def test_a_worker_killed_after_the_cancel_never_charges_twice(self):
        def cancelled_then_killed():
            self.cancel()
            raise WorkerKilled

        self.during[3] = cancelled_then_killed
        with (
            patch.object(cancel_charge, "note_credits", side_effect=WorkerKilled),
            self.assertRaises(WorkerKilled),
        ):
            self.work()
        self.row.refresh_from_db()
        self.assert_told(self.status(), True, None, NOT_KNOWN)
        # The message comes again at once: the first worker may still be there.
        self.assert_cancelled(self.work(), *self.two_calls)
        self.assertEqual(self.calls, 3)
        self.assert_told(self.status(), True, None, NOT_KNOWN)
        # Once it must be gone, the reply says what the books say.
        BackgroundProcessingTask.objects.filter(pk=self.row.pk).update(
            cancel_requested_at=timezone.now() - cancel_charge.WORKER_GONE_AFTER
        )
        self.assert_told(self.status(), False, 2.5, charged_text("2.5 AI credits"))

    def test_a_worker_that_never_comes_back_stops_the_waiting(self):
        self.during[1] = self.cancel
        with patch.object(tasks, "mark_processing_task_cancelled"):
            self.work()
        BackgroundProcessingTask.objects.filter(pk=self.row.pk).update(
            cancel_requested_at=timezone.now() - cancel_charge.WORKER_GONE_AFTER
        )
        self.assert_told(self.status(), False, 1.25, charged_text("1.25 AI credits"))


class SeveralCallsWithHoldsOffTests(SeveralCallsTests):
    holds_on = False


class GradeAgainTests(_Routes):
    """Asked to grade a paper while the AI call of a cancelled run still runs
    on it: it waits for that run to let go, then grades it once."""

    def setUp(self):
        super().setUp()
        self.start("grading")
        self.first = self.row

    def again(self):
        """Grade it again now; returns the new task's row, as it waits."""
        row = create_processing_task(
            requested_by=self.teacher,
            task_type="submission_grading",
            assignment=self.assignment,
            submission=self.paper,
        )
        BackgroundProcessingTask.objects.filter(pk=row.pk).update(
            celery_task_id=f"c-{row.pk}"
        )
        self.deliver({"processing_task_id": str(row.pk)})
        row.refresh_from_db()
        return row

    def deliver(self, kwargs, args=None, retries=0):
        """One delivery of a grading message. True if it asked to wait."""
        self.waited: dict = {}

        def retry(**options):
            self.waited = options
            return Retry()

        with patch.object(tasks.grade_engine_async, "retry", side_effect=retry):
            self.result = tasks.grade_engine_async.apply(
                args=args or self.args, kwargs=kwargs, retries=retries
            ).result
        return bool(self.waited)

    def graded(self):
        self.paper.refresh_from_db()
        return self.paper.grading_state, self.paper.graded_at is not None

    def waits_then_grades(self, running_call_fails):
        seen = []

        def cancelled():
            self.cancel()
            seen.extend([self.again(), self.waited, self.calls])
            if running_call_fails:
                raise httpx.ReadTimeout("down")

        self.during = {1: cancelled}
        self.assertIsInstance(self.work(), TaskCancelledError)
        self.assertEqual(self.graded(), ("FAILED", False))
        second, waited, calls = seen
        self.assertTrue(waited)
        self.assertEqual(calls, 1)  # no second run beside the first
        self.assertEqual(second.status, "PENDING")  # still processing
        message = {"processing_task_id": str(second.pk)}
        self.assertFalse(self.deliver(message, retries=1))
        second.refresh_from_db()
        self.assertEqual(second.status, "SUCCESS")
        self.assertEqual(self.graded(), ("DONE", True))
        self.assertEqual(self.calls, 2)
        # The message comes again: nothing more.
        self.assertFalse(self.deliver(message, retries=1))
        self.assertEqual(self.calls, 2)

    def test_it_waits_and_then_grades_once(self):
        self.waits_then_grades(running_call_fails=False)
        self.assert_books(COST, COST)

    def test_it_waits_for_a_running_call_that_fails_too(self):
        self.waits_then_grades(running_call_fails=True)
        self.assert_books(COST)

    def test_a_waiting_one_can_be_cancelled_for_free(self):
        def cancelled():
            self.cancel()
            self.row = self.again()
            self.cancel()
            self.assert_told(self.answer, False, 0, NOT_CHARGED)

        self.during[1] = cancelled
        self.work()
        message = {"processing_task_id": str(self.row.pk)}
        self.assertFalse(self.deliver(message, retries=1))
        self.assertIsInstance(self.result, TaskCancelledError)
        self.assertEqual((self.calls, self.graded()), (1, ("FAILED", False)))
        self.assert_books(COST)

    def test_a_real_duplicate_still_skips(self):
        seen = []
        self.during[1] = lambda: seen.append((self.again(), self.waited))
        self.assertIsNone(self.work())
        ((second, waited),) = seen
        self.assertEqual((second.status, waited), ("SUCCESS", {}))
        self.assertTrue(second.meta["skipped"])
        self.assertEqual(self.calls, 1)
        self.assert_books(COST)

    def test_of_two_that_wait_one_grades_and_the_other_skips(self):
        waiting = []

        def cancelled():
            self.cancel()
            waiting.extend([self.again(), self.again()])

        def the_other_meanwhile():
            message = {"processing_task_id": str(waiting[1].pk)}
            self.assertFalse(self.deliver(message, retries=1))

        self.during = {1: cancelled, 2: the_other_meanwhile}
        self.work()
        self.deliver({"processing_task_id": str(waiting[0].pk)}, retries=1)
        for row in waiting:
            row.refresh_from_db()
        self.assertEqual([row.status for row in waiting], ["SUCCESS", "SUCCESS"])
        self.assertEqual(self.calls, 2)
        self.assert_books(COST, COST)

    def test_a_scheduled_run_waits_too(self):
        scheduled = {"scheduled_for": timezone.now().isoformat()}

        def cancelled():
            self.cancel()
            self.assertTrue(self.deliver(scheduled))

        self.during[1] = cancelled
        self.work()
        self.assertFalse(self.deliver(scheduled, retries=1))
        self.assertEqual((self.calls, self.graded()), (2, ("DONE", True)))
        self.assertFalse(self.deliver(scheduled, retries=1))
        self.assertEqual(self.calls, 2)
        self.assert_books(COST, COST)

    def test_the_route_that_answers_at_once_says_it_is_being_graded(self):
        seen = []

        def cancelled():
            self.cancel()
            url = reverse("student-submission-grade", kwargs={"pk": self.paper.pk})
            seen.append(self.as_owner().post(url))

        self.during[1] = cancelled
        self.work()
        self.assertEqual([reply.status_code for reply in seen], [409])
        self.assertIn("already being graded", seen[0].content.decode())

    def test_it_never_waits_for_ever(self):
        def cancelled():
            self.cancel()
            row = self.again()
            longest = self.waited["max_retries"] * self.waited["countdown"]
            self.assertGreaterEqual(longest, GRADING_CLAIM_STALE_AFTER.total_seconds())
            self.assertFalse(
                self.deliver(
                    {"processing_task_id": str(row.pk)},
                    retries=self.waited["max_retries"],
                )
            )

        self.during[1] = cancelled
        self.work()
        self.assertEqual(self.calls, 1)

    def test_a_wait_that_cannot_be_sent_is_a_failure(self):
        """The queue is down: nothing would ever run the waiting task."""

        def cancelled():
            self.cancel()
            down = Reject(OperationalError("redis down"), requeue=False)
            with patch.object(tasks.grade_engine_async, "retry", side_effect=down):
                self.row = create_processing_task(
                    requested_by=self.teacher,
                    task_type="submission_grading",
                    assignment=self.assignment,
                    submission=self.paper,
                )
                tasks.grade_engine_async.apply(
                    args=self.args, kwargs={"processing_task_id": str(self.row.pk)}
                )

        self.during[1] = cancelled
        self.work()
        self.row.refresh_from_db()
        self.assertEqual(
            (self.row.status, self.row.error),
            (
                "FAILURE",
                "We couldn't grade this submission. Please try again, or "
                "contact support if this continues.",
            ),
        )
        self.assertEqual(self.calls, 1)
        self.assert_books(COST)

    def test_a_dead_task_cancelled_late_is_not_the_live_run(self):
        """Its worker died; another run took the stale claim, and grades."""
        BackgroundProcessingTask.objects.filter(pk=self.first.pk).update(
            status="STARTED",
            created_at=timezone.now() - GRADING_CLAIM_STALE_AFTER,
            started_at=timezone.now() - GRADING_CLAIM_STALE_AFTER,
        )
        seen = []

        def cancelled():
            self.row = self.first
            self.cancel()
            seen.extend([self.again(), self.waited])

        self.during[1] = cancelled
        live = create_processing_task(
            requested_by=self.teacher,
            task_type="submission_grading",
            assignment=self.assignment,
            submission=self.paper,
        )
        self.kwargs = {"processing_task_id": str(live.pk)}
        self.assertIsNone(self.work())
        duplicate, waited = seen
        self.assertEqual((duplicate.status, waited), ("SUCCESS", {}))
        self.assertEqual(self.calls, 1)
        self.assert_books(COST)


class GradeAgainWithHoldsOffTests(GradeAgainTests):
    holds_on = False


class SecondDeliveryTests(_Routes):
    """The message comes again while the cancelled call still runs: the first
    worker is the one that says what it cost, and settles the hold."""

    def check(self, kind):
        self.start(kind)
        reserved = []

        def held():
            wallet = CreditWallet.objects.get(user=self.teacher)
            reserved.append(wallet.reserved_credits)

        def cancelled_and_again():
            self.cancel()
            held()
            self.assertIsInstance(self.work(), TaskCancelledError)
            held()
            self.assert_told(self.teachers_reply(), True, None, NOT_KNOWN)

        self.during[1] = cancelled_and_again
        self.assert_cancelled(self.work(), COST)
        self.assertEqual(self.calls, 1)
        self.assertEqual(reserved[0], reserved[1])
        self.assert_told(
            self.teachers_reply(), False, 1.25, charged_text("1.25 AI credits")
        )

    def teachers_reply(self):
        return cancel_charge.reply(BackgroundProcessingTask.objects.get(pk=self.row.pk))

    def test_every_route(self):
        for kind in ROUTES:
            with self.subTest(route=kind):
                self.during, self.calls, self.steps = {}, 0, 1
                BackgroundProcessingTask.objects.all().delete()
                self.check(kind)

    def test_celerys_own_next_try_ends_it(self):
        """A try that failed, then a cancel, then the try Celery had planned:
        no other worker has it."""
        self.start("student_upload")
        BackgroundProcessingTask.objects.filter(pk=self.row.pk).update(
            started_at=timezone.now(), status="STARTED"
        )
        self.cancel()
        self.assertTrue(self.teachers_reply()["charge_pending"])
        self.task.apply(args=self.args, kwargs=self.kwargs, retries=1)
        self.assert_told(self.teachers_reply(), False, 0, NOT_CHARGED)
        self.assert_books()


class SecondDeliveryWithHoldsOffTests(SecondDeliveryTests):
    holds_on = False


class TriesTests(_Routes):
    """A try that fails by itself stays free, also when a cancel follows."""

    def tries(self):
        """Two tries in the task's unit, as extract_grade_with_retry makes."""
        call = self.ai_step(None)
        with metered_unit(processing_task_id=str(self.row.pk)):
            for attempt in range(2):
                try:
                    with metered_unit():
                        call(processing_task_id=str(self.row.pk))
                        if attempt == 0:
                            raise ValueError("unusable reply")
                except ValueError:
                    self.after_the_failure()

    def test_a_failed_try_then_a_cancel_costs_nothing(self):
        self.start("grading")
        BackgroundProcessingTask.objects.filter(pk=self.row.pk).update(
            started_at=timezone.now(), status="STARTED"
        )
        self.after_the_failure = self.cancel
        with self.assertRaises(TaskCancelledError):
            self.tries()
        self.assertEqual(self.calls, 1)
        self.assert_books()

    def test_a_cancel_during_a_try_whose_reply_is_unusable_is_charged(self):
        self.start("grading")
        BackgroundProcessingTask.objects.filter(pk=self.row.pk).update(
            started_at=timezone.now(), status="STARTED"
        )
        self.after_the_failure = lambda: self.fail("a cancelled try isn't a failed one")
        self.during[1] = self.cancel
        with self.assertRaises(TaskCancelledError) as caught:
            self.tries()
        self.assertIsInstance(caught.exception.__cause__, ValueError)
        self.assertEqual(self.calls, 1)
        self.assert_books(COST)


class TriesWithHoldsOffTests(TriesTests):
    holds_on = False


class WhatIsSaidTests(_Routes):
    def test_a_student_is_told_nothing_about_the_cost_and_the_teacher_pays(self):
        self.start("student_upload")
        self.during[1] = self.cancel
        self.assert_cancelled(self.work(), COST)
        self.assertEqual(
            (self.answer["status"], self.answer["message"]), ("cancelled", TODAYS_REPLY)
        )
        for reply in (self.answer, self.status()):
            self.assertFalse(KEYS & set(reply))
            self.assertNotIn("charge", json.dumps(reply).lower())
        self.assertEqual(self.usage(), [USAGE_NOTE])

    def batch(self, count):
        self.classroom(10_000_000, count, ai_ready=True)
        Assignment.objects.filter(pk=self.assignment.pk).update(questions=QUESTION)
        StudentSubmission.objects.filter(assignment=self.assignment).update(
            answers=[{"question_number": 1, "answer_html": "x"}]
        )
        self.assignment.refresh_from_db()
        self.dispatch()
        self.owner = self.teacher
        rows = BackgroundProcessingTask.objects.filter(
            submission__assignment=self.assignment
        ).order_by("item_index")
        self.batch_id = rows[0].batch_session_id
        self.task = tasks.grade_engine_async
        return list(rows)

    def paper_work(self, message):
        self.args, self.kwargs = self.messages[message]
        return self.work()

    def cancel_batch(self):
        response = self.as_owner().post(
            reverse("task-cancel-session", kwargs={"session_id": self.batch_id})
        )
        self.answer = response.json()["data"]

    def items(self):
        body = (
            self.as_owner()
            .get(reverse("task-session-results", kwargs={"session_id": self.batch_id}))
            .json()["data"]
        )
        return body["cancelled_list"], body["success_list"]

    def test_a_whole_batch_while_a_paper_is_graded(self):
        self.batch(3)
        self.assertIsNone(self.paper_work(0))
        self.during[2] = self.cancel_batch
        self.assertIsInstance(self.paper_work(1), TaskCancelledError)
        self.assertIsInstance(self.paper_work(2), TaskCancelledError)
        self.assertEqual(self.answer["cancelled_count"], 2)
        self.assert_told(self.answer, True, None, NOT_KNOWN)
        (running, waiting), (done,) = self.items()
        self.assert_told(running, False, 1.25, charged_text("1.25 AI credits"))
        self.assert_told(waiting, False, 0, NOT_CHARGED)
        self.assert_told(done, False, None, None)
        self.assert_books(COST, COST)

    def test_a_whole_batch_before_any_paper_started(self):
        self.batch(2)
        self.cancel_batch()
        self.assert_told(self.answer, False, 0, NOT_CHARGED)
        self.assert_books()

    def test_a_batch_with_finished_papers_is_never_told_it_was_free(self):
        self.batch(2)
        self.assertIsNone(self.paper_work(0))
        self.cancel_batch()
        self.assert_told(self.answer, False, None, None)
        self.assert_books(COST)

    def test_a_paper_cancelled_and_charged_before_counts_in_the_batch(self):
        self.row = self.batch(3)[0]
        self.during[1] = self.cancel
        self.assertIsInstance(self.paper_work(0), TaskCancelledError)
        self.cancel_batch()
        self.assert_told(self.answer, False, None, None)
        self.assertEqual(self.answer["cancelled_count"], 2)

    def test_a_paper_cancelled_before_and_still_running_counts_too(self):
        self.row = self.batch(3)[0]

        def cancelled():
            self.cancel()
            self.cancel_batch()

        self.during[1] = cancelled
        self.assertIsInstance(self.paper_work(0), TaskCancelledError)
        self.assert_told(self.answer, True, None, NOT_KNOWN)
        self.assertEqual(self.answer["cancelled_count"], 2)

    def test_papers_cancelled_before_they_started_leave_a_free_batch(self):
        self.row = self.batch(2)[0]
        self.cancel()
        self.cancel_batch()
        self.assert_told(self.answer, False, 0, NOT_CHARGED)

    def test_grading_the_batch_again_waits_for_the_cancelled_paper(self):
        first = self.batch(2)[0]
        seen = []

        def cancelled():
            self.cancel_batch()
            before = len(self.messages)
            self.dispatch()
            seen.append(before)
            args, kwargs = self.messages[before]
            with patch.object(self.task, "retry", return_value=Retry()) as retry:
                self.task.apply(args=args, kwargs=kwargs)
            retry.assert_called_once()

        self.during[1] = cancelled
        self.assertIsInstance(self.paper_work(0), TaskCancelledError)
        (before,) = seen
        self.assertIsNone(self.paper_work(before))
        self.assertIsNone(self.paper_work(before + 1))
        rows = BackgroundProcessingTask.objects.filter(
            task_type="batch_submission_grading"
        ).exclude(batch_session_id=first.batch_session_id)
        self.assertEqual([row.status for row in rows], ["SUCCESS"] * 2)
        job = self.job()
        self.assertEqual(
            (job.status, job.completed_items, job.failed_items), ("SETTLED", 2, 0)
        )
        self.batch_id = rows[0].batch_session_id
        cancelled_list, done = self.items()
        self.assertEqual((len(cancelled_list), len(done)), (0, 2))
        self.assert_books(COST, COST, COST)

    @override_settings(BILLING_HOLDS_ENABLED=False)
    def test_a_charge_given_back_has_no_note(self):
        """The first try failed (given back); the second was cancelled."""
        self.start("student_upload")
        self.steps = 2

        def down():
            raise httpx.ReadTimeout("down")

        self.during = {2: down, 4: self.cancel}
        self.assertIsInstance(self.work(), TaskCancelledError)
        self.assertEqual(charges(self.teacher), ([COST, COST], [COST]))
        self.assertEqual(
            sorted(map(str, self.usage())), [USAGE_NOTE, USAGE_NOTE, "None"]
        )

    def test_the_usage_history_takes_no_query_per_row(self):
        def queries():
            with CaptureQueriesContext(
                connection,
            ) as seen:
                self.notes = self.usage()
            return len(seen)

        self.start("grading")
        self.during[1] = self.cancel
        self.work()
        one = queries()
        self.assertEqual(self.notes, [USAGE_NOTE])
        self.during = {}
        for _ in range(3):
            row = create_processing_task(
                requested_by=self.teacher,
                task_type="formatted_grade",
                submission=self.paper,
            )
            tasks.formatted_grade_async.apply(
                args=(str(self.paper.pk), "p"),
                kwargs={"processing_task_id": str(row.pk)},
            )
        self.assertEqual(queries(), one)
        self.assertEqual(sorted(map(str, self.notes)), [USAGE_NOTE, *["None"] * 3])


class WordingTests(SimpleTestCase):
    def test_a_real_charge_never_reads_as_zero(self):
        for raw, text in (
            (1, "0.001 AI credits"),
            (20, "0.02 AI credits"),
            (1000, "1 AI credit"),
            (1250, "1.25 AI credits"),
            (2500, "2.5 AI credits"),
            (10_000, "10 AI credits"),
            (1_234_500, "1,234.5 AI credits"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(cancel_charge.message(False, raw), charged_text(text))
        self.assertEqual(cancel_charge.message(False, 0), NOT_CHARGED)
        self.assertEqual(cancel_charge.message(True, None), NOT_KNOWN)


class NoNewTryAfterACancelTests(_Routes):
    """The SDK's own retries: a timeout, then the cancel, then no second try."""

    def ask(self, cancel_at):
        self.start("grading")
        sent = []

        def transport(request):
            sent.append(request)
            if len(sent) == cancel_at:
                self.cancel()
            raise httpx.ReadTimeout("down", request=request)

        client = _ProviderClient(
            api_key="test",  # pragma: allowlist secret
            base_url="https://provider.test",
            max_retries=2,
            http_client=httpx.Client(transport=httpx.MockTransport(transport)),
        )
        with cancel_charge.running_task(str(self.row.pk)):
            try:
                client.chat.completions.create(model="m", messages=[])
            except Exception as error:
                return len(sent), type(error)

    def test_no_try_starts_after_the_cancel(self):
        self.assertEqual(self.ask(cancel_at=1), (1, TaskCancelledError))

    def test_without_a_cancel_it_tries_three_times(self):
        self.assertEqual(self.ask(cancel_at=None), (3, openai.APITimeoutError))

    def test_the_app_uses_this_client(self):
        self.assertIsInstance(ai_processor.client, _ProviderClient)


class SweepTests(_Routes):
    def test_a_dead_workers_hold_comes_back_uncharged(self):
        self.start("student_upload")
        BackgroundProcessingTask.objects.filter(pk=self.row.pk).update(
            started_at=timezone.now(), status="STARTED"
        )
        self.cancel()
        wallet = CreditWallet.objects.get(user=self.teacher)
        self.assertGreater(wallet.reserved_credits, 0)  # the running call's
        sweep_stale_holds(force=True)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "CANCELLED")
        self.assert_books()


del BatchBase
