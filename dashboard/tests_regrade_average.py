"""Does every average follow a re-grade? (owner, 2026-12-13)

Two students, two assignments, every average in the product read through its
own route, before and after. The cache is the real Redis one and the commits
are real (TransactionTestCase), so a page that keeps an old copy shows it.
The AI is mocked; nothing else is.

The papers, as marks out of 5 + 5 (Quiz) and 10 + 10 (Essay):

            Quiz /10        Essay /20
    Ann     2 + 2 = 4       5 + 5 = 10
    Bob     4 + 4 = 8       10 + 10 = 20

and Ann's Quiz is re-graded to 5 + 4 = 9. Worked out by hand:

                                        before              after
    Ann's final grade             14/30 = 46.67       19/30 = 63.33
    Bob's final grade             28/30 = 93.33       93.33
    class average (final grades)        70.00               78.33
    class average (all papers)    42/60 = 70.00       47/60 = 78.33
    Quiz average                  12/20 = 60.00       17/20 = 85.00
    Quiz question 1 (share)        6/10 = 60.00        9/10 = 90.00
"""

import re
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

import ai_processor.tests_reply_repeated_evaluation as reply
from ai_processor.services import AIProcessor
from ai_processor.tests_grading_cache import _ai_response as provider_reply
from ai_processor.tests_grading_cache import _evaluation as provider_evaluation
from ai_processor.tests_grading_cache import _payload as provider_payload
from assignments.models import Assignment, AssignmentStatus, AssignmentTypes
from assignments.tasks import grade_engine_async
from billing.models import CreditBucket, CreditBucketType, CreditWallet
from classrooms.models import (
    Course,
    CourseCategory,
    EnrollmentStatusType,
    School,
    Session,
    StudentCourse,
    Topic,
)
from dashboard.services import (
    StudentWeeklySummaryService,
    TeacherAIContextService,
    WeeklyCourseSummaryService,
)
from students.models import StudentSubmission
from users.models import CustomUser, UserTypes

API = "/api/v1/"


def question(number, points):
    return {
        "question_number": number,
        "question_text": f"Question {number}?",
        "question_type": "ESSAY",
        "points": points,
        "options": [],
        "rubric": [{"level": "excellent", "description": "Great", "points": points}],
        "model_answer": "A model answer.",
    }


def graded(*marks, each):
    total, maximum = sum(marks), each * len(marks)
    return {
        "question_evaluations": [
            {
                "question_number": number,
                "score_awarded": mark,
                "max_points": each,
                "level_achieved": "good",
            }
            for number, mark in enumerate(marks, start=1)
        ],
        "grading_summary": {
            "total_score": total,
            "max_total_points": maximum,
            "percentage": round(total / maximum * 100, 2),
        },
        "grading_confidence": 95,
    }


def number(value):
    return None if value is None else round(float(value), 2)


def rows(data):
    return data["results"] if isinstance(data, dict) and "results" in data else data


@override_settings(GRADE_CATEGORIES_ENABLED=True)  # on in production
class RegradeAverageBase(TransactionTestCase):
    #: Ann's Quiz is the one re-graded; whether it was released first.
    ann_quiz_released = True

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        for target in (
            "students.services._formatted_grade_task",
            "students.services.student_summary_async",
            "students.services.send_email_task",
        ):
            mocked = patch(target)
            mocked.start()
            self.addCleanup(mocked.stop)
        rigor = patch("dashboard.rigor.MIN_GRADED_SUBMISSIONS", 4)
        rigor.start()
        self.addCleanup(rigor.stop)

        self.school = School.objects.create(name="Averages High")
        self.superadmin = self.user("super", UserTypes.SUPER_ADMIN)
        CustomUser.objects.filter(pk=self.superadmin.pk).update(
            is_superuser=True, is_staff=True
        )
        self.superadmin.refresh_from_db()
        self.admin = self.user("admin", UserTypes.SCHOOL_ADMIN, self.school)
        self.teacher = self.user("teacher", UserTypes.TEACHER, self.school)
        self.ann = self.user("ann", UserTypes.STUDENT)
        self.bob = self.user("bob", UserTypes.STUDENT)
        wallet, _ = CreditWallet.objects.get_or_create(user=self.teacher)
        CreditBucket.objects.create(
            wallet=wallet,
            bucket_type=CreditBucketType.MONTHLY,
            total_credits=10_000_000,
            used_credits=0,
            expires_at=timezone.now() + timedelta(days=30),
        )
        self.term = Session.objects.create(name="Term", teacher=self.teacher)
        self.course = Course.objects.create(
            name="Biology", teacher=self.teacher, session=self.term, is_active=True
        )
        for student in (self.ann, self.bob):
            StudentCourse.objects.create(
                student=student,
                course=self.course,
                enrollment_status=EnrollmentStatusType.ENROLLED,
            )
        self.quiz = self.assignment("Quiz", AssignmentTypes.SHORT_ANSWER, 5)
        self.essay = self.assignment("Essay", AssignmentTypes.ESSAY, 10)
        self.papers = {}
        for student, assignment, marks in (
            (self.ann, self.quiz, (2, 2)),
            (self.ann, self.essay, (5, 5)),
            (self.bob, self.quiz, (4, 4)),
            (self.bob, self.essay, (10, 10)),
        ):
            paper = StudentSubmission.objects.create(
                student=student,
                assignment=assignment,
                answers=[
                    {"question_number": n, "answer_html": "<p>An answer.</p>"}
                    for n in (1, 2)
                ],
            )
            self.papers[student.first_name, assignment.title] = paper
            self.grade_async(paper, *marks)
            if paper.pk != self.ann_quiz.pk or self.ann_quiz_released:
                self.ok(self.publish(paper))

    @property
    def ann_quiz(self):
        return self.papers["ann", "Quiz"]

    def user(self, name, kind, school=None):
        return CustomUser.objects.create_user(
            email=f"{name}@averages.test",
            password="averages-pass-123",  # pragma: allowlist secret
            user_type=kind,
            first_name=name,
            last_name="Test",
            school=school,
            is_active=True,
        )

    def assignment(self, title, kind, each):
        return Assignment.objects.create(
            title=title,
            course=self.course,
            topic=Topic.objects.create(name=f"{title} topic", course=self.course),
            assignment_type=kind,
            status=AssignmentStatus.PUBLISHED,
            total_points=each * 2,
            questions=[question(1, each), question(2, each)],
        )

    # -- changing a grade, through the routes ------------------------------

    def ok(self, response):
        self.assertIn(response.status_code, (200, 201, 202), response.content)
        return response

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def ai(self, paper, marks):
        mocked = patch("students.services.ai_processor.extract_grade_with_retry")
        each = 5 if paper.assignment_id == self.quiz.pk else 10
        mocked.start().return_value = graded(*marks, each=each)
        self.addCleanup(mocked.stop)
        return mocked

    def grade_async(self, paper, *marks):
        """grade-async, its task run here in place of the worker."""
        mocked = self.ai(paper, marks)
        outcomes = []

        def run(*args, **kwargs):
            outcomes.append(grade_engine_async.apply(args=args, kwargs=kwargs))
            return outcomes[-1]

        with patch.object(grade_engine_async, "delay", side_effect=run):
            response = self.client_for(self.teacher).post(
                f"{API}submissions/{paper.pk}/grade-async"
            )
        mocked.stop()
        self.ok(response)
        self.assertEqual([o.state for o in outcomes], ["SUCCESS"], outcomes)

    def grade_sync(self, paper, *marks):
        mocked = self.ai(paper, marks)
        response = self.client_for(self.teacher).post(
            f"{API}submissions/{paper.pk}/grade"
        )
        mocked.stop()
        self.ok(response)

    def hand_edit(self, paper, body):
        return self.ok(
            self.client_for(self.teacher).patch(
                f"{API}submissions/{paper.pk}/update-grade", body, format="json"
            )
        )

    def publish(self, paper):
        return self.client_for(self.teacher).post(
            f"{API}submissions/{paper.pk}/publish"
        )

    def publish_all(self, assignment):
        return self.ok(
            self.client_for(self.teacher).post(
                f"{API}assignments/{assignment.pk}/publish-all-grades"
            )
        )

    # -- every average -----------------------------------------------------

    def get(self, user, path, **params):
        response = self.client_for(user).get(f"{API}{path}", params)
        self.assertEqual(response.status_code, 200, f"{path} {response.content}")
        return response.data

    def averages(self):
        """Every average in the product, as a person would read it now."""
        course, quiz = self.course.pk, self.quiz.pk
        seen = {}

        def mine(data, key, value):
            return next(r for r in rows(data) if str(r[key]) == str(value))

        seen["stored final grade (Ann)"] = number(
            StudentCourse.objects.get(student=self.ann, course=course).final_grade
        )

        # Teacher
        enrollment = StudentCourse.objects.get(student=self.ann, course=course).pk
        data = self.get(self.teacher, "student-course")
        seen["T enrollment list"] = number(mine(data, "id", enrollment)["final_grade"])
        data = self.get(self.teacher, f"student-course/{enrollment}")
        seen["T enrollment detail"] = number(data["final_grade"])
        data = self.get(self.teacher, "student-course/my-students")
        ann = next(r for r in rows(data) if str(self.ann.pk) in map(str, r.values()))
        seen["T my students"] = number(ann["grade"]["percentage"])
        data = self.get(
            self.teacher, f"teacher-admin/dashboard/overview/{self.term.pk}"
        )
        seen["T overview: course average"] = number(
            data["course_performance"][0]["average_grade"]
        )
        data = self.get(self.teacher, f"teacher-admin/dashboard/courses/{course}")
        performance = data["performance"]
        for name, kind in (("type", "SHORT-ANSWER"), ("topic", "Quiz topic")):
            entry = next(
                e
                for e in performance[f"average_assignment_grade_by_{name}"]
                if kind in e.values()
            )
            seen[f"T course page: by {name}"] = number(entry["avg_score"])
        seen["T course page: lowest assignment"] = (
            performance["lowest_mastery_assignment"]["assignment__title"],
            number(performance["lowest_mastery_assignment"]["avg_score"]),
        )
        data = self.get(self.teacher, f"teacher-admin/dashboard/assignments/{quiz}")
        seen["T assignment page: average"] = number(data["average_grade"])
        seen["T assignment page: question 1"] = number(
            mine(data["question_breakdown"], "question_number", 1)["average_percentage"]
        )
        data = self.get(self.teacher, f"teacher-admin/dashboard/students/{course}")
        seen["T course students page"] = number(
            mine(data, "student_id", self.ann.pk)["average_grade"]
        )
        data = self.get(
            self.teacher, f"teacher-admin/dashboard/all-students/{self.term.pk}"
        )
        seen["T all students page"] = number(
            mine(data, "student_id", self.ann.pk)["average_grade"]
        )
        preview = self.client_for(self.teacher).post(
            f"{API}course/{course}/categories/preview",
            {"categories": [{"name": "All", "weight_percent": "100"}]},
            format="json",
        )
        self.ok(preview)
        seen["T categories preview: class average"] = number(
            preview.data["class_average"]["current"]
        )
        data = self.get(
            self.teacher, f"course/{course}/grade-breakdown", student=self.ann.pk
        )
        seen["T grade breakdown"] = number(data["final_grade"])
        weekly = WeeklyCourseSummaryService().build_course_summary(course)
        seen["T weekly email: class average"] = number(
            weekly["overall"]["average_grade"]
        )
        weekly = StudentWeeklySummaryService().build_student_summary(self.ann)
        seen["Ann weekly email: overall"] = number(weekly["overall"]["average_grade"])
        chat = TeacherAIContextService().build(self.teacher)
        seen["T AI assistant: course average"] = number(
            chat["courses"][0]["average_score"]
        )
        seen["T AI assistant: Quiz average"] = number(
            mine(chat["recent_assignments"], "title", "Quiz")["average_score"]
        )

        # School admin
        data = self.get(self.admin, "school-admin/dashboard/students")
        seen["A students page"] = number(data["average_grade"])
        data = self.get(self.admin, "school-admin/dashboard/course-performance")
        seen["A course performance"] = number(rows(data)[0]["avg_grade"])
        data = self.get(self.admin, "school-admin/dashboard/course-overview-chart")
        seen["A course chart"] = number(data["courses"][0]["avg_grade"])
        data = self.get(self.admin, "school-admin/dashboard/unit-performance")
        seen["A unit performance (Quiz)"] = number(
            next(u for u in data["hardest_units"] if "Quiz" in u.values())["avg_score"]
        )
        data = self.get(self.admin, "school-admin/dashboard/teachers")
        seen["A teachers page: rigor evidence"] = number(
            rows(data)[0]["rigor_breakdown"]["evidence"]
        )
        data = self.get(
            self.admin, f"school-admin/dashboard/teachers/{self.teacher.pk}"
        )
        seen["A teacher detail: rigor evidence"] = number(
            data["rigor_breakdown"]["evidence"]
        )

        # Super admin
        data = self.get(self.superadmin, "super-admin/dashboard/students")
        seen["S students page"] = number(data["average_grade"])
        data = self.get(self.superadmin, "super-admin/dashboard/schools")
        seen["S schools page"] = number(
            mine(data, "school_id", self.school.pk)["average_performance"]
        )
        data = self.get(self.superadmin, "super-admin/dashboard/teachers")
        seen["S teachers page"] = number(
            mine(data, "teacher_id", self.teacher.pk)["average_student_performance"]
        )

        # Student (released grades only)
        data = self.get(self.ann, "student-admin/dashboard/overview")
        seen["Ann overview: overall"] = number(data["overall_percentage"])
        seen["Ann overview: course"] = number(data["courses_grades"][0]["percentage"])
        data = self.get(self.ann, f"student-admin/dashboard/summary/{course}")
        seen["Ann course summary"] = number(data["average_grade"])
        data = self.get(self.ann, f"student-course/{enrollment}")
        seen["Ann enrollment"] = number(data["final_grade"])
        return seen

    BEFORE = {
        "stored final grade (Ann)": 46.67,
        "T enrollment list": 46.67,
        "T enrollment detail": 46.67,
        "T my students": 46.67,
        "T overview: course average": 70.0,
        "T course page: by type": 60.0,
        "T course page: by topic": 60.0,
        "T course page: lowest assignment": ("Quiz", 60.0),
        "T assignment page: average": 60.0,
        "T assignment page: question 1": 60.0,
        "T course students page": 46.67,
        "T all students page": 46.67,
        "T categories preview: class average": 70.0,
        "T grade breakdown": 46.67,
        "T weekly email: class average": 70.0,
        "T AI assistant: course average": 70.0,
        "T AI assistant: Quiz average": 60.0,
        "A students page": 70.0,
        "A course performance": 70.0,
        "A course chart": 70.0,
        "A unit performance (Quiz)": 60.0,
        "A teachers page: rigor evidence": 1.5,
        "A teacher detail: rigor evidence": 1.5,
        "S students page": 70.0,
        "S schools page": 70.0,
        "S teachers page": 70.0,
        "Ann overview: overall": 46.67,
        "Ann overview: course": 46.67,
        "Ann course summary": 46.67,
        "Ann enrollment": 46.67,
        "Ann weekly email: overall": 46.67,
    }
    AFTER = {
        "stored final grade (Ann)": 63.33,
        "T enrollment list": 63.33,
        "T enrollment detail": 63.33,
        "T my students": 63.33,
        "T overview: course average": 78.33,
        "T course page: by type": 85.0,
        "T course page: by topic": 85.0,
        # Essay: (10 + 20) / 40, now the lower of the two.
        "T course page: lowest assignment": ("Essay", 75.0),
        "T assignment page: average": 85.0,
        "T assignment page: question 1": 90.0,
        "T course students page": 63.33,
        "T all students page": 63.33,
        "T categories preview: class average": 78.33,
        "T grade breakdown": 63.33,
        "T weekly email: class average": 78.33,
        "T AI assistant: course average": 78.33,
        "T AI assistant: Quiz average": 85.0,
        "A students page": 78.33,
        "A course performance": 78.33,
        "A course chart": 78.3,
        "A unit performance (Quiz)": 85.0,
        "A teachers page: rigor evidence": 1.1,
        "A teacher detail: rigor evidence": 1.1,
        "S students page": 78.33,
        "S schools page": 78.33,
        "S teachers page": 78.33,
        "Ann overview: overall": 63.33,
        "Ann overview: course": 63.33,
        "Ann course summary": 63.33,
        "Ann enrollment": 63.33,
        "Ann weekly email: overall": 63.33,
    }
    #: Ann's unreleased Quiz (4/10) is out: her Essay alone is 10/20, and the
    #: Quiz's released papers are Bob's 8/10 alone.
    RELEASED_ONLY = {
        "A unit performance (Quiz)": 80.0,
        "Ann overview: overall": 50.0,
        "Ann overview: course": 50.0,
        "Ann course summary": 50.0,
        "Ann enrollment": 50.0,
        "Ann weekly email: overall": 50.0,
    }

    def assert_averages(self, expected):
        self.maxDiff = None
        seen = self.averages()
        self.assertEqual(set(seen), set(expected))
        wrong = {
            name: {"shows": seen[name], "should be": expected[name]}
            for name in expected
            if seen[name] != expected[name]
        }
        self.assertEqual(wrong, {})


class AnUnreleasedGradeIsRegraded(RegradeAverageBase):
    """(a) Ann's Quiz is graded and not released. Staff figures count it;
    a student's, and the school's unit performance, count released work only."""

    ann_quiz_released = False

    def check(self, change):
        self.assert_averages({**self.BEFORE, **self.RELEASED_ONLY})  # warms caches
        change()
        self.assert_averages({**self.AFTER, **self.RELEASED_ONLY})

    def test_grade_async(self):
        self.check(lambda: self.grade_async(self.ann_quiz, 5, 4))

    def test_the_synchronous_grade_route(self):
        self.check(lambda: self.grade_sync(self.ann_quiz, 5, 4))

    def test_question_scores_edit(self):
        self.check(
            lambda: self.hand_edit(self.ann_quiz, {"question_scores": {"1": 5, "2": 4}})
        )

    def test_grade_all_does_not_regrade(self):
        """There is no batch re-grade: grade-all takes ungraded papers only."""
        self.assert_averages({**self.BEFORE, **self.RELEASED_ONLY})
        response = self.client_for(self.teacher).post(
            f"{API}assignments/{self.quiz.pk}/grade-all"
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("NOTHING_TO_GRADE", response.content.decode())
        self.assert_averages({**self.BEFORE, **self.RELEASED_ONLY})


class AHandEditOfTheTotal(RegradeAverageBase):
    """A total with no question scores: the questions no longer add up to
    it, so the question figures leave Ann out (documented) and are Bob's."""

    def test_every_average(self):
        self.assert_averages(self.BEFORE)
        self.hand_edit(self.ann_quiz, {"score": 9})
        self.assert_averages({**self.AFTER, "T assignment page: question 1": 80.0})


class AReleasedGradeIsRegraded(RegradeAverageBase):
    """(b) Held until the teacher approves: nothing moves before (the
    control), everything after."""

    def check(self, regrade, approve):
        self.assert_averages(self.BEFORE)
        regrade(self.ann_quiz, 5, 4)
        self.ann_quiz.refresh_from_db()
        self.assertIsNotNone(self.ann_quiz.pending_result)
        self.assert_averages(self.BEFORE)  # by design (H-279); warm again
        approve()
        self.ann_quiz.refresh_from_db()
        self.assertIsNone(self.ann_quiz.pending_result)
        self.assert_averages(self.AFTER)

    def test_async_then_publish(self):
        self.check(self.grade_async, lambda: self.ok(self.publish(self.ann_quiz)))

    def test_async_then_publish_all(self):
        self.check(self.grade_async, lambda: self.publish_all(self.quiz))

    def test_async_then_question_scores_edit(self):
        self.check(
            self.grade_async,
            lambda: self.hand_edit(
                self.ann_quiz, {"question_scores": {"1": 5, "2": 4}}
            ),
        )

    def test_sync_then_publish(self):
        self.check(self.grade_sync, lambda: self.ok(self.publish(self.ann_quiz)))

    def test_a_released_grade_edited_by_question_with_nothing_held(self):
        self.assert_averages(self.BEFORE)
        self.hand_edit(self.ann_quiz, {"question_scores": {"1": 5, "2": 4}})
        self.assert_averages(self.AFTER)


class TheSuperAdminSchoolsAndTeachersPages(RegradeAverageBase):
    """Both show the mean final grade. Their cache keys carried only "a
    School row changed" and "a user row changed", so a grade left the old
    figure up for as long as a day (owner, 2026-12-13)."""

    def setUp(self):
        super().setUp()
        # Handed in and not graded yet, so its grade is a first one.
        self.lab = self.assignment("Lab", AssignmentTypes.SHORT_ANSWER, 5)
        self.lab_paper = StudentSubmission.objects.create(
            student=self.ann,
            assignment=self.lab,
            answers=[{"question_number": 1, "answer_html": "<p>An answer.</p>"}],
        )

    def pages(self):
        schools = self.get(self.superadmin, "super-admin/dashboard/schools")
        teachers = self.get(self.superadmin, "super-admin/dashboard/teachers")
        return (
            number(rows(schools)[0]["average_performance"]),
            number(rows(teachers)[0]["average_student_performance"]),
        )

    def test_a_first_grade(self):
        """By the AI: a grade cannot be typed on a paper that has none."""
        self.assertEqual(self.pages(), (70.0, 70.0))
        self.grade_async(self.lab_paper, 5, 5)
        # Ann: (4 + 10 + 10) / 40 = 60. With Bob's 93.33: 76.67.
        self.assertEqual(self.pages(), (76.67, 76.67))

    def test_the_super_admin_assistant_is_told_the_new_figures(self):
        def told():
            """The two figures in what the assistant is given to read."""
            with patch(
                "dashboard.views.ai_processor.custom_ai_prompt_retry",
                return_value="An answer.",
            ) as provider, patch(
                "dashboard.views.CustomAIPromptThrottle.allow_request",
                return_value=True,
            ):
                self.ok(
                    self.client_for(self.superadmin).post(
                        f"{API}super-admin/dashboard/custom-ai-prompt",
                        {"prompt": "How are the schools doing?"},
                        format="json",
                    )
                )
            context = provider.call_args[0][1]
            return tuple(
                float(value)
                for name in ("average_performance", "average_student_performance")
                for value in re.findall(name + r"\W+([0-9.]+)", context)
            )

        self.assertEqual(told(), (70.0, 70.0))
        self.hand_edit(self.ann_quiz, {"score": 9})
        self.assertEqual(told(), (78.33, 78.33))

    def test_they_are_still_kept_while_nothing_changes(self):
        def grade_reads():
            with CaptureQueriesContext(connection) as seen:
                self.pages()
            return sum("final_grade" in q["sql"] for q in seen.captured_queries)

        self.assertEqual(grade_reads(), 2)
        self.assertEqual(grade_reads(), 0)

    def test_the_number_of_queries_does_not_grow_with_the_rows(self):
        def queries(page):
            cache.clear()
            with CaptureQueriesContext(connection) as seen:
                self.get(self.superadmin, f"super-admin/dashboard/{page}")
            return len(seen)

        before = {page: queries(page) for page in ("schools", "teachers")}
        for n in range(6):
            school = School.objects.create(name=f"School {n}")
            teacher = self.user(f"teacher{n}", UserTypes.TEACHER, school)
            course = Course.objects.create(
                name="Chemistry",
                teacher=teacher,
                session=Session.objects.create(name="Term", teacher=teacher),
            )
            for student in (self.ann, self.bob):
                StudentCourse.objects.create(student=student, course=course)
        after = {page: queries(page) for page in ("schools", "teachers")}
        self.assertEqual(after, before)


class TheStoredFinalGrade(RegradeAverageBase):
    """One check each, on the stored final grade alone."""

    ann_quiz_released = False

    def final(self):
        return number(
            StudentCourse.objects.get(student=self.ann, course=self.course).final_grade
        )

    def test_to_an_equal_score(self):
        self.grade_async(self.ann_quiz, 3, 1)
        self.assertEqual(self.final(), 46.67)

    def test_to_zero_and_back(self):
        self.grade_async(self.ann_quiz, 0, 0)
        self.assertEqual(self.final(), 33.33)  # 10/30
        self.grade_async(self.ann_quiz, 5, 4)
        self.assertEqual(self.final(), 63.33)

    def test_with_missing_work_counted_as_zero(self):
        Assignment.objects.create(
            title="Missed",
            course=self.course,
            status=AssignmentStatus.PUBLISHED,
            total_points=10,
            due_date=timezone.now() - timedelta(days=1),
        )
        self.ok(
            self.client_for(self.teacher).patch(
                f"{API}course/{self.course.pk}/grading-policy",
                {"missing_counts_as_zero": True},
                format="json",
            )
        )
        self.assertEqual(self.final(), 35.0)  # 14/40
        self.grade_async(self.ann_quiz, 5, 4)
        self.assertEqual(self.final(), 47.5)  # 19/40

    def test_excused_work_does_not_count_however_it_is_regraded(self):
        self.ok(
            self.client_for(self.teacher).post(
                f"{API}assignments/{self.quiz.pk}/excused",
                {"student": str(self.ann.pk)},
                format="json",
            )
        )
        self.assertEqual(self.final(), 50.0)  # the Essay alone
        self.grade_async(self.ann_quiz, 5, 4)
        self.assertEqual(self.final(), 50.0)

    def test_an_uncategorized_assignment_does_not_count_in_a_course_with_categories(
        self,
    ):
        """By the Epic E2 rule (Q3), not a fault, but it looks like one: the
        Quiz is re-graded and the final grade stays where it was."""
        category = CourseCategory.objects.create(
            course=self.course, name="Essays", weight_percent=100
        )
        self.essay.category = category
        self.essay.save()
        self.grade_async(self.ann_quiz, 5, 4)
        self.assertEqual(self.final(), 50.0)  # the Essay alone


@override_settings(GRADING_SECOND_OPINION_ENABLED=False)
class AnAIRegradeOfAnUnchangedPaper(RegradeAverageBase):
    """The AI provider is mocked here, not the grading code above it. The
    provider's second answer (10) differs from its first (8)."""

    def provider_calls_and_scores(self):
        lab = Assignment.objects.create(
            title="Lab",
            course=self.course,
            assignment_type=AssignmentTypes.ESSAY,
            status=AssignmentStatus.PUBLISHED,
            total_points=10,
            questions=[reply.essay(1)],
        )
        paper = StudentSubmission.objects.create(
            student=self.ann, assignment=lab, answers=[reply.answer(1)]
        )
        scores = []
        with patch.object(AIProcessor, "execute_graded_task") as provider:
            for mark in (8, 10):
                provider.return_value = provider_reply(
                    provider_payload([provider_evaluation(1, score=mark)])
                )
                self.ok(
                    self.client_for(self.teacher).post(
                        f"{API}submissions/{paper.pk}/grade"
                    )
                )
                paper.refresh_from_db()
                final = StudentCourse.objects.get(
                    student=self.ann, course=self.course
                ).final_grade
                scores.append((number(paper.score), number(final)))
        return provider.call_count, scores

    def test_the_saved_marks_are_reused_so_nothing_changes(self):
        calls, scores = self.provider_calls_and_scores()
        self.assertEqual(calls, 1)
        self.assertEqual(scores, [(8.0, 55.0), (8.0, 55.0)])  # 22/40

    @override_settings(GRADING_ANSWER_CACHE_ENABLED=False)
    def test_without_saved_marks_the_second_answer_counts(self):
        calls, scores = self.provider_calls_and_scores()
        self.assertEqual(calls, 2)
        self.assertEqual(scores, [(8.0, 55.0), (10.0, 60.0)])  # 24/40
