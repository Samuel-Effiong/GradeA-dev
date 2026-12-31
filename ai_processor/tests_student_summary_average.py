"""The AI student summary is given the student card's average (owner,
2026-12-31).

The card (GET teacher-admin/dashboard/students/<course>) shows the
points-weighted average of every submission that has a percentage. The
summary's prompt used a plain mean of the percentages, so the two could
disagree (53.4% on the card, 53.5% in the summary). The AI is mocked: these
tests read the prompt it is sent.

    python manage.py test ai_processor.tests_student_summary_average
"""

import re
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from ai_processor.services import AIProcessor, ai_processor
from assignments.models import Assignment, AssignmentStatus
from classrooms.models import Course, StudentCourse
from students.models import ExcusedWork, StudentSubmission
from users.models import CustomUser, UserTypes

NO_GRADES = "No graded submissions yet"


def provider_reply():
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="A steady term."))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


class StudentSummaryAverageTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.teacher = self.person("teacher", UserTypes.TEACHER)
        self.student = self.person("sam", UserTypes.STUDENT)
        self.course = Course.objects.create(
            name="Biology", teacher=self.teacher, description="d"
        )
        StudentCourse.objects.create(course=self.course, student=self.student)
        self.client.force_authenticate(user=self.teacher)

    def person(self, name, kind):
        return CustomUser.objects.create_user(
            email=f"average.{name}@x.example",
            password="Average-Pw-1!",  # pragma: allowlist secret
            user_type=kind,
            first_name=name.title(),
            last_name="Average",
            is_active=True,
        )

    def paper(self, score, total, *, out_of=None, course=None, **fields):
        """A submission scored `score`; `out_of` is what it was graded out of
        when that differs from the assignment's `total`."""
        assignment = Assignment.objects.create(
            course=course or self.course,
            title=f"Paper {Assignment.objects.count() + 1}",
            total_points=total,
            status=fields.pop("status", AssignmentStatus.PUBLISHED),
        )
        graded = score is not None
        return StudentSubmission.objects.create(
            student=self.student,
            assignment=assignment,
            answers={},
            score=score,
            max_points=out_of,
            score_percentage=(
                round(score / (out_of or total) * 100, 2) if graded else None
            ),
            graded_at=timezone.now() if graded else None,
            **{"is_published": graded, **fields},
        )

    def prompt(self):
        """The user message the AI would be sent."""
        with patch.object(
            AIProcessor, "execute_graded_task", return_value=provider_reply()
        ) as call:
            ai_processor.generate_student_summary(
                self.teacher, self.student, self.course
            )
        return call.call_args.kwargs["messages"][1]["content"]

    def prompt_average(self):
        (line,) = re.findall(
            r"^- Average Score \(graded submissions\): (.*)$", self.prompt(), re.M
        )
        return line

    def card_average(self):
        cache.clear()
        response = self.client.get(
            f"/api/v1/teacher-admin/dashboard/students/{self.course.pk}"
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response.json()
        rows = body.get("data", body)["results"]
        (row,) = [r for r in rows if r["student_id"] == str(self.student.pk)]
        return row["average_grade"]

    def assert_same(self, card, prompt):
        self.assertEqual(self.card_average(), card)
        self.assertEqual(self.prompt_average(), prompt)

    def test_papers_of_different_sizes_weigh_by_their_points(self):
        self.paper(5, 5)  # 100%
        self.paper(60, 100)  # 60%: the plain mean is 80.0
        self.assert_same(61.9, "61.9%")

    def test_the_reported_case_rounds_from_the_card_figure(self):
        # Points-weighted 53.42; the plain mean of 53.33 and 53.62 is 53.475,
        # which the old code sent as 53.5.
        self.paper(160, 300)
        self.paper(74, 138)
        self.assert_same(53.42, "53.4%")

    def test_the_weight_is_what_the_paper_was_graded_out_of(self):
        self.paper(14, 70, out_of=75)
        self.paper(9, 10)
        # 23 / 85; over the assignment's total_points it would be 28.75.
        self.assert_same(27.06, "27.1%")

    def test_ungraded_work_is_left_out(self):
        self.paper(5, 5)
        self.paper(60, 100)
        self.paper(None, 50)
        self.assert_same(61.9, "61.9%")
        self.assertIn("ungraded", self.prompt())

    def test_no_graded_work_keeps_its_words(self):
        self.assert_same(None, NO_GRADES)
        self.paper(None, 50)
        self.assert_same(None, NO_GRADES)

    def test_a_zero_is_a_grade(self):
        self.paper(0, 20)
        self.assert_same(0.0, "0.0%")

    def test_the_card_keeps_every_graded_row_and_so_does_the_summary(self):
        """The card leaves out no unreleased, draft or excused work; only
        another course's. The summary matches it row for row, whether grade
        categories are on or off."""
        self.paper(5, 5)
        self.paper(60, 100, is_published=False)
        self.paper(10, 40, status=AssignmentStatus.DRAFT)
        excused = self.paper(1, 30)
        ExcusedWork.objects.create(
            student=self.student, assignment=excused.assignment, excused_by=self.teacher
        )
        other = Course.objects.create(
            name="Chemistry", teacher=self.teacher, description="d"
        )
        StudentCourse.objects.create(course=other, student=self.student)
        self.paper(100, 100, course=other)
        for flag in (False, True):
            with self.subTest(categories=flag):
                with override_settings(GRADE_CATEGORIES_ENABLED=flag):
                    # 76 / 175
                    self.assert_same(43.43, "43.4%")

    def test_one_decimal_as_the_screen_rounds_it(self):
        """JavaScript's toFixed(1) reads the number as stored, and sends an
        exact half up; Python's own formatting sends it to the even digit."""
        for score, card, shown in (
            (6225, 62.25, "62.3%"),  # an exact half: ":.1f" gives 62.2
            (6275, 62.75, "62.8%"),
            (5345, 53.45, "53.5%"),  # stored just above the half
            (6215, 62.15, "62.1%"),  # stored just below it
        ):
            with self.subTest(card):
                StudentSubmission.objects.all().delete()
                self.paper(score, 10_000)
                self.assert_same(card, shown)

    # --- the breakdown lines (owner, 2026-12-31) ----------------------------

    def line(self, submission):
        (line,) = [
            text
            for text in self.prompt().splitlines()
            if text.startswith(f"- {submission.assignment.title!r}:")
        ]
        return line

    def test_a_line_shows_what_the_paper_was_graded_out_of(self):
        paper = self.paper(14, 70, out_of=75)
        self.assertIn("| Score: 14.00/75 (18.7%) |", self.line(paper))

    def test_a_line_falls_back_to_the_assignments_total(self):
        paper = self.paper(14, 70)
        self.assertIn("| Score: 14.00/70 (20.0%) |", self.line(paper))

    def test_an_ungraded_line_reads_as_before(self):
        paper = self.paper(None, 50)
        StudentSubmission.objects.filter(pk=paper.pk).update(score=0)  # the default
        self.assertIn("| Score: 0.00/50 (ungraded) |", self.line(paper))
