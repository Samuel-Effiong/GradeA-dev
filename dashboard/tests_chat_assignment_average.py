"""The teacher analytics chat's numbers for one assignment are the assignment
page's (owner, 2026-12-31): only students still active in the course, graded
means a score and a grading time, and the points-weighted average.

    python manage.py test dashboard.tests_chat_assignment_average
"""

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from classrooms.models import EnrollmentStatusType
from dashboard.services import TeacherAIContextService
from dashboard.tests_dashboard_remediation import LOCMEM, Builder, count_queries
from students.models import StudentSubmission
from users.models import UserTypes


@override_settings(CACHES=LOCMEM)
class ChatAssignmentAverageTests(Builder, APITestCase):
    def setUp(self):
        cache.clear()
        self.teacher = self.user(UserTypes.TEACHER)
        self.client.force_authenticate(self.teacher)
        self.biology = self.course(self.teacher)
        self.quiz = self.assignment(self.biology, title="Quiz", total_points=100)

    def pupil(self, status_=None, course=None):
        student = self.user(UserTypes.STUDENT)
        self.enrol(student, course or self.biology, status_=status_)
        return student

    def mark(self, student, score, out_of=None, assignment=None):
        """`score` marks, out of `out_of` when not the assignment's total."""
        assignment = assignment or self.quiz
        row = self.submit(
            assignment,
            student,
            round(score / (out_of or assignment.total_points) * 100, 2),
        )
        StudentSubmission.objects.filter(pk=row.pk).update(
            score=score, max_points=out_of
        )
        return row

    def chat(self, title="Quiz", listed="recent_assignments"):
        rows = TeacherAIContextService().build(self.teacher)[listed]
        return next((row for row in rows if row["title"] == title), None)

    def page(self):
        cache.clear()
        response = self.client.get(
            f"/api/v1/teacher-admin/dashboard/assignments/{self.quiz.pk}"
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def assert_same(self, *, submissions, graded, average):
        page = self.page()
        self.assertEqual(
            (page["total_submissions"], page["average_grade"]), (submissions, average)
        )
        for flag in (False, True):
            with self.subTest(categories=flag):
                with override_settings(GRADE_CATEGORIES_ENABLED=flag):
                    row = self.chat()
                self.assertEqual(
                    (row["submissions"], row["graded"], row["average_score"]),
                    (submissions, graded, average),
                )

    def test_a_withdrawn_students_work_is_left_out(self):
        self.mark(self.pupil(), 80)
        self.mark(self.pupil(), 60)
        self.mark(self.pupil(EnrollmentStatusType.WITHDRAWN), 5)
        self.assert_same(submissions=2, graded=2, average=70.0)

    def test_a_student_active_only_in_another_course_is_left_out(self):
        chemistry = self.course(self.teacher)
        gone = self.pupil(EnrollmentStatusType.WITHDRAWN)
        self.enrol(gone, chemistry)
        self.mark(self.pupil(), 80)
        self.mark(gone, 5)
        self.assert_same(submissions=1, graded=1, average=80.0)

    def test_papers_of_different_maximums_weigh_as_on_the_page(self):
        self.mark(self.pupil(), 14, out_of=75)
        self.mark(self.pupil(), 90)
        # 104 / 175; the plain mean of the percentages is 54.34.
        self.assert_same(submissions=2, graded=2, average=59.43)

    def test_work_waiting_for_its_grade_is_counted_as_submitted_only(self):
        self.mark(self.pupil(), 80)
        self.submit(self.quiz, self.pupil())
        # A score but no grading time is not graded on the page.
        waiting = self.mark(self.pupil(), 10)
        StudentSubmission.objects.filter(pk=waiting.pk).update(graded_at=None)
        self.assert_same(submissions=3, graded=1, average=80.0)

    def test_no_graded_work_has_no_average_and_is_not_the_lowest(self):
        self.submit(self.quiz, self.pupil())
        self.mark(self.pupil(EnrollmentStatusType.WITHDRAWN), 5)
        row = self.chat()
        self.assertEqual(
            (row["submissions"], row["graded"], row["average_score"]), (1, 0, None)
        )
        self.assertIsNone(self.chat(listed="lowest_scoring_assignments"))

    def test_the_lowest_scoring_list_is_ordered_by_the_same_average(self):
        essay = self.assignment(self.biology, title="Essay", total_points=100)
        sam, gone = self.pupil(), self.pupil(EnrollmentStatusType.WITHDRAWN)
        self.mark(sam, 90)
        self.mark(gone, 5)
        self.mark(sam, 60, assignment=essay)
        rows = TeacherAIContextService().build(self.teacher)
        self.assertEqual(
            [
                (row["title"], row["average_score"])
                for row in rows["lowest_scoring_assignments"]
            ],
            [("Essay", 60.0), ("Quiz", 90.0)],
        )

    def test_still_four_queries(self):
        self.mark(self.pupil(), 80)
        self.mark(self.pupil(EnrollmentStatusType.WITHDRAWN), 5)
        self.assertEqual(
            count_queries(lambda: TeacherAIContextService().build(self.teacher)), 4
        )

    # The course's own row (owner, 2026-12-31): the same students and the same
    # graded rule as its assignments' rows.

    def assert_course(self, *, students, submissions, graded, average, plain_mean=None):
        """`plain_mean`: the average while grade categories are off, when it
        is not the points-weighted one (D1, the rule of every course average)."""
        for flag in (False, True):
            with self.subTest(categories=flag):
                with override_settings(GRADE_CATEGORIES_ENABLED=flag):
                    built = TeacherAIContextService().build(self.teacher)
                row = next(
                    r for r in built["courses"] if r["course"] == self.biology.name
                )
                self.assertEqual(
                    (
                        row["students"],
                        row["submissions"],
                        row["graded_submissions"],
                        row["average_score"],
                    ),
                    (
                        students,
                        submissions,
                        graded,
                        average if flag or plain_mean is None else plain_mean,
                    ),
                )
                listed = [
                    r
                    for r in built["recent_assignments"]
                    if r["course"] == self.biology.name
                ]
                self.assertEqual(
                    (
                        sum(r["submissions"] for r in listed),
                        sum(r["graded"] for r in listed),
                    ),
                    (submissions, graded),
                )

    def test_the_course_row_leaves_out_a_withdrawn_students_work(self):
        essay = self.assignment(self.biology, title="Essay", total_points=100)
        sam, gone = self.pupil(), self.pupil(EnrollmentStatusType.WITHDRAWN)
        self.enrol(gone, self.course(self.teacher))
        self.mark(sam, 80)
        self.mark(sam, 60, assignment=essay)
        self.mark(gone, 5)
        self.assert_course(students=1, submissions=2, graded=2, average=70.0)

    def test_the_course_row_counts_graded_work_as_its_assignments_do(self):
        self.mark(self.pupil(), 80)
        self.submit(self.quiz, self.pupil())
        waiting = self.mark(self.pupil(), 10)
        StudentSubmission.objects.filter(pk=waiting.pk).update(graded_at=None)
        self.assert_course(students=3, submissions=3, graded=1, average=80.0)

    def test_the_course_row_weighs_papers_by_their_points(self):
        self.mark(self.pupil(), 14, out_of=75)
        self.mark(self.pupil(), 90)
        self.assert_course(
            students=2, submissions=2, graded=2, average=59.43, plain_mean=54.34
        )

    def test_a_course_with_only_withdrawn_work_has_no_average(self):
        self.mark(self.pupil(EnrollmentStatusType.WITHDRAWN), 5)
        self.assert_course(students=0, submissions=0, graded=0, average=None)
