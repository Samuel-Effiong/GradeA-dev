"""A held hand edit does not make the AI summary out of date (owner,
2026-12-31): the released grade has not changed yet.

A held hand edit writes its own time into the row's `regraded_at`, which the
formatting task's guard needs (H-145). The held result therefore keeps the
time the row had before it (`released_regraded_at`): the summary's
out-of-date rule reads that one, and it goes back to the row when the edit is
cleared, discarded or replaced by a newer AI re-grade.
"""

import json
from datetime import timedelta

from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from classrooms.models import StudentCourse
from classrooms.summary_freshness import summary_out_of_date
from classrooms.summary_refresh import due_enrollments
from students import services
from students.grade_history import COPIED_FIELDS
from students.models import GradeHistoryEntry, GradingState, StudentSubmission
from students.tests_formatting_task_superseded import WORDED_BY_THIS_RUN
from students.tests_h279_regrade_pending_approval import HeldBase

KEY = "released_regraded_at"


class HeldEditBase(HeldBase):
    """Graded 4 days ago, edited by hand 3 days ago, summarized 2 days ago."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        # Not a whole millisecond: JSON times are cut to one.
        self.regraded = (now - timedelta(days=3)).replace(microsecond=123457)
        self.written = now - timedelta(days=2)
        self.set_row(graded_at=now - timedelta(days=4), regraded_at=self.regraded)
        self.enrolled = StudentCourse.objects.get(
            student=self.student, course=self.assignment.course
        )
        StudentCourse.objects.filter(pk=self.enrolled.pk).update(
            ai_summary="AI SUMMARY", ai_summary_generated_at=self.written
        )
        self.enrolled.refresh_from_db()

    def set_row(self, **values):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(**values)

    def discard(self):
        services.discard_pending(self.submission.pk, actor=self.teacher)

    def dashboard_says(self):
        cache.clear()
        self.client.force_authenticate(self.teacher)
        response = self.client.get(
            f"/api/v1/teacher-admin/dashboard/students/{self.assignment.course_id}"
        )
        self.assertEqual(response.status_code, 200, response.data)
        (row,) = [
            row
            for row in response.data["results"]
            if str(row["student_id"]) == str(self.student.pk)
        ]
        return row["ai_student_summary_out_of_date"]

    def assert_out_of_date(self, expected):
        """The summary's own flag, the daily refresh and the dashboard."""
        due = due_enrollments(timezone.now()).filter(pk=self.enrolled.pk).exists()
        self.assertEqual(
            {
                "summary": summary_out_of_date(self.enrolled),
                "daily refresh": due,
                "dashboard": self.dashboard_says(),
            },
            dict.fromkeys(("summary", "daily refresh", "dashboard"), expected),
        )

    def assert_as_if_never_edited(self, regraded_at):
        row = self.row()
        self.assertIsNone(row.pending_result)
        self.assertEqual(row.regraded_at, regraded_at)
        self.assert_out_of_date(False)


class TheSummaryWaitsForTheRelease(HeldEditBase):
    def test_the_fixture_is_up_to_date(self):
        self.assert_out_of_date(False)

    def test_a_held_edit_leaves_it_up_to_date(self):
        self.hand_edit(4)

        self.assertIsNotNone(self.row().pending_result)
        self.assert_out_of_date(False)

    def test_publishing_the_edit_makes_it_out_of_date(self):
        self.hand_edit(4)
        self.publish()

        self.assert_out_of_date(True)

    def test_an_unreleased_papers_edit_makes_it_out_of_date_at_once(self):
        self.set_row(is_published=False)
        self.hand_edit(4)

        self.assertIsNone(self.row().pending_result)
        self.assert_out_of_date(True)

    def test_an_edit_back_to_the_released_numbers(self):
        self.hand_edit(4)
        self.hand_edit(7)

        self.assert_as_if_never_edited(self.regraded)

    def test_a_discarded_edit(self):
        self.hand_edit(4)
        self.discard()

        self.assert_as_if_never_edited(self.regraded)

    def test_a_second_edit_keeps_the_first_ones_saved_time(self):
        self.hand_edit(4)
        self.hand_edit(5)
        self.assert_out_of_date(False)
        self.discard()

        self.assert_as_if_never_edited(self.regraded)

    def test_a_paper_never_edited_before_goes_back_to_no_time(self):
        for drop in (self.discard, lambda: self.hand_edit(7)):
            with self.subTest(drop=drop):
                self.set_row(regraded_at=None)
                self.hand_edit(4)
                self.hand_edit(5)
                held = self.row().pending_result
                self.assertIn(KEY, held)
                self.assertIsNone(held[KEY])
                self.assert_out_of_date(False)
                drop()

                self.assert_as_if_never_edited(None)

    def test_an_earlier_change_not_yet_summarized_still_counts(self):
        later = self.written + timedelta(hours=1)
        for change in ({"regraded_at": later}, {"graded_at": later}):
            with self.subTest(change=change):
                self.set_row(regraded_at=self.regraded)
                self.set_row(**change)
                self.assert_out_of_date(True)
                self.hand_edit(4)
                self.assert_out_of_date(True)
                self.discard()
                self.assert_out_of_date(True)


class WithAnAIRegrade(HeldEditBase):
    def setUp(self):
        super().setUp()
        self.regrade(3)

    def test_the_ai_regrade_alone_is_as_before(self):
        self.assertNotIn(KEY, self.row().pending_result)
        self.assert_out_of_date(False)
        self.publish()
        self.assertEqual(self.row().regraded_at, self.regraded)
        self.assert_out_of_date(True)

    def test_an_edit_on_it_then_published(self):
        self.hand_edit(4)
        self.assert_out_of_date(False)
        self.publish()

        self.assert_out_of_date(True)

    def test_an_edit_on_it_then_discarded(self):
        self.hand_edit(4)
        self.discard()

        self.assert_as_if_never_edited(self.regraded)

    def test_an_edit_on_it_then_replaced_by_a_newer_one(self):
        self.hand_edit(4)
        self.regrade(5, mark="second")

        row = self.row()
        self.assertNotIn(KEY, row.pending_result)
        self.assertEqual(row.regraded_at, self.regraded)
        self.assert_out_of_date(False)

        # The newer one's own wording still finds it.
        self.run_task(services.held_result_stamp(self.submission))
        self.assertIn(WORDED_BY_THIS_RUN, self.row().pending_result["formatted_grade"])


class AHoldMadeBeforeThis(HeldEditBase):
    """No saved time: read as it was, and never as "nothing changed"."""

    def setUp(self):
        super().setUp()
        self.hand_edit(4)
        row = self.row()
        self.edited = row.regraded_at
        held = dict(row.pending_result)
        held.pop(KEY, None)
        self.set_row(pending_result=held)

    def test_it_reads_as_before(self):
        self.assert_out_of_date(True)
        self.discard()
        self.assertEqual(self.row().regraded_at, self.edited)
        self.assert_out_of_date(True)

    def test_a_further_edit_never_hides_a_change(self):
        self.hand_edit(5)
        self.assert_out_of_date(True)
        self.discard()
        self.assertEqual(self.row().regraded_at, self.edited)


class TheFormattingTask(HeldEditBase):
    def test_one_for_the_released_result_waits_out_the_held_edit(self):
        stamp = self.stamp_now()
        self.hand_edit(4)

        self.run_task(stamp)

        self.assertNotIn(WORDED_BY_THIS_RUN, self.stored_formatted())
        self.assertNotIn(
            WORDED_BY_THIS_RUN, self.row().pending_result["formatted_grade"]
        )

    def test_one_for_the_released_result_words_it_again_once_dropped(self):
        for drop in (self.discard, lambda: self.hand_edit(7)):
            with self.subTest(drop=drop):
                stamp = self.stamp_now()
                self.hand_edit(4)
                drop()
                self.assertEqual(self.stamp_now(), stamp)

        self.run_task(stamp)

        self.assertIn(WORDED_BY_THIS_RUN, self.stored_formatted())
        self.assertIn("You scored 7 out of 10 points", self.stored_formatted())

    def test_one_for_the_dropped_edit_writes_nothing(self):
        self.hand_edit(4)
        dropped = services.held_result_stamp(self.row())
        self.discard()
        self.run_task(dropped)
        self.assertNotIn(WORDED_BY_THIS_RUN, self.stored_formatted())

        self.hand_edit(5)
        self.run_task(dropped)
        self.assertNotIn(
            WORDED_BY_THIS_RUN, self.row().pending_result["formatted_grade"]
        )


class AScheduledGrading(HeldEditBase):
    """It skips a paper the teacher graded by hand after its time."""

    def claims(self):
        claimed = services._claim_submission_for_grading(
            self.submission.pk, scheduled_for=self.written
        )
        self.set_row(grading_state=GradingState.IDLE, grading_started_at=None)
        return claimed

    def test_it_is_skipped_only_while_the_edit_is_held(self):
        self.assertTrue(self.claims())
        for drop in (self.discard, lambda: self.hand_edit(7)):
            with self.subTest(drop=drop):
                self.hand_edit(4)
                self.assertFalse(self.claims())
                drop()
                self.assertTrue(self.claims())


class TheSavedTimeIsNeverShown(HeldEditBase):
    def get(self, url):
        cache.clear()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        return json.dumps(response.data, cls=DjangoJSONEncoder)

    def test_no_answer_history_row_or_audit_event_has_it(self):
        edited = self.hand_edit(4)
        self.assertIn(KEY, self.row().pending_result)
        self.assertIsNotNone(edited.data["pending_result"])
        self.assertNotIn(KEY, json.dumps(edited.data, cls=DjangoJSONEncoder))

        detail = reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        for user in (self.teacher, self.student):
            self.client.force_authenticate(user)
            for url in (detail, reverse("student-submission-list")):
                with self.subTest(user=user.user_type, url=url):
                    self.assertNotIn(KEY, self.get(url))

        self.discard()
        self.client.force_authenticate(self.teacher)
        history = self.get(
            reverse(
                "student-submission-grade-history",
                kwargs={"pk": self.submission.pk},
            )
        )
        self.assertIn("discarded", history)
        self.assertNotIn(KEY, history)
        entry = GradeHistoryEntry.objects.get()
        self.assertNotIn(
            KEY,
            json.dumps(
                {name: getattr(entry, name) for name in COPIED_FIELDS},
                cls=DjangoJSONEncoder,
            ),
        )
        for event in AuditEvent.objects.filter(target_id=self.submission.pk):
            self.assertNotIn(KEY, json.dumps(event.metadata, cls=DjangoJSONEncoder))

    def test_it_reaches_no_released_column(self):
        self.assertNotIn(KEY, services.HELD_RESULT_FIELDS)
        self.hand_edit(4)
        self.assertNotIn(KEY, services.held_values(self.row().pending_result))
        self.publish()
        self.assertNotIn(KEY, json.dumps(self.row().feedback))
