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

import uuid
from unittest.mock import patch

from django.test import override_settings

import ai_processor.tests_reply_repeated_evaluation as reply
import dashboard.tests_regrade_average as averages
from ai_processor import services
from ai_processor.services import AIProcessor
from assignments.models import Assignment, AssignmentStatus, AssignmentTypes
from assignments.tasks import grade_engine_async
from classrooms.models import StudentCourse
from students.models import GradingState, StudentSubmission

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
