"""A re-grade marks the paper afresh (owner chose A, 2026-12-13).

The AI's marks are saved for a few days, so that the same answer gets the
same mark across a class (ai_processor/grading_cache.py). A teacher who
re-graded an unchanged paper got those saved marks back: no AI call, the
same score, and an average that did not move. Now a run on a paper that
already has a grade does not read them. A first grading does, as before.

The AI provider is mocked; the grading code above it is the real one. Its
second answer (10) differs from its first (8). Ann has 14/30 and Bob 28/30
before the Lab (dashboard/tests_regrade_average.py).
"""

import json
import time
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

import ai_processor.tests_reply_repeated_evaluation as reply
import dashboard.tests_regrade_average as averages
from ai_processor import services
from ai_processor.services import AIProcessor
from assignments.models import Assignment, AssignmentStatus, AssignmentTypes
from assignments.tasks import grade_engine_async
from classrooms.models import StudentCourse
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskType,
    GradingState,
    StudentSubmission,
)
from students.services import ensure_gradable
from users.models import UserTypes

API = averages.API


@override_settings(
    GRADING_SECOND_OPINION_ENABLED=False,
    GRADING_EVIDENCE_ENFORCEMENT=services.MODE_LOG,
)
class AfreshBase(averages.RegradeAverageBase):
    def setUp(self):
        super().setUp()
        self.lab = self.lab_with([reply.essay(1)])
        self.ann_lab = self.paper(self.ann, self.lab)
        provider = patch.object(AIProcessor, "execute_graded_task")
        self.provider = provider.start()
        self.addCleanup(provider.stop)

    def lab_with(self, questions):
        return Assignment.objects.create(
            title="Lab",
            course=self.course,
            assignment_type=AssignmentTypes.ESSAY,
            status=AssignmentStatus.PUBLISHED,
            total_points=10 * len(questions),
            questions=questions,
        )

    def paper(self, student, assignment, answers=None):
        return StudentSubmission.objects.create(
            student=student,
            assignment=assignment,
            answers=answers or [reply.answer(1)],
        )

    def ai_says(self, *marks):
        """The provider's next answers: one reply for each mark."""
        self.provider.side_effect = [
            reply.reply(
                {
                    "question_evaluations": [reply.evaluation(1, score=mark)],
                    "grading_confidence": 95,
                }
            )
            for mark in marks
        ]

    def sync(self, paper):
        self.ok(
            self.client_for(self.teacher).post(f"{API}submissions/{paper.pk}/grade")
        )
        paper.refresh_from_db()

    def queued(self, paper):
        """grade-async, its task run here; gives back how it was sent."""
        sent = []

        def run(*args, **kwargs):
            sent.append((args, kwargs, str(uuid.uuid4())))
            return self.deliver(sent[-1])

        with patch.object(grade_engine_async, "delay", side_effect=run):
            self.ok(
                self.client_for(self.teacher).post(
                    f"{API}submissions/{paper.pk}/grade-async"
                )
            )
        paper.refresh_from_db()
        return sent[0]

    def deliver(self, message):
        args, kwargs, task_id = message
        result = grade_engine_async.apply(args=args, kwargs=kwargs, task_id=task_id)
        self.assertEqual(result.state, "SUCCESS", result.result)
        return result

    def final(self, student):
        return averages.number(
            StudentCourse.objects.get(student=student, course=self.course).final_grade
        )


class ARegradeMarksAfresh(AfreshBase):
    def check_not_released(self, grade):
        self.ai_says(8, 10)
        grade(self.ann_lab)
        self.assertEqual((self.ann_lab.score, self.final(self.ann)), (8, 55.0))
        grade(self.ann_lab)
        self.assertEqual(self.provider.call_count, 2)
        # 14 + 10 of 40; the class average is hers and Bob's 93.33.
        self.assertEqual((self.ann_lab.score, self.final(self.ann)), (10, 60.0))
        page = self.get(self.superadmin, "super-admin/dashboard/students")
        self.assertEqual(averages.number(page["average_grade"]), 76.67)

    def test_the_synchronous_route(self):
        self.check_not_released(self.sync)

    def test_grade_async(self):
        self.check_not_released(self.queued)

    def check_released(self, grade):
        self.ai_says(8, 10)
        grade(self.ann_lab)
        self.ok(self.publish(self.ann_lab))
        grade(self.ann_lab)
        self.assertEqual(self.provider.call_count, 2)
        # Held for the teacher (H-279): the student's grade has not moved.
        self.assertEqual((self.ann_lab.score, self.final(self.ann)), (8, 55.0))
        self.assertEqual(float(self.ann_lab.pending_result["score"]), 10)
        self.ok(self.publish(self.ann_lab))
        self.ann_lab.refresh_from_db()
        self.assertEqual((self.ann_lab.score, self.final(self.ann)), (10, 60.0))

    def test_a_released_grade_by_the_synchronous_route(self):
        self.check_released(self.sync)

    def test_a_released_grade_by_grade_async(self):
        self.check_released(self.queued)

    def test_the_new_mark_is_the_one_later_papers_reuse(self):
        self.ai_says(8, 10)
        self.sync(self.ann_lab)
        self.sync(self.ann_lab)
        bob_lab = self.paper(self.bob, self.lab)
        self.sync(bob_lab)
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(bob_lab.score, 10)


class WhatStaysAsItWas(AfreshBase):
    def test_a_first_grading_reuses_a_saved_mark(self):
        self.ai_says(8)
        self.sync(self.ann_lab)
        bob_lab = self.paper(self.bob, self.lab)
        self.queued(bob_lab)
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(bob_lab.score, 8)

    def test_a_paper_whose_first_grading_failed_still_reuses(self):
        bob_lab = self.paper(self.bob, self.lab)
        self.provider.side_effect = RuntimeError("the provider is down")
        with self.assertLogs("students.views", "ERROR"):
            response = self.client_for(self.teacher).post(
                f"{API}submissions/{bob_lab.pk}/grade"
            )
        self.assertGreaterEqual(response.status_code, 400)
        bob_lab.refresh_from_db()
        self.assertEqual(bob_lab.grading_state, GradingState.FAILED)
        self.provider.reset_mock()
        self.ai_says(8)
        self.sync(self.ann_lab)
        self.sync(bob_lab)
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(bob_lab.score, 8)

    def test_an_automatic_run_leaves_a_graded_paper_alone(self):
        """Due-date grading and a scheduled batch send only_if_ungraded."""
        self.ai_says(8)
        self.sync(self.ann_lab)
        grade_engine_async.apply(
            args=[str(self.teacher.pk), str(self.ann_lab.pk)],
            kwargs={"only_if_ungraded": True},
        )
        self.assertEqual(self.provider.call_count, 1)

    def test_an_automatic_run_on_an_ungraded_paper_reuses(self):
        self.ai_says(8)
        self.sync(self.ann_lab)
        bob_lab = self.paper(self.bob, self.lab)
        grade_engine_async.apply(
            args=[str(self.teacher.pk), str(bob_lab.pk)],
            kwargs={"only_if_ungraded": True},
        )
        bob_lab.refresh_from_db()
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(bob_lab.score, 8)

    def test_a_question_marked_by_rule_makes_no_ai_call_on_a_regrade(self):
        true_false = {
            "question_number": 1,
            "question_text": "True or false?",
            "question_type": "OBJECTIVE",
            "points": 10,
            "options": ["True", "False"],
            "model_answer": "True",
        }
        paper = self.paper(
            self.ann,
            self.lab_with([true_false]),
            [{"question_number": 1, "answer_html": "True"}],
        )
        self.sync(paper)
        self.sync(paper)
        self.assertEqual(self.provider.call_count, 0)
        self.assertEqual(paper.score, 10)


class ASecondDelivery(AfreshBase):
    """The same message delivered twice must not pay for marks twice."""

    def test_of_a_first_grading(self):
        self.ai_says(8, 10)
        message = self.queued(self.ann_lab)
        self.deliver(message)
        self.ann_lab.refresh_from_db()
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(self.ann_lab.score, 8)

    def test_of_a_regrade(self):
        self.ai_says(8, 10, 6)
        self.queued(self.ann_lab)
        message = self.queued(self.ann_lab)
        self.deliver(message)
        self.ann_lab.refresh_from_db()
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(self.ann_lab.score, 10)


class AScheduledRegrade(AfreshBase):
    """schedule-grade-async on one graded paper: a re-grade the teacher
    asked for. It has no tracked task, so its message carries the time it
    was scheduled for, and a second delivery sees that the paper has been
    graded since."""

    def setUp(self):
        super().setUp()
        self.ai_says(8, 10, 0)
        self.sync(self.ann_lab)

    def schedule(self, wait=True):
        """Schedules Ann's paper, waits for the time, and gives the message.
        `wait=False`: for an hour from now, not waited for."""
        at = timezone.now() + (timedelta(seconds=1) if wait else timedelta(hours=1))
        self.ok(
            self.client_for(self.teacher).post(
                f"{API}submissions/{self.ann_lab.pk}/schedule-grade-async",
                {"schedule_time": at.isoformat()},
                format="json",
            )
        )
        self.ann_lab.refresh_from_db()
        sent = PeriodicTask.objects.get(name=self.ann_lab.grading_task_name)
        if wait:
            time.sleep(max((at - timezone.now()).total_seconds(), 0) + 0.01)
        return json.loads(sent.args), json.loads(sent.kwargs), str(uuid.uuid4())

    def deliver(self, message):
        result = super().deliver(message)
        self.ann_lab.refresh_from_db()
        return result

    def feedback_runs(self):
        return BackgroundProcessingTask.objects.filter(
            submission=self.ann_lab, task_type=BackgroundTaskType.FORMATTED_GRADE
        ).count()

    def test_delivered_twice_it_marks_once(self):
        message = self.schedule()
        self.deliver(message)
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))
        feedback = self.feedback_runs()
        self.deliver(message)
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))
        self.assertEqual(self.feedback_runs(), feedback)
        self.assertEqual(self.ann_lab.grading_state, GradingState.DONE)
        self.assertIsNone(self.ann_lab.scheduled_grading_at)
        self.assertIsNone(self.ann_lab.grading_task_name)

    def test_a_second_delivery_keeps_a_newer_schedule(self):
        """Or the teacher could not see it, and scheduling once more would
        leave both to run and be charged."""
        message = self.schedule()
        self.deliver(message)
        self.schedule(wait=False)
        newer = (self.ann_lab.scheduled_grading_at, self.ann_lab.grading_task_name)
        self.deliver(message)
        self.assertEqual(
            (self.ann_lab.scheduled_grading_at, self.ann_lab.grading_task_name), newer
        )
        self.schedule(wait=False)
        waiting = PeriodicTask.objects.filter(
            name__startswith=f"grade-submission-{self.ann_lab.pk}-",
            clocked__clocked_time__gt=timezone.now(),
        )
        self.assertEqual(
            [task.name for task in waiting], [self.ann_lab.grading_task_name]
        )

    def graded_just_before_the_claim(self, message):
        """Delivers `message` twice: the first delivery runs whole after the
        second has looked at the paper, and before the second claims it."""
        waiting = [message]

        def first(assignment):
            if waiting:
                super(AScheduledRegrade, self).deliver(waiting.pop())
            return ensure_gradable(assignment)

        with patch("students.services.ensure_gradable", side_effect=first):
            self.deliver(message)
        self.assertEqual(waiting, [])

    def test_a_grade_saved_just_before_the_claim_is_seen(self):
        self.graded_just_before_the_claim(self.schedule())
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))
        self.assertEqual(self.ann_lab.grading_state, GradingState.DONE)

    def test_a_result_held_just_before_the_claim_is_seen(self):
        self.ok(self.publish(self.ann_lab))
        self.graded_just_before_the_claim(self.schedule())
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(float(self.ann_lab.pending_result["score"]), 10)

    def test_a_held_result_counts_as_graded(self):
        self.ok(self.publish(self.ann_lab))
        message = self.schedule()
        self.deliver(message)
        held = self.ann_lab.pending_result
        self.assertEqual(float(held["score"]), 10)
        self.deliver(message)
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(self.ann_lab.pending_result, held)

    def died_before_saving(self):
        """A worker killed mid-run leaves its claim, too old to be alive."""
        StudentSubmission.objects.filter(pk=self.ann_lab.pk).update(
            grading_state=GradingState.RUNNING,
            grading_started_at=timezone.now() - timedelta(hours=2),
            scheduled_grading_at=None,
            grading_task_name=None,
        )

    def test_when_the_first_delivery_died_the_second_runs(self):
        message = self.schedule()
        self.died_before_saving()
        self.deliver(message)
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))

    def test_a_new_schedule_runs(self):
        self.deliver(self.schedule())
        self.deliver(self.schedule())
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (3, 0))

    def test_the_teachers_own_edit_is_not_overwritten(self):
        message = self.schedule()
        self.deliver(message)
        self.hand_edit(self.ann_lab, {"score": 7})
        self.deliver(message)
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 7))

    def test_nor_is_it_when_the_first_delivery_died(self):
        """The edit is newer than what was scheduled, so it stands."""
        message = self.schedule()
        self.hand_edit(self.ann_lab, {"score": 7})
        self.died_before_saving()
        self.deliver(message)
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (1, 7))

    def test_a_message_stored_before_the_change_still_runs(self):
        args, _, task_id = self.schedule()
        self.deliver((args, {}, task_id))
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))


class ADisputedFreshMark(AfreshBase):
    """The second opinion disagrees with a re-grade's mark, so that mark is
    not saved (an older rule). The mark saved before it goes too, or a later
    identical paper would get it."""

    def marks(self, score):
        def answer(*args, **kwargs):
            asked = reply.numbers_asked(kwargs)
            self.asked.append(asked)
            return reply.reply(
                {
                    "question_evaluations": [
                        reply.evaluation(n, score=score) for n in asked
                    ],
                    "grading_confidence": 95,
                }
            )

        return answer

    def test_only_that_saved_mark_is_removed(self):
        self.asked = []
        lab = self.lab_with([reply.essay(1), reply.essay(2)])
        same = [reply.answer(1), reply.answer(2)]
        other = [{**a, "answer_html": "<p>Something else.</p>"} for a in same]
        ann_paper = self.paper(self.ann, lab, same)
        self.provider.side_effect = self.marks(8)
        self.sync(ann_paper)
        self.sync(self.paper(self.bob, lab, other))

        def disagree(processor, result, *args, **kwargs):
            result["second_opinion"] = {"disagreements": [{"question_number": 1}]}
            return result

        self.provider.side_effect = self.marks(10)
        with patch.object(AIProcessor, "_maybe_run_second_opinion", disagree):
            self.sync(ann_paper)
        self.assertEqual(self.asked, [[1, 2]] * 3)

        self.asked.clear()
        cat, dan = (self.user(name, UserTypes.STUDENT) for name in ("cat", "dan"))
        for student, answers, asked in ((cat, same, [[1]]), (dan, other, [])):
            StudentCourse.objects.create(student=student, course=self.course)
            self.asked.clear()
            self.sync(self.paper(student, lab, answers))
            self.assertEqual(self.asked, asked)
