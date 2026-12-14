"""Once a typed edit, the worded feedback or a student summary is saved, a
cancel is too late (owner, 2026-12-13): the work and its charge stay and the
task ends as SUCCESS. A cancel before the save leaves what was there, and costs
the AI's work (billing.tests.test_charge_on_cancel).

Before: the save and the task's SUCCESS were two steps. A cancel between them
left saved, charged work whose task said CANCELLED, and an error there ran (and,
with holds off, charged) an answer edit again.

Run with holds on and off.
"""

import threading
from contextlib import contextmanager
from unittest.mock import patch

from django.db import connection

from assignments import tasks
from assignments.models import Assignment
from billing.holds import Unit, sweep_stale_holds
from billing.tests.test_charge_on_cancel import COST, _Routes
from classrooms import tasks as classroom_tasks
from classrooms.models import StudentCourse
from students import task_tracking
from students.models import BackgroundProcessingTask, StudentSubmission
from students.task_tracking import TASK_STOPPED_MESSAGE, mark_processing_task_failure

KINDS = ("answer_text", "assignment_text", "feedback", "summary")
STEPS = {
    "answer_text": "Answers extracted successfully",
    "assignment_text": "Assignment updated and re-extracted successfully",
    "feedback": "Grade formatted successfully",
    "summary": "Student summary generated",
}
FINISHED = "This task had already finished before the cancellation request reached it"


class WorkerKilled(BaseException):
    """The worker process ends here: no handler of the task runs."""


class _Late(_Routes):
    def each(self, check):
        for kind in KINDS:
            with self.subTest(task=kind):
                self.during, self.calls, self.steps = {}, 0, 1
                self.revoke.reset_mock()
                BackgroundProcessingTask.objects.all().delete()
                self.start(kind)
                self.module = classroom_tasks if kind == "summary" else tasks
                check()

    def new_work(self):
        """Whether the new work is there, whole."""
        paper = StudentSubmission.objects.get(pk=self.paper.pk)
        if self.kind == "answer_text":
            return (paper.answers or [{}])[0].get("answer_html") == "READ"
        if self.kind == "feedback":
            return "WORDED" in str(paper.formatted_grade)
        if self.kind == "summary":
            enrollment = StudentCourse.objects.get(
                student=self.paper.student, course=self.course
            )
            return enrollment.ai_summary == "SUMMARY"
        questions = Assignment.objects.get(pk=self.assignment.pk).questions
        return (questions or [{}])[0].get("question_text") != "Q?"

    @contextmanager
    def after_the_save(self, act):
        """Run `act` once the work is saved and billed, before the task does
        anything else."""
        real = task_tracking.mark_processing_task_success

        def mark(*args, **kwargs):
            act()
            return real(*args, **kwargs)

        with patch.object(self.module, "mark_processing_task_success", mark):
            yield

    @contextmanager
    def in_the_save(self, *, before=lambda: None, after=lambda: None):
        """Around the last step of the transaction that saves the work."""
        real = task_tracking.finish_saved_task

        def finish(*args, **kwargs):
            before()
            real(*args, **kwargs)
            after()

        with patch.object(self.module, "finish_saved_task", finish):
            yield

    def assert_kept(self, *charged):
        self.row.refresh_from_db()
        self.assertEqual(
            (self.row.status, self.row.error, self.row.reason_code), ("SUCCESS", "", "")
        )
        self.assertEqual(self.row.meta["step"], STEPS[self.kind])
        self.assertTrue(self.new_work())
        self.assert_books(*(charged or (COST,)))
        self.revoke.assert_not_called()

    def assert_too_late(self):
        self.assertEqual(self.answer["status"], "completed")
        self.assertIn(FINISHED, self.answer["message"])


class LateTextFeedbackCancelTests(_Late):
    def test_a_cancel_after_the_save_keeps_the_work(self):
        def check():
            with self.after_the_save(self.cancel):
                self.assertIsNone(self.work())
            self.assert_too_late()
            self.assert_kept()

        self.each(check)

    def test_a_cancel_that_waits_for_the_save_is_told_it_finished(self):
        # Two connections: the request read the row as still running, then
        # waits for the lock the save holds.
        def check():
            threads, answers = [], []

            def cancel():
                try:
                    self.cancel()
                    answers.append(self.answer)
                finally:
                    connection.close()

            def saved():
                threads.append(threading.Thread(target=cancel))
                threads[0].start()
                threads[0].join(0.7)
                self.assertEqual(answers, [], "the cancel didn't wait for the save")

            with self.in_the_save(after=saved):
                self.assertIsNone(self.work())
            threads[0].join(30)
            self.assert_too_late()
            self.assert_kept()

        self.each(check)

    def test_a_cancel_before_the_save_leaves_what_was_there(self):
        def check():
            self.during[1] = self.cancel
            self.assert_cancelled(self.work(), COST)
            self.assertFalse(self.new_work())

        self.each(check)

    def test_an_error_in_the_save_leaves_what_was_there(self):
        def check():
            def broken():
                raise ValueError("PRIVATE-TEXT")

            with self.in_the_save(after=broken):
                self.assertIsInstance(self.work(), ValueError)
            self.row.refresh_from_db()
            self.assertEqual(self.row.status, "FAILURE")
            self.assertEqual(self.state(), self.before)
            self.assertNotIn("PRIVATE-TEXT", self.row.error)
            self.assert_books()

        self.each(check)

    def test_an_error_after_the_save_is_neither_a_failure_nor_a_second_run(self):
        def check():
            def broken():
                raise ValueError("PRIVATE-TEXT")

            with self.after_the_save(broken):
                with self.assertLogs("students.task_tracking", "ERROR") as logs:
                    self.assertIsInstance(self.work(), ValueError)
            self.assert_kept()
            self.assertEqual(self.calls, 1)
            self.assertNotIn("PRIVATE-TEXT", "".join(logs.output))

        self.each(check)

    def test_a_worker_killed_after_the_save_leaves_a_finished_task(self):
        def check():
            def killed():
                raise WorkerKilled

            with self.after_the_save(killed), self.assertRaises(WorkerKilled):
                self.work()
            self.assert_kept()
            # The message comes again: no second call, no second charge.
            self.assertIsNone(self.work())
            self.assert_kept()
            self.assertEqual(self.calls, 1)

        self.each(check)

    def test_a_task_marked_failed_while_the_ai_worked_ends_as_finished(self):
        def check():
            self.during[1] = lambda: mark_processing_task_failure(
                self.row.pk, None, fallback_message=TASK_STOPPED_MESSAGE
            )
            self.assertIsNone(self.work())
            self.assert_kept()

        self.each(check)

    def test_feedback_of_a_grade_that_changed_is_not_saved_and_is_charged(self):
        self.start("feedback")
        self.kwargs["result_stamp"] = "an older result"
        self.assertIsNone(self.work())
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "SUCCESS")
        self.assertEqual(self.row.meta["step"], tasks.FORMATTED_GRADE_SUPERSEDED)
        self.assertEqual(self.state(), self.before)
        self.assert_books(COST)

    def test_the_summary_made_after_a_grading_needs_no_task(self):
        # Grading starts it with no tracked row.
        self.start("summary")
        BackgroundProcessingTask.objects.all().delete()
        self.kwargs = {}
        self.assertIsNone(self.work())
        self.assertTrue(self.new_work())
        self.assert_books(COST)


class LateTextFeedbackCancelWithHoldsOffTests(LateTextFeedbackCancelTests):
    holds_on = False


class AtTheChargeTests(_Late):
    """Holds on: the work is saved, its charge hasn't settled yet."""

    @contextmanager
    def before_the_charge_settles(self, act):
        real = Unit.settle_root

        def wrapped(unit, *args, **kwargs):
            act()
            return real(unit, *args, **kwargs)

        with patch.object(Unit, "settle_root", wrapped):
            yield

    def test_a_cancel_still_settles_the_charge_once(self):
        def check():
            with self.before_the_charge_settles(self.cancel):
                self.assertIsNone(self.work())
            self.assert_too_late()
            self.assert_kept()

        self.each(check)

    def test_a_failed_charge_leaves_the_work_and_runs_nothing_again(self):
        def check():
            def broken():
                raise ValueError("PRIVATE-TEXT")

            with self.before_the_charge_settles(broken):
                self.assertIsInstance(self.work(), ValueError)
            sweep_stale_holds(force=True)
            self.row.refresh_from_db()
            self.assertEqual((self.row.status, self.calls), ("SUCCESS", 1))
            self.assertTrue(self.new_work())
            self.assert_books()

        self.each(check)


del _Routes
