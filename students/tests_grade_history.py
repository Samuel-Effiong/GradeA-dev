"""Epic I-2 push 1: the grade history (docs/evidence/epic-i2/PLAN.md, owner
answers of 2026-12-23).

Each write that replaces a grade copies it whole into GradeHistoryEntry
first, in the same transaction; a write that is refused, or a first
grading, copies nothing. The routes: the history (course teacher and super
admin), restore an earlier grade (owner Q2 B), discard a held re-grade.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from django.urls import reverse
from rest_framework import status

from assignments.tasks import format_grade
from audit.models import AuditEvent
from classrooms.tests_final_grade_zero_score import make_user
from students import services
from students.admin import StudentSubmissionAdmin
from students.data_export import earlier_grades
from students.grading_label import LABEL_FIELDS
from students.models import (
    FeedbackEdit,
    FeedbackWording,
    GradeHistoryEntry,
    GradeSource,
    HeldOutcome,
    ReplacedBy,
    StudentSubmission,
)
from students.tests_formatting_task_superseded import FORMATTER, the_formatters_reply
from students.tests_h279_regrade_pending_approval import HeldBase
from students.tests_manual_grade_formatted_grade import OLD_STATEMENT
from users.models import UserTypes


def entries(submission):
    return list(
        GradeHistoryEntry.objects.filter(submission_id=submission.pk).order_by(
            "replaced_at", "pk"
        )
    )


class HistoryBase(HeldBase):
    """A paper graded 7 by the AI and worded (released unless `released`
    is False). Its student opted in to grade emails."""

    def hand_edit(self, score):
        """A hand edit, then Publish: on a published paper the edit waits
        for Publish (owner, 2026-12-23; students/tests_held_hand_edits.py)."""
        response = super().hand_edit(score)
        self.publish()
        return response

    def edit_released_words(self, text="Edited by the teacher."):
        """An E3 edit on the released words' overall narrative."""
        from students.feedback_edits import sections_of, words_of

        words = words_of(self.row().formatted_grade)
        section = "overall:performance_narrative"
        original = sections_of(words)[section][1]
        return FeedbackEdit.objects.create(
            submission_id=self.submission.pk,
            wording=FeedbackWording.RELEASED,
            section=section,
            original=original,
            edited=text,
            edited_by=self.teacher,
        )

    def history_url(self):
        return reverse(
            "student-submission-grade-history", kwargs={"pk": self.submission.pk}
        )

    def restore(self, entry, user=None):
        self.client.force_authenticate(user or self.teacher)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse(
                    "student-submission-grade-history-restore",
                    kwargs={"pk": self.submission.pk, "entry_id": entry.pk},
                )
            )

    def discard(self, user=None):
        self.client.force_authenticate(user or self.teacher)
        return self.client.post(
            reverse(
                "student-submission-discard-held-result",
                kwargs={"pk": self.submission.pk},
            )
        )


class UnreleasedBase(HistoryBase):
    released = False


# ---------------------------------------------------------------------------
# Site 1: an AI grading over a result that is not released
# ---------------------------------------------------------------------------


class AnAIGradingCopiesTheResultItReplaces(UnreleasedBase):
    def test_the_whole_result_is_copied_with_its_label_and_source(self):
        before = self.row()
        self.regrade(3)

        (entry,) = entries(self.submission)
        self.assertEqual(entry.score, Decimal("7"))
        self.assertEqual(entry.feedback, before.feedback)
        self.assertIn(OLD_STATEMENT, entry.formatted_grade)
        self.assertEqual(entry.graded_at, before.graded_at)
        for name in LABEL_FIELDS:
            self.assertEqual(getattr(entry, name), getattr(before, name), name)
        self.assertEqual(entry.source, GradeSource.AI_GRADING)
        self.assertEqual(entry.replaced_by, ReplacedBy.AI_GRADING)
        self.assertIsNone(entry.held_outcome)
        self.assertFalse(entry.was_released)
        # The new result is current, and nothing was released (FR-I-09).
        row = self.row()
        self.assertEqual(row.score, Decimal("3"))
        self.assertEqual(row.result_source, GradeSource.AI_GRADING)
        self.assertFalse(row.is_published)

    def test_a_first_grading_copies_nothing(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            graded_at=None, feedback=None, score=None
        )
        self.regrade(3)

        self.assertEqual(entries(self.submission), [])

    def test_the_edits_on_the_replaced_words_are_copied_without_who(self):
        edit = self.edit_released_words()
        self.regrade(3)

        (entry,) = entries(self.submission)
        (copied,) = entry.feedback_edits
        self.assertEqual(copied["section"], edit.section)
        self.assertEqual(copied["original"], edit.original)
        self.assertEqual(copied["edited"], "Edited by the teacher.")
        self.assertEqual(copied["wording"], FeedbackWording.RELEASED)
        self.assertNotIn("edited_by", copied)
        # E3 (owner Q6): the edits themselves are gone with the old words.
        self.assertFalse(FeedbackEdit.objects.filter(submission=self.submission))

    def test_a_save_that_fails_leaves_no_entry(self):
        with (
            patch.object(StudentSubmission, "save", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            self.regrade(3)

        self.assertEqual(entries(self.submission), [])


# ---------------------------------------------------------------------------
# Sites 2, 3 and 5: the held re-grade (H-279)
# ---------------------------------------------------------------------------


class AHeldReGradeIsKept(HistoryBase):
    def test_holding_a_regrade_copies_nothing_the_released_result_stays(self):
        self.regrade(3)

        self.assertEqual(entries(self.submission), [])

    def test_a_newer_regrade_keeps_the_held_one(self):
        self.regrade(3)
        self.regrade(4, mark="second")

        (entry,) = entries(self.submission)
        self.assertEqual(entry.score, Decimal("3"))
        self.assertEqual(entry.held_outcome, HeldOutcome.REPLACED_WHILE_HELD)
        self.assertEqual(entry.replaced_by, ReplacedBy.AI_REGRADE_HELD)
        self.assertEqual(entry.source, GradeSource.AI_GRADING)
        self.assertFalse(entry.was_released)
        self.assertEqual(entry.feedback["h279_mark"], "h279-held-result")

    def test_an_approval_copies_the_released_result(self):
        self.regrade(3)
        self.publish()

        (entry,) = entries(self.submission)
        self.assertEqual(entry.score, Decimal("7"))
        self.assertTrue(entry.was_released)
        self.assertEqual(entry.replaced_by, ReplacedBy.AI_REGRADE_APPROVED)
        self.assertEqual(entry.replaced_by_user, self.teacher)
        row = self.row()
        self.assertEqual(row.score, Decimal("3"))
        self.assertEqual(row.result_source, GradeSource.AI_REGRADE_APPROVED)

    def test_a_hand_edit_of_a_held_row_keeps_both_results(self):
        """Owner, 2026-12-23: the edit changes the held re-grade (which goes
        in, replaced while held); its Publish replaces the released one."""
        self.regrade(3)
        self.hand_edit(9)

        held, released = entries(self.submission)
        self.assertEqual(released.score, Decimal("7"))
        self.assertEqual(released.replaced_by, ReplacedBy.TEACHER_EDIT)
        self.assertIsNone(released.held_outcome)
        self.assertEqual(held.score, Decimal("3"))
        self.assertEqual(held.held_outcome, HeldOutcome.REPLACED_WHILE_HELD)
        self.assertEqual(held.replaced_by, ReplacedBy.TEACHER_EDIT)
        self.assertEqual(self.row().result_source, GradeSource.TEACHER_EDIT)

    def test_a_held_result_saved_by_older_code_still_promotes(self):
        """Fixer finding 3: a held result saved before a column existed
        names no value for it. Promotion gives the column its database
        default, not an explicit NULL (a 500 that stopped publish-all)."""
        self.regrade(3)
        row = self.row()
        old_shape = dict(row.pending_result)
        old_shape.pop("grading_model")
        StudentSubmission.objects.filter(pk=row.pk).update(pending_result=old_shape)

        self.publish_all()

        row = self.row()
        self.assertIsNone(row.pending_result)
        self.assertEqual(row.score, Decimal("3"))
        self.assertEqual(row.grading_model, "unlabelled")


# ---------------------------------------------------------------------------
# Site 4: update-grade
# ---------------------------------------------------------------------------


class AHandEditCopiesTheResultItReplaces(HistoryBase):
    def test_the_released_result_is_copied(self):
        self.hand_edit(9)

        (entry,) = entries(self.submission)
        self.assertEqual(entry.score, Decimal("7"))
        self.assertTrue(entry.was_released)
        self.assertEqual(entry.replaced_by, ReplacedBy.TEACHER_EDIT)
        self.assertEqual(entry.replaced_by_user, self.teacher)
        self.assertEqual(self.row().result_source, GradeSource.TEACHER_EDIT)
        self.assertTrue(self.row().was_regraded)

    def test_a_refused_edit_copies_nothing(self):
        response = self.patch_grade(500)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(entries(self.submission), [])


# ---------------------------------------------------------------------------
# Site 6-7: new words for the same result (owner Q4 A)
# ---------------------------------------------------------------------------


class RewordingKeepsTheOldWords(HistoryBase):
    def test_reworded_released_words_are_copied(self):
        old = self.row().formatted_grade
        self.run_task(self.stamp_now())

        (entry,) = entries(self.submission)
        self.assertEqual(entry.formatted_grade, old)
        self.assertEqual(entry.replaced_by, ReplacedBy.FEEDBACK_REWORDED)
        self.assertNotEqual(self.row().formatted_grade, old)

    def test_the_first_words_of_a_held_result_copy_nothing_new_words_do(self):
        self.regrade(3)
        stamp = services.held_result_stamp(self.row())
        self.run_task(stamp)
        self.assertEqual(entries(self.submission), [])

        self.run_task(stamp)

        (entry,) = entries(self.submission)
        self.assertEqual(entry.held_outcome, HeldOutcome.WORDS_REWRITTEN_WHILE_HELD)
        self.assertEqual(entry.replaced_by, ReplacedBy.FEEDBACK_REWORDED)
        self.assertEqual(entry.score, Decimal("3"))


# ---------------------------------------------------------------------------
# Site 9: the admin screen
# ---------------------------------------------------------------------------


class AnAdminChangeIsKept(HistoryBase):
    def test_changing_a_score_in_the_admin_copies_the_result(self):
        admin = make_user("history-admin@example.com", UserTypes.SUPER_ADMIN)
        request = RequestFactory().post("/")
        request.user = admin
        row = self.row()
        row.score = Decimal("5")

        StudentSubmissionAdmin(StudentSubmission, AdminSite()).save_model(
            request, row, form=None, change=True
        )

        (entry,) = entries(self.submission)
        self.assertEqual(entry.score, Decimal("7"))
        self.assertEqual(entry.replaced_by, ReplacedBy.ADMIN_EDIT)
        self.assertEqual(self.row().result_source, GradeSource.ADMIN_EDIT)

    def save_in_admin(self, row, changed):
        admin = make_user("history-admin-2@example.com", UserTypes.SUPER_ADMIN)
        request = RequestFactory().post("/")
        request.user = admin
        StudentSubmissionAdmin(StudentSubmission, AdminSite()).save_model(
            request, row, form=SimpleNamespace(changed_data=changed), change=True
        )

    def test_only_the_changed_fields_are_written_over_the_locked_row(self):
        form_copy = self.row()  # the admin form's object, read before the lock
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            ai_score=Decimal("6")
        )
        form_copy.score = Decimal("5")

        self.save_in_admin(form_copy, ["score"])

        row = self.row()
        self.assertEqual(row.score, Decimal("5"))
        self.assertEqual(row.ai_score, Decimal("6"))
        (entry,) = entries(self.submission)
        self.assertEqual(entry.ai_score, Decimal("6"))

    def test_changing_the_held_result_drops_the_held_edits(self):
        self.regrade(3)
        FeedbackEdit.objects.create(
            submission_id=self.submission.pk,
            wording=FeedbackWording.HELD,
            section="overall:performance_narrative",
            original="old",
            edited="new",
            edited_by=self.teacher,
        )
        row = self.row()
        row.pending_result = None
        row.pending_graded_at = None

        self.save_in_admin(row, ["pending_result", "pending_graded_at"])

        self.assertIsNone(self.row().pending_result)
        self.assertFalse(
            FeedbackEdit.objects.filter(
                submission_id=self.submission.pk, wording=FeedbackWording.HELD
            ).exists()
        )
        (entry,) = entries(self.submission)
        self.assertEqual(entry.held_outcome, HeldOutcome.REPLACED_WHILE_HELD)
        self.assertEqual(entry.score, Decimal("3"))


# ---------------------------------------------------------------------------
# Races (Fixer L4)
# ---------------------------------------------------------------------------


class Races(UnreleasedBase):
    def test_two_gradings_at_once_leave_one_entry_each(self):
        # A second grading lands while the first one's AI call is out.
        self.regrade_through_the_pipeline(5, meanwhile=lambda: self.regrade(3))

        first, second = entries(self.submission)
        self.assertEqual(first.score, Decimal("7"))
        self.assertEqual(second.score, Decimal("3"))
        self.assertEqual(
            {first.replaced_by, second.replaced_by}, {ReplacedBy.AI_GRADING}
        )
        self.assertEqual(self.row().score, Decimal("5"))

    def test_rewording_during_a_grading_copies_the_row_under_the_lock(self):
        # format_grade read the 7 before its AI call; a grading to 3 lands
        # meanwhile. The words it replaces are the row's as it is now.
        def the_ai_call(*args, **kwargs):
            self.regrade(3)
            return the_formatters_reply()

        with (
            patch(FORMATTER, side_effect=the_ai_call),
            patch.object(format_grade, "update_state"),
        ):
            format_grade(str(self.submission.pk), "a prompt")

        scores = [entry.score for entry in entries(self.submission)]
        self.assertEqual(scores[0], Decimal("7"))
        self.assertNotIn(Decimal("7"), scores[1:])
        self.assertEqual(self.row().score, Decimal("3"))


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


class DiscardingAHeldReGrade(HistoryBase):
    def test_the_held_result_is_kept_in_the_history_and_the_hold_emptied(self):
        self.regrade(3)

        response = self.discard()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.row()
        self.assertIsNone(row.pending_result)
        self.assertIsNone(row.pending_graded_at)
        self.assertEqual(self.released_columns(), self.released_before)
        (entry,) = entries(self.submission)
        self.assertEqual(entry.score, Decimal("3"))
        self.assertEqual(entry.held_outcome, HeldOutcome.DISCARDED)
        self.assertEqual(entry.replaced_by, ReplacedBy.DISCARDED)
        (event,) = AuditEvent.objects.filter(
            action="GRADE_CHANGE",
            target_id=self.submission.pk,
            metadata__source="held_regrade_discarded",
        )
        self.assertEqual(event.actor_id, self.teacher.pk)

    def test_nothing_held_is_a_coded_409(self):
        response = self.discard()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["reason_code"], "NO_HELD_REGRADE")
        self.assertEqual(entries(self.submission), [])


class RestoringAnEarlierGrade(HistoryBase):
    def test_the_earlier_grade_and_its_edits_come_back_the_current_is_kept(self):
        edit = self.edit_released_words("Kept with the 7.")
        self.hand_edit(9)
        (earlier,) = entries(self.submission)

        response = self.restore(earlier)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.row()
        self.assertEqual(row.score, Decimal("7"))
        self.assertEqual(row.result_source, GradeSource.RESTORED)
        self.assertTrue(row.was_regraded)
        (back,) = FeedbackEdit.objects.filter(submission=self.submission)
        self.assertEqual(back.edited, "Kept with the 7.")
        self.assertEqual(back.section, edit.section)
        _, replaced = entries(self.submission)
        self.assertEqual(replaced.score, Decimal("9"))
        self.assertEqual(replaced.replaced_by, ReplacedBy.RESTORED)
        self.assertEqual(replaced.source, GradeSource.TEACHER_EDIT)

    def test_a_held_regrade_is_decided_first(self):
        self.hand_edit(9)
        (earlier,) = entries(self.submission)
        self.regrade(3)

        response = self.restore(earlier)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["reason_code"], "REGRADE_AWAITING_APPROVAL")
        self.assertEqual(self.row().score, Decimal("9"))
        self.assertEqual(len(entries(self.submission)), 1)

    def test_another_papers_entry_is_not_found(self):
        self.hand_edit(9)
        (earlier,) = entries(self.submission)
        GradeHistoryEntry.objects.filter(pk=earlier.pk).update(
            submission=StudentSubmission.objects.create(
                student=make_user("other-student@example.com", UserTypes.STUDENT),
                assignment=self.assignment,
                answers=[],
            )
        )

        self.assertEqual(self.restore(earlier).status_code, status.HTTP_404_NOT_FOUND)


class ReadingTheHistory(HistoryBase):
    def setUp(self):
        super().setUp()
        self.hand_edit(9)

    def read(self, user):
        self.client.force_authenticate(user)
        return self.client.get(self.history_url())

    def test_the_course_teacher_reads_a_page_without_labels(self):
        response = self.read(self.teacher)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        (item,) = response.data["results"]
        self.assertEqual(Decimal(str(item["score"])), Decimal("7"))
        self.assertEqual(item["replaced_by"], "teacher_edit")
        for name in LABEL_FIELDS:
            self.assertNotIn(name, item)

    def test_the_super_admin_reads_it(self):
        admin = make_user("history-super@example.com", UserTypes.SUPER_ADMIN)
        admin.is_superuser = True
        admin.save()

        self.assertEqual(self.read(admin).status_code, status.HTTP_200_OK)

    def test_a_bad_id_is_not_found(self):
        admin = make_user("history-super-bad@example.com", UserTypes.SUPER_ADMIN)
        admin.is_superuser = True
        admin.save()
        self.client.force_authenticate(admin)
        good = self.history_url()
        bad = good.replace(str(self.submission.pk), "not-a-uuid")

        self.assertEqual(self.client.get(bad).status_code, status.HTTP_404_NOT_FOUND)


class OnlyTheCourseTeacherIsAnswered(HistoryBase):
    """Fixer M1: anyone else gets 404 on all three routes, and nothing is
    recorded about them (no denial, no grade change)."""

    def setUp(self):
        super().setUp()
        self.hand_edit(9)
        (self.earlier,) = entries(self.submission)

    def test_another_teacher_a_school_admin_and_the_student_get_404(self):
        callers = (
            make_user("history-other-teacher@example.com", UserTypes.TEACHER),
            make_user("history-school@example.com", UserTypes.SCHOOL_ADMIN),
            self.student,
        )
        events = AuditEvent.objects.count()
        for user in callers:
            with self.subTest(user=user.user_type):
                self.client.force_authenticate(user)
                read = self.client.get(self.history_url())
                self.assertEqual(read.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(
                    self.restore(self.earlier, user).status_code,
                    status.HTTP_404_NOT_FOUND,
                )
                self.assertEqual(
                    self.discard(user).status_code, status.HTTP_404_NOT_FOUND
                )

        # No denial and no grade change is recorded. A POST answered 404 is
        # still the house's usual STATE_CHANGE row (route, status), as on
        # every state-changing route; a GET records nothing.
        recorded = AuditEvent.objects.order_by("occurred_at")[events:]
        self.assertEqual(
            sorted(
                (event.action, event.metadata["route"], event.metadata["http_status"])
                for event in recorded
            ),
            sorted(
                [
                    ("STATE_CHANGE", "student-submission-discard-held-result", 404),
                    ("STATE_CHANGE", "student-submission-grade-history-restore", 404),
                ]
                * len(callers)
            ),
        )
        self.assertEqual(self.row().score, Decimal("9"))
        self.assertEqual(len(entries(self.submission)), 1)

    def test_an_entry_id_that_is_not_a_uuid_is_404(self):
        self.client.force_authenticate(self.teacher)
        url = reverse(
            "student-submission-grade-history-restore",
            kwargs={"pk": self.submission.pk, "entry_id": self.earlier.pk},
        ).replace(str(self.earlier.pk), "not-a-uuid")

        self.assertEqual(self.client.post(url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.row().score, Decimal("9"))


class TheStudentsDataHoldsWhatTheyWereShown(HistoryBase):
    def test_only_released_earlier_grades_with_the_edits_laid_over(self):
        self.edit_released_words("What the student read.")
        self.regrade(3)
        self.regrade(4, mark="second")  # the held 3 goes in, never shown
        self.hand_edit(9)  # the held 4 (never shown) and the released 7 go in

        exported = earlier_grades(self.row())

        self.assertEqual([Decimal(str(g["score"])) for g in exported], [Decimal("7")])
        self.assertIn("What the student read.", str(exported[0]["formatted_grade"]))

    def test_the_export_lists_them_and_says_so_in_the_readme(self):
        import io
        import json
        import zipfile

        from students.data_export import (
            EARLIER_GRADES_README_LINE,
            EXPORT_NAMES,
            Scope,
            build_export,
        )

        self.hand_edit(9)

        content, _ = build_export(self.student, Scope("all"))

        archive = zipfile.ZipFile(io.BytesIO(content))
        readme = archive.read(EXPORT_NAMES["readme"]).decode()
        self.assertIn(EARLIER_GRADES_README_LINE, readme)
        rows = json.loads(archive.read(EXPORT_NAMES["students.StudentSubmission"]))
        (row,) = [r for r in rows if r["id"] == str(self.submission.pk)]
        self.assertEqual(
            [Decimal(str(g["score"])) for g in row["earlier_grades"]], [Decimal("7")]
        )

    def test_entries_are_deleted_with_the_paper(self):
        self.hand_edit(9)
        self.row().delete()

        self.assertFalse(GradeHistoryEntry.objects.exists())
