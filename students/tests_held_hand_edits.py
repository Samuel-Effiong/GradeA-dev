"""A hand grade edit of a published paper waits for Publish (owner,
2026-12-23), as an AI re-grade does (H-279).

Rulings:
1. An unpublished paper's edit applies at once, as before.
2. A published paper's edit goes into the held result (pending_result,
   pending_graded_at), marked result_source "teacher_edit". The released
   columns do not move; the teacher's page shows both.
3. An edit of a held AI re-grade edits the held result, which stays held.
4. The student, averages and reports keep the released grade meanwhile.
5. Publish, publish-all and discard release or drop it as any held result.
   Publishing a held hand edit records it as a teacher edit and refreshes
   no AI summary (SM Q1).
6. An edit that brings a hand-only hold back to the released numbers
   clears it: no email, no history row (SM Q2: a hold with an AI re-grade
   underneath stays held).
7. An AI re-grade landing on a held hand edit replaces it.
8. Free, and the AI's words and the teacher's E3 edits are kept.
"""

from decimal import Decimal

from django.urls import reverse

from audit.models import AuditEvent
from billing.models import CreditBucket
from students import services
from students.models import (
    FeedbackEdit,
    FeedbackWording,
    GradeHistoryEntry,
    GradeSource,
    HeldOutcome,
    ReplacedBy,
    StudentSubmission,
)
from students.tests_h279_regrade_pending_approval import HELD_MARK, TITLE, HeldBase
from students.tests_question_scores import ScoresBase

HELD_EDITED = "held_grade_edited"
HELD_CLEARED = "held_grade_cleared"


def sources(submission_id):
    return [
        (event.metadata or {}).get("source")
        for event in AuditEvent.objects.filter(
            action="GRADE_CHANGE", target_id=submission_id
        ).order_by("occurred_at")
    ]


def held_score(row, number):
    for evaluation in row.pending_result["feedback"]["question_evaluations"]:
        if str(evaluation["question_number"]) == str(number):
            return evaluation["score_awarded"]
    raise AssertionError(f"no question {number}")


# ---------------------------------------------------------------------------
# Per-question and total edits, on the three-question paper
# ---------------------------------------------------------------------------


class AnUnpublishedPaperChangesAtOnce(ScoresBase):
    def setUp(self):
        super().setUp()
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            is_published=False
        )

    def test_the_edit_is_the_grade(self):
        response = self.patch_grade({"question_scores": {"3": 5}})

        self.assertEqual(response.status_code, 200, response.data)
        row = self.row()
        self.assertEqual(row.score, Decimal("15"))
        self.assertEqual(self.ev(3, row)["score_awarded"], 5)
        self.assertIsNone(row.pending_result)
        self.assertEqual(row.result_source, GradeSource.TEACHER_EDIT)


class APublishedPapersEditWaits(ScoresBase):
    def released(self):
        row = self.row()
        return (
            row.score,
            row.score_percentage,
            row.max_points,
            row.feedback,
            row.formatted_grade,
            row.raw_input,
            row.needs_review,
            row.review_reasons,
            row.graded_at,
            row.result_source,
        )

    def test_the_released_columns_do_not_move(self):
        before = self.released()

        response = self.patch_grade({"question_scores": {"3": 5}})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.released(), before)

    def test_the_held_result_is_the_edit_marked_as_the_teachers(self):
        graded_at = self.row().graded_at

        self.patch_grade({"question_scores": {"3": 5}})

        row = self.row()
        held = row.pending_result
        self.assertEqual(Decimal(str(held["score"])), Decimal("15"))
        self.assertEqual(Decimal(str(held["score_percentage"])), Decimal("60"))
        self.assertEqual(held_score(row, 3), 5)
        self.assertEqual(held_score(row, 1), 6)
        self.assertEqual(held["feedback"]["grading_summary"]["total_score"], 15)
        self.assertEqual(held["result_source"], GradeSource.TEACHER_EDIT)
        self.assertIs(held["on_ai_regrade"], False)
        self.assertEqual(row.pending_graded_at, graded_at)

    def test_the_ai_words_are_kept_in_the_held_result(self):
        self.patch_grade({"question_scores": {"3": 5}})

        held = self.row().pending_result["feedback"]
        self.assertEqual(
            [e["evaluation_rationale"] for e in held["question_evaluations"]],
            ["RATIONALE ONE", "RATIONALE TWO", "RATIONALE THREE"],
        )

    def test_the_parts_and_the_total_agree(self):
        self.patch_grade({"question_scores": {"1": 7.5}})

        row = self.row()
        parts = sum(
            Decimal(str(e["score_awarded"]))
            for e in row.pending_result["feedback"]["question_evaluations"]
        )
        self.assertEqual(parts, Decimal(str(row.pending_result["score"])))

    def test_the_answer_shows_the_waiting_and_the_previous_grade(self):
        response = self.patch_grade({"question_scores": {"3": 5}})

        self.assertEqual(Decimal(str(response.data["score"])), Decimal("13"))
        self.assertEqual(
            Decimal(str(response.data["pending_result"]["score"])), Decimal("15")
        )
        previous = {
            str(e["question_number"]): e["score_awarded"]
            for e in response.data["feedback"]["question_evaluations"]
        }
        self.assertEqual(previous["3"], 3)

    def test_a_total_only_edit_waits_too(self):
        self.patch_grade({"score": 20})

        row = self.row()
        self.assertEqual(row.score, Decimal("13"))
        self.assertEqual(Decimal(str(row.pending_result["score"])), Decimal("20"))

    def test_no_email_no_summary_and_no_task(self):
        self.patch_grade({"question_scores": {"3": 5}})

        self.notice.assert_not_called()
        self.summary.delay.assert_not_called()
        self.task.delay.assert_not_called()

    def test_it_is_free(self):
        used = list(CreditBucket.objects.values_list("used_credits", flat=True))

        self.patch_grade({"question_scores": {"3": 5}})

        self.assertEqual(
            list(CreditBucket.objects.values_list("used_credits", flat=True)), used
        )

    def test_one_audit_event_and_no_history_row(self):
        before = len(sources(self.submission.pk))

        self.patch_grade({"question_scores": {"3": 5}})

        self.assertEqual(sources(self.submission.pk)[before:], [HELD_EDITED])
        self.assertFalse(GradeHistoryEntry.objects.exists())

    def test_the_student_reads_the_released_grade(self):
        self.patch_grade({"question_scores": {"3": 5}})

        self.client.force_authenticate(self.student)
        response = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": self.submission.pk})
        )
        self.assertEqual(Decimal(str(response.data["score"])), Decimal("13"))

    def test_a_second_edit_changes_the_waiting_grade(self):
        self.patch_grade({"question_scores": {"3": 5}})
        self.patch_grade({"question_scores": {"1": 7}})

        row = self.row()
        self.assertEqual((held_score(row, 1), held_score(row, 3)), (7, 5))
        self.assertEqual(Decimal(str(row.pending_result["score"])), Decimal("16"))
        self.assertEqual(row.score, Decimal("13"))
        self.assertFalse(GradeHistoryEntry.objects.exists())

    def test_an_edit_back_to_the_released_numbers_clears_it(self):
        self.patch_grade({"question_scores": {"3": 5}})
        before = len(sources(self.submission.pk))

        response = self.patch_grade({"question_scores": {"3": 3}})

        self.assertEqual(response.status_code, 200, response.data)
        row = self.row()
        self.assertIsNone(row.pending_result)
        self.assertIsNone(row.pending_graded_at)
        self.assertEqual(sources(self.submission.pk)[before:], [HELD_CLEARED])
        self.assertFalse(GradeHistoryEntry.objects.exists())
        self.notice.assert_not_called()

    def test_an_edit_of_the_released_numbers_holds_nothing(self):
        self.patch_grade({"question_scores": {"3": 3}})

        self.assertIsNone(self.row().pending_result)

    def test_a_refused_edit_holds_nothing(self):
        response = self.patch_grade({"score": 999})

        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.row().pending_result)


# ---------------------------------------------------------------------------
# Publish, discard, and AI re-grades, on the H-279 paper (released 7/10)
# ---------------------------------------------------------------------------


class PublishReleasesAHeldHandEdit(HeldBase):
    def setUp(self):
        super().setUp()
        self.hand_edit(4)

    def test_it_waits_and_the_student_is_not_told(self):
        row = self.row()
        self.assertEqual(row.score, Decimal("7"))
        self.assertEqual(Decimal(str(row.pending_result["score"])), Decimal("4"))
        self.assertEqual(self.subjects(), [f"Assignment graded: {TITLE}"])
        self.assert_final_grade("70.00")

    def assert_released_four(self):
        row = self.row()
        self.assertEqual(row.score, Decimal("4"))
        self.assertIsNone(row.pending_result)
        self.assertEqual(row.result_source, GradeSource.TEACHER_EDIT)
        self.assertTrue(row.was_regraded)
        self.assertEqual(
            self.subjects(),
            [f"Assignment graded: {TITLE}", f"Updated grade: {TITLE}"],
        )
        self.summary.delay.assert_not_called()
        entry = GradeHistoryEntry.objects.get()
        self.assertEqual(entry.replaced_by, ReplacedBy.TEACHER_EDIT)
        self.assertEqual(Decimal(str(entry.score)), Decimal("7"))
        self.assert_final_grade("40.00")

    def test_publish_releases_it(self):
        self.publish()

        self.assert_released_four()

    def test_publish_all_releases_it(self):
        self.publish_all()

        self.assert_released_four()

    def test_discard_keeps_the_released_grade(self):
        services.discard_pending(self.submission.pk, actor=self.teacher)

        row = self.row()
        self.assertEqual(row.score, Decimal("7"))
        self.assertIsNone(row.pending_result)
        entry = GradeHistoryEntry.objects.get()
        self.assertEqual(entry.source, GradeSource.TEACHER_EDIT)
        self.assertEqual(entry.held_outcome, HeldOutcome.DISCARDED)
        self.assertEqual(Decimal(str(entry.score)), Decimal("4"))

    def test_an_ai_regrade_landing_replaces_it(self):
        self.regrade(3)

        row = self.row()
        self.assertEqual(Decimal(str(row.pending_result["score"])), Decimal("3"))
        self.assertNotIn("result_source", row.pending_result)
        entry = GradeHistoryEntry.objects.get()
        self.assertEqual(entry.source, GradeSource.TEACHER_EDIT)
        self.assertEqual(entry.held_outcome, HeldOutcome.REPLACED_WHILE_HELD)


class AHandEditOfAHeldAIRegrade(HeldBase):
    def setUp(self):
        super().setUp()
        self.regrade(3)

    def test_it_edits_the_held_result_which_stays_held(self):
        self.hand_edit(4)

        row = self.row()
        self.assertEqual(row.score, Decimal("7"))
        held = row.pending_result
        self.assertEqual(Decimal(str(held["score"])), Decimal("4"))
        self.assertEqual(held["feedback"]["h279_mark"], HELD_MARK)
        self.assertEqual(held["result_source"], GradeSource.TEACHER_EDIT)
        self.assertIs(held["on_ai_regrade"], True)
        self.assertEqual(self.subjects(), [f"Assignment graded: {TITLE}"])

    def test_the_ai_regrade_goes_to_the_history(self):
        self.hand_edit(4)

        entry = GradeHistoryEntry.objects.get()
        self.assertEqual(entry.source, GradeSource.AI_GRADING)
        self.assertEqual(entry.held_outcome, HeldOutcome.REPLACED_WHILE_HELD)
        self.assertEqual(entry.replaced_by, ReplacedBy.TEACHER_EDIT)
        self.assertEqual(Decimal(str(entry.score)), Decimal("3"))

    def test_a_second_edit_writes_no_second_history_row(self):
        self.hand_edit(4)
        self.hand_edit(5)

        self.assertEqual(GradeHistoryEntry.objects.count(), 1)
        self.assertEqual(Decimal(str(self.row().pending_result["score"])), Decimal("5"))

    def test_back_to_the_released_numbers_it_stays_held(self):
        self.hand_edit(7)

        row = self.row()
        self.assertIsNotNone(row.pending_result)
        self.assertEqual(row.pending_result["feedback"]["h279_mark"], HELD_MARK)

    def test_publish_releases_the_edited_regrade_as_a_teacher_edit(self):
        self.hand_edit(4)

        self.publish()

        row = self.row()
        self.assertEqual(row.score, Decimal("4"))
        self.assertEqual(row.feedback["h279_mark"], HELD_MARK)
        self.assertEqual(row.result_source, GradeSource.TEACHER_EDIT)
        self.summary.delay.assert_not_called()

    def test_an_ai_regrade_publish_still_refreshes_the_summary(self):
        """The control: an unedited AI hold behaves as before."""
        self.publish()

        self.assertEqual(self.row().result_source, GradeSource.AI_REGRADE_APPROVED)
        self.summary.delay.assert_called_once()


class TheTeachersFeedbackEditsSurvive(HeldBase):
    def add_edit(self, wording):
        return FeedbackEdit.objects.create(
            submission=self.row(),
            wording=wording,
            section="overall",
            original={"text": "AI words"},
            edited={"text": "TEACHER WORDS"},
        )

    def test_a_released_edit_is_still_there_after_publish(self):
        self.add_edit(FeedbackWording.RELEASED)

        self.hand_edit(4)
        held = FeedbackEdit.objects.filter(wording=FeedbackWording.HELD)
        self.assertEqual([e.edited for e in held], [{"text": "TEACHER WORDS"}])

        self.publish()

        edits = FeedbackEdit.objects.filter(submission_id=self.submission.pk)
        self.assertEqual(
            [(e.wording, e.edited) for e in edits],
            [(FeedbackWording.RELEASED, {"text": "TEACHER WORDS"})],
        )

    def test_a_cleared_hold_drops_only_its_copies(self):
        self.add_edit(FeedbackWording.RELEASED)
        self.hand_edit(4)

        self.hand_edit(7)

        edits = FeedbackEdit.objects.filter(submission_id=self.submission.pk)
        self.assertEqual([e.wording for e in edits], [FeedbackWording.RELEASED])

    def test_the_held_ai_regrades_own_edits_carry_over(self):
        self.regrade(3)
        self.add_edit(FeedbackWording.HELD)

        self.hand_edit(4)
        self.publish()

        edits = FeedbackEdit.objects.filter(submission_id=self.submission.pk)
        self.assertEqual(
            [(e.wording, e.edited) for e in edits],
            [(FeedbackWording.RELEASED, {"text": "TEACHER WORDS"})],
        )
