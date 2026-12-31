"""The daily refresh of out-of-date AI student summaries (owner, 2026-12-15).

Only a summary that exists and is out of date (summary_freshness) is written
again, at most once in 24 hours, paid by the course's teacher as a manual
refresh is. A teacher who can't use AI is skipped quietly; a failure is free
and leaves the summary as it was. Only the provider call is mocked: holds,
charges and refunds are real.
"""

import logging
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from assignments.models import Assignment
from billing.models import CreditUsageLog, CreditWallet
from billing.testing.uncharged import UnchargedMixin, reply
from classrooms import summary_refresh
from classrooms.models import Course, EnrollmentStatusType, StudentCourse
from classrooms.summary_freshness import summary_out_of_date
from classrooms.tasks import refresh_out_of_date_summaries
from students.models import BackgroundProcessingTask, StudentSubmission
from users.models import CustomUser, UserTypes

OLD = "An old summary."
NEW = "A new summary."
BEAT = "refresh-out-of-date-student-summaries-daily"


def person(email, kind, **extra):
    return CustomUser.objects.create_user(
        email=email,
        password="testpass123",  # pragma: allowlist secret  # nosec B106
        user_type=kind,
        is_active=True,
        **extra,
    )


class Refresh(UnchargedMixin):
    def setUp(self):
        self.now = timezone.now()
        self.teacher = person("dr.teacher@example.com", UserTypes.TEACHER)
        self.fund(self.teacher)
        # The sweep asks the same plan check before it queues anything.
        access = patch(
            "classrooms.summary_refresh.can_user_access_ai", return_value=(True, "")
        )
        access.start()
        self.addCleanup(access.stop)
        self.course = Course.objects.create(name="Biology", teacher=self.teacher)
        self.assignment = Assignment.objects.create(
            title="Quiz", course=self.course, total_points=10
        )
        self.dispatched = []

    # --- fixtures -------------------------------------------------------

    def enrol(
        self,
        name,
        *,
        summary=OLD,
        written_hours_ago=48,
        graded_hours_ago=30,
        regraded_hours_ago=None,
        course=None,
    ):
        """A student whose summary was written `written_hours_ago`, with one
        submission graded `graded_hours_ago` (None: no grade)."""
        student = person(f"{name}@example.com", UserTypes.STUDENT, first_name=name)
        enrollment = StudentCourse.objects.create(
            course=course or self.course,
            student=student,
            enrollment_status=EnrollmentStatusType.ENROLLED,
            ai_summary=summary,
            ai_summary_generated_at=(
                None
                if written_hours_ago is None
                else self.now - timedelta(hours=written_hours_ago)
            ),
        )

        def ago(hours):
            return None if hours is None else self.now - timedelta(hours=hours)

        StudentSubmission.objects.create(
            student=student,
            assignment=(
                self.assignment
                if course is None
                else Assignment.objects.create(
                    title="Quiz", course=course, total_points=10
                )
            ),
            answers=[],
            score=7,
            graded_at=ago(graded_hours_ago),
            regraded_at=ago(regraded_hours_ago),
        )
        return enrollment

    def saved(self, hours_ago):
        return (self.now - timedelta(hours=hours_ago)).isoformat()

    def sweep(self, *replies):
        """One scheduled run; every task it queues then runs here, in order."""

        def queue(args=(), kwargs=None, countdown=None, **_):
            self.dispatched.append((args, countdown))

        with patch.object(
            summary_refresh.refresh_out_of_date_summary_task(),
            "apply_async",
            side_effect=queue,
        ):
            result = refresh_out_of_date_summaries.apply().get()
        with self.provider(*replies):
            for args, _ in self.dispatched:
                summary_refresh.refresh_one(*args)
        return result

    def summary(self, enrollment):
        enrollment.refresh_from_db()
        return enrollment.ai_summary

    # --- what is refreshed ----------------------------------------------

    def test_an_out_of_date_summary_is_refreshed_and_paid_by_the_teacher(self):
        enrollment = self.enrol("ada")
        self.assertTrue(summary_out_of_date(enrollment))
        self.sweep(reply(NEW, 120))
        self.assertEqual(self.summary(enrollment), NEW)
        self.assertFalse(summary_out_of_date(enrollment))
        self.assertSpent(self.teacher, 120)
        row = CreditUsageLog.objects.get(wallet__user=self.teacher)
        self.assertEqual(row.feature, "Student Summary")
        # Nobody polls it: no tracking row, as the refresh after a grade.
        self.assertFalse(BackgroundProcessingTask.objects.exists())

    def test_a_re_grade_counts_as_a_change(self):
        enrollment = self.enrol("bea", graded_hours_ago=60, regraded_hours_ago=30)
        self.sweep(reply(NEW, 120))
        self.assertEqual(self.summary(enrollment), NEW)

    def test_an_up_to_date_summary_is_not_touched(self):
        enrollment = self.enrol("cy", graded_hours_ago=60)
        self.assertFalse(summary_out_of_date(enrollment))
        self.sweep()
        self.assertEqual(self.summary(enrollment), OLD)
        self.assertEqual(self.dispatched, [])
        self.assertSpent(self.teacher)

    def test_no_first_summary_is_written(self):
        for name, summary, written in (("di", None, None), ("ed", "", 48)):
            with self.subTest(name):
                enrollment = self.enrol(
                    name, summary=summary, written_hours_ago=written
                )
                self.sweep()
                self.assertEqual(self.summary(enrollment), summary)
        self.assertEqual(self.dispatched, [])
        self.assertSpent(self.teacher)

    def test_a_summary_written_in_the_last_24_hours_waits(self):
        """Manual or automatic, the time written is what counts."""
        enrollment = self.enrol("flo", written_hours_ago=23, graded_hours_ago=2)
        self.assertTrue(summary_out_of_date(enrollment))
        self.sweep()
        self.assertEqual(self.summary(enrollment), OLD)
        self.assertSpent(self.teacher)

    def test_twice_in_a_day_refreshes_once(self):
        enrollment = self.enrol("gus")
        self.sweep(reply(NEW, 120))
        # A new grade an hour later: out of date again, but written today.
        StudentSubmission.objects.filter(student=enrollment.student).update(
            regraded_at=timezone.now() + timedelta(seconds=1)
        )
        self.assertTrue(
            summary_out_of_date(StudentCourse.objects.get(pk=enrollment.pk))
        )
        self.dispatched = []
        self.sweep()
        self.assertEqual(self.dispatched, [])
        self.assertSpent(self.teacher, 120)

    def test_a_summary_refreshed_after_the_sweep_is_not_paid_again(self):
        """The queued task asks again: a teacher's refresh in between wins."""
        enrollment = self.enrol("hal")

        def queue(args=(), kwargs=None, countdown=None, **_):
            self.dispatched.append((args, countdown))

        with patch.object(
            summary_refresh.refresh_out_of_date_summary_task(),
            "apply_async",
            side_effect=queue,
        ):
            refresh_out_of_date_summaries.apply().get()
        StudentCourse.objects.filter(pk=enrollment.pk).update(
            ai_summary="By hand.", ai_summary_generated_at=timezone.now()
        )
        with self.provider():
            for args, _ in self.dispatched:
                self.assertEqual(summary_refresh.refresh_one(*args), "skipped")
        self.assertEqual(self.summary(enrollment), "By hand.")
        self.assertSpent(self.teacher)

    # --- who is skipped -------------------------------------------------

    def test_a_teacher_who_cannot_use_ai_is_skipped_quietly(self):
        enrollment = self.enrol("ivy")
        with patch(
            "classrooms.summary_refresh.can_user_access_ai",
            return_value=(False, "No active subscription"),
        ), self.assertNoLogs(level=logging.ERROR):
            self.sweep()
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.summary(enrollment), OLD)
        self.assertTrue(summary_out_of_date(enrollment))
        self.assertSpent(self.teacher)

    def test_an_empty_wallet_is_skipped_quietly(self):
        enrollment = self.enrol("jo")
        CreditWallet.objects.get(user=self.teacher).buckets.all().delete()
        with self.assertNoLogs(level=logging.ERROR):
            self.sweep()
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.summary(enrollment), OLD)
        self.assertFalse(CreditUsageLog.objects.exists())

    def test_a_refusal_when_the_task_runs_is_quiet_and_free(self):
        """The wallet emptied between the sweep and the task."""
        enrollment = self.enrol("kit")

        def queue(args=(), kwargs=None, countdown=None, **_):
            self.dispatched.append((args, countdown))

        with patch.object(
            summary_refresh.refresh_out_of_date_summary_task(),
            "apply_async",
            side_effect=queue,
        ):
            refresh_out_of_date_summaries.apply().get()
        with patch(
            "ai_processor.services.can_user_access_ai",
            return_value=(False, "No active subscription"),
        ), self.provider(), self.assertNoLogs(level=logging.ERROR):
            for args, _ in self.dispatched:
                self.assertEqual(summary_refresh.refresh_one(*args), "refused")
        self.assertEqual(self.summary(enrollment), OLD)
        self.assertTrue(summary_out_of_date(enrollment))
        self.assertFalse(CreditUsageLog.objects.filter(is_refunded=False).exists())

    def test_an_ai_failure_is_free_and_keeps_the_summary(self):
        enrollment = self.enrol("lou")
        self.sweep(reply("", 100))
        self.assertEqual(self.summary(enrollment), OLD)
        self.assertTrue(summary_out_of_date(enrollment))
        self.assertSpent(self.teacher)

    def test_courses_without_a_paying_teacher_are_skipped(self):
        retired = person("retired@example.com", UserTypes.TEACHER)
        self.fund(retired)
        CustomUser.objects.filter(pk=retired.pk).update(is_active=False)
        cases = {
            "no teacher": Course.objects.create(name="Orphan"),
            "inactive teacher": Course.objects.create(name="Old", teacher=retired),
            "archived course": Course.objects.create(
                name="Archived", teacher=self.teacher, is_active=False
            ),
        }
        enrollments = {
            name: self.enrol(f"s{i}", course=course)
            for i, (name, course) in enumerate(cases.items())
        }
        self.sweep()
        self.assertEqual(self.dispatched, [])
        for name, enrollment in enrollments.items():
            with self.subTest(name):
                self.assertEqual(self.summary(enrollment), OLD)

    def test_a_withdrawn_student_is_skipped(self):
        enrollment = self.enrol("max")
        StudentCourse.objects.filter(pk=enrollment.pk).update(
            enrollment_status=EnrollmentStatusType.WITHDRAWN
        )
        self.sweep()
        self.assertEqual(self.dispatched, [])

    # --- load -----------------------------------------------------------

    def test_one_task_per_summary_spread_out_and_capped(self):
        for i in range(4):
            self.enrol(f"n{i}", written_hours_ago=48 + i)
        with patch.object(summary_refresh, "MAX_PER_RUN", 3):
            result = self.sweep(*(reply(NEW, 10) for _ in range(3)))
        self.assertEqual(len(self.dispatched), 3)
        countdowns = [countdown for _, countdown in self.dispatched]
        self.assertEqual(countdowns, sorted(set(countdowns)))
        self.assertEqual(countdowns[0], 0)
        self.assertIn("queued 3", result)
        self.assertIn("left for tomorrow 1", result)
        # The oldest summaries go first.
        written = [
            StudentCourse.objects.get(pk=args[0]).student.first_name
            for args, _ in self.dispatched
        ]
        self.assertEqual(written, ["n3", "n2", "n1"])

    def test_the_queries_do_not_grow_with_the_enrollments(self):
        def count(n):
            StudentCourse.objects.all().delete()
            for i in range(n):
                self.enrol(f"q{n}x{i}")
            self.dispatched = []
            with patch.object(
                summary_refresh.refresh_out_of_date_summary_task(),
                "apply_async",
                side_effect=lambda **kw: None,
            ):
                from django.db import connection
                from django.test.utils import CaptureQueriesContext

                with CaptureQueriesContext(connection) as queries:
                    summary_refresh.run()
            return len(queries)

        self.assertEqual(count(2), count(6))

    def test_the_due_query_agrees_with_summary_out_of_date(self):
        cases = [
            self.enrol("r1"),
            self.enrol("r2", graded_hours_ago=60),
            self.enrol("r3", graded_hours_ago=None),
            self.enrol("r4", graded_hours_ago=60, regraded_hours_ago=30),
            self.enrol("r5", graded_hours_ago=None, regraded_hours_ago=60),
        ]
        # A held hand edit (owner, 2026-12-31): the row's own regrade time is
        # the edit's, and the released one is kept in the held result.
        held = {"result_source": "teacher_edit"}
        expected = {}
        for name, pending, out_of_date in (
            ("h1", {**held, "released_regraded_at": None}, False),
            ("h2", {**held, "released_regraded_at": self.saved(60)}, False),
            ("h3", {**held, "released_regraded_at": self.saved(30)}, True),
            ("h4", held, True),
        ):
            enrollment = self.enrol(name, graded_hours_ago=60, regraded_hours_ago=2)
            StudentSubmission.objects.filter(student=enrollment.student).update(
                pending_result=pending
            )
            expected[name] = out_of_date
            cases.append(enrollment)
        due = set(
            summary_refresh.due_enrollments(self.now).values_list("pk", flat=True)
        )
        for enrollment in cases:
            with self.subTest(enrollment.student.first_name):
                self.assertEqual(enrollment.pk in due, summary_out_of_date(enrollment))
                name = enrollment.student.first_name
                if name in expected:
                    self.assertEqual(enrollment.pk in due, expected[name])

    def test_logs_carry_counts_only(self):
        enrollment = self.enrol("Zelda")
        with self.assertLogs("classrooms.summary_refresh", logging.INFO) as logs:
            self.sweep(reply(NEW, 120))
        text = "\n".join(logs.output)
        for secret in (
            "Zelda",
            "zelda@example.com",
            OLD,
            NEW,
            "Biology",
            "dr.teacher@example.com",
            str(enrollment.student_id),
        ):
            self.assertNotIn(secret, text)

    # --- the schedule ---------------------------------------------------

    def test_the_schedule_runs_it_once_a_day_with_the_beat_lock(self):
        entry = settings.CELERY_BEAT_SCHEDULE[BEAT]
        self.assertEqual(
            entry["task"], "classrooms.tasks.refresh_out_of_date_summaries"
        )
        schedule: Any = entry["schedule"]  # a crontab; its fields are set at runtime
        self.assertEqual(schedule.hour, {7})
        self.assertEqual(schedule.minute, {0})
        self.assertIn(BEAT, settings.BEAT_HEALTH_EXPECTATIONS)
        # The lock itself: AutoGrader.tests_beat_locks checks every entry.


@override_settings(BILLING_HOLDS_ENABLED=True)
class RefreshHoldsOn(Refresh, APITestCase):
    holds_on = True


@override_settings(BILLING_HOLDS_ENABLED=False)
class RefreshHoldsOff(Refresh, APITestCase):
    holds_on = False
