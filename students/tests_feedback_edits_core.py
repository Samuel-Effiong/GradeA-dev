"""Epic E3, the risky logic (PLAN §7; docs/evidence/epic-e3/PLAN.md).

1. The overlay on BOTH stored copies a student receives (QA-E-06): no
   student surface, nor the export, carries an AI original the teacher
   replaced. An edited question's AI explanation and weaknesses go too
   (owner Q5 A).
2. New AI words delete the edits of the old ones, in the same transaction
   as the write (owner Q6): a re-grade, a refresh, a newer held result.
3. A held re-grade's approval (publish; a hand score change waits for it,
   owner 2026-12-23) deletes the released edits and makes the held edits
   the paper's (owner Q6, Q7).
4. The safety net: an edit is shown only while its original is the stored
   AI text.
"""

import io
import json
import zipfile
from unittest.mock import patch

from django.core.cache import cache
from django.db import DatabaseError
from django.urls import reverse
from rest_framework import status

from audit.models import AuditEvent
from students.data_export import (
    EARLIER_GRADES_EXPORT_NAME,
    EXPORT_NAMES,
    Scope,
    build_export,
)
from students.feedback_edits import (
    sections_of,
    shown_feedback,
    shown_formatted_grade,
    words_of,
)
from students.feedback_projection import read_formatted_grade
from students.models import FeedbackEdit, FeedbackWording, StudentSubmission
from students.question_feedback import with_question_feedback
from students.tests_h279_regrade_pending_approval import HeldBase

AI = "AI-ORIGINAL"
TEACHER = "TEACHER-WORDS"


def words(mark, numbers=(1,)):
    """A formatted grade (the formatter's shape) with `mark` in every
    sentence written to the student."""
    return {
        "overall_performance_summary": {
            "score_statement": "You scored 7 out of 10 points.",
            "performance_narrative": f"{mark} overall narrative",
            "grade_tier_context": f"{mark} grade context",
        },
        "question_by_question_breakdown": [
            {
                "question_number": number,
                "question_text": "Explain photosynthesis.",
                "max_score": 10,
                "score_awarded": 7,
                "narrative": f"{mark} q{number} narrative",
                "feedback_for_student": f"{mark} q{number} feedback",
                "strengths": [f"{mark} q{number} strength"],
                "areas_for_improvement": [f"{mark} q{number} improve"],
            }
            for number in numbers
        ],
        "general_feedback": {
            "strengths": [f"{mark} general strength"],
            "areas_for_improvement": [f"{mark} general improve"],
        },
        "final_recommendations": {
            "for_student": [f"{mark} recommendation"],
            "for_teacher": ["for the teacher"],
        },
    }


def grading(base, mark, numbers=(1,)):
    """The grading result `base` with question evaluations, the analysis
    and the recommendations, `mark` in each sentence."""
    return {
        **base,
        "question_evaluations": [
            {
                "question_number": number,
                "question_text": "Explain photosynthesis.",
                "max_points": 10,
                "score_awarded": 7,
                "level_achieved": "good",
                "strengths": [f"{mark} q{number} eval strength"],
                "weaknesses": [f"{mark} q{number} eval weakness"],
                "improvement_suggestions": [f"{mark} q{number} eval suggestion"],
                "feedback_for_student": f"{mark} q{number} eval feedback",
                "evaluation_rationale": f"{mark} q{number} rationale",
            }
            for number in numbers
        ],
        "overall_performance_analysis": {
            "score_breakdown": "Student scored 7 out of 10 points",
            "strengths_summary": {"overall_strengths": [f"{mark} overall strength"]},
            "areas_for_improvement": {"overall_weaknesses": [f"{mark} overall weak"]},
        },
        "recommendations": {
            "for_student": [f"{mark} eval recommendation"],
            "for_teacher": ["for the teacher"],
        },
    }


class EditsBase(HeldBase):
    """A released paper (HeldBase: graded 7, worded, released) whose two
    stored copies carry AI markers, two questions."""

    numbers = (1, 2)

    def setUp(self):
        super().setUp()
        row = self.row()
        row.feedback = grading(row.feedback or {}, AI, self.numbers)
        row.formatted_grade = str(words(AI, self.numbers))
        row.save(update_fields=["feedback", "formatted_grade"])

    def sections(self, wording=FeedbackWording.RELEASED):
        row = self.row()
        stored = (
            row.formatted_grade
            if wording == FeedbackWording.RELEASED
            else row.pending_result.get("formatted_grade")
        )
        return sections_of(words_of(stored))

    def edit(self, section, value=None, wording=FeedbackWording.RELEASED):
        kind, original = self.sections(wording)[section]
        if value is None:
            value = (
                f"{TEACHER} {section}" if kind == "text" else [f"{TEACHER} {section}"]
            )
        return FeedbackEdit.objects.create(
            submission_id=self.submission.pk,
            wording=wording,
            section=section,
            original=original,
            edited=value,
        )

    def edit_everything(self, wording=FeedbackWording.RELEASED):
        for section in self.sections(wording):
            self.edit(section, wording=wording)

    def edits(self, wording=None):
        rows = FeedbackEdit.objects.filter(submission_id=self.submission.pk)
        if wording is not None:
            rows = rows.filter(wording=wording)
        return rows

    # -- what the student receives ------------------------------------------

    def as_student(self, name, **kwargs):
        cache.clear()
        self.client.force_authenticate(self.student)
        response = self.client.get(reverse(name, **kwargs))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return str(response.data)

    def everything_the_student_receives(self, earlier_grades=True):
        """Every surface of PLAN §2, and the export. Without
        `earlier_grades`, the export's earlier grades (Epic I-2, owner Q5 X:
        replaced grades as the student was shown them) are left out."""
        pk = {"kwargs": {"pk": self.submission.pk}}
        bodies = [
            self.as_student("student-submission-detail", **pk),
            self.as_student("assignment-detail", kwargs={"pk": self.assignment.pk}),
            self.as_student("student-assignments"),
            self.as_student("student-submission-list"),
        ]
        content, _ = build_export(self.student, Scope("all"))
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for name in archive.namelist():
                text = archive.read(name).decode()
                if (
                    not earlier_grades
                    and name == EXPORT_NAMES["students.StudentSubmission"]
                ):
                    rows = json.loads(text)
                    for row in rows:
                        row.pop(EARLIER_GRADES_EXPORT_NAME, None)
                    text = json.dumps(rows)
                bodies.append(text)
        return "\n".join(bodies)

    def hold_words(self, mark="HELD-AI"):
        """A held re-grade with its own words, as its formatting task
        leaves them."""
        self.regrade(3)
        row = self.row()
        row.pending_result = {
            **row.pending_result,
            "formatted_grade": str(words(mark, self.numbers)),
        }
        row.save(update_fields=["pending_result"])


# ---------------------------------------------------------------------------
# 1. The overlay, on both copies
# ---------------------------------------------------------------------------


class TheStudentNeverReceivesAnOriginal(EditsBase):
    def test_the_control_every_surface_carries_the_ai_words(self):
        """Without edits the markers reach the student, so their absence
        below means something."""
        body = self.everything_the_student_receives()

        self.assertIn(AI, body)

    def test_with_every_section_edited_no_original_reaches_the_student(self):
        """QA-E-06: both columns, every surface, the export."""
        self.edit_everything()

        body = self.everything_the_student_receives()

        self.assertNotIn(AI, body)
        self.assertIn(TEACHER, body)

    def test_an_edited_question_hides_its_ai_explanation_and_weaknesses(self):
        """Owner Q5 A: the rest of an edited question's grading result goes;
        an unedited question stays as it was."""
        self.edit("question:1:narrative")

        shown = shown_feedback(self.row())

        q1, q2 = shown["question_evaluations"]
        self.assertEqual(q1["evaluation_rationale"], "")
        self.assertEqual(q1["weaknesses"], [])
        # Its words are the formatted copy's as shown (the same AI words the
        # student reads there), never the grading result's own.
        self.assertNotIn(f"{AI} q1 eval", str(q1))
        self.assertNotIn(f"{AI} q1 rationale", str(q1))
        self.assertEqual(q1["feedback_for_student"], f"{AI} q1 feedback")
        self.assertEqual(q2["evaluation_rationale"], f"{AI} q2 rationale")
        self.assertEqual(q2["weaknesses"], [f"{AI} q2 eval weakness"])

    def test_an_edited_list_rebuilds_the_old_top_level_lists(self):
        """The top-level lists are rebuilt from the per-question ones, so
        they cannot show the original either."""
        self.edit("question:1:strengths", ["better"])

        shown = words_of(shown_formatted_grade(self.row()))

        self.assertIn("Question 1: better", shown["strengths"])
        self.assertNotIn(f"Question 1: {AI} q1 strength", shown["strengths"])

    def test_an_edited_overall_part_empties_the_analysis_text(self):
        self.edit("overall:performance_narrative")

        analysis = shown_feedback(self.row())["overall_performance_analysis"]

        self.assertNotIn(AI, str(analysis))
        self.assertEqual(
            analysis["score_breakdown"], "Student scored 7 out of 10 points"
        )

    def test_a_teachers_general_lines_are_shown_as_written(self):
        """However with_question_feedback tidies the AI's own general block
        (task/general-feedback drops items over fewer than two questions and
        keeps 3), the teacher's lines are never dropped. Simulated here by
        a tidy that empties the block."""
        lines = [f"Teacher line {n}, about no question" for n in range(5)]

        def tidy(formatted):
            tidied = with_question_feedback(formatted)
            tidied["general_feedback"] = {
                "strengths": [],
                "areas_for_improvement": [],
            }
            return tidied

        with patch("students.feedback_edits.with_question_feedback", side_effect=tidy):
            self.edit("general:strengths", lines)
            shown = read_formatted_grade(shown_formatted_grade(self.row()))

        self.assertEqual(shown["general_feedback"]["strengths"], lines)
        self.assertEqual(shown["strengths"][-5:], lines)

    def test_with_no_edit_both_columns_are_shown_exactly_as_stored(self):
        row = self.row()

        self.assertEqual(shown_feedback(row), row.feedback)
        self.assertEqual(shown_formatted_grade(row), row.formatted_grade)

    def test_a_held_edit_is_not_shown_before_approval(self):
        self.hold_words()
        self.edit("question:1:narrative", "held edit", wording=FeedbackWording.HELD)

        self.assertNotIn("held edit", self.everything_the_student_receives())


# ---------------------------------------------------------------------------
# 4. The safety net
# ---------------------------------------------------------------------------


class AnEditMadeOnOtherWordsIsNotShown(EditsBase):
    def test_words_changed_without_deleting_the_edit_show_as_the_ai_wrote_them(self):
        """A raw change in the Django admin: the student reads the new AI
        words, never the edit made on the old ones."""
        self.edit("question:1:feedback_for_student", "edit of the old words")
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            formatted_grade=str(words("NEW-AI", self.numbers))
        )

        body = self.everything_the_student_receives()

        self.assertNotIn("edit of the old words", body)
        self.assertIn("NEW-AI q1 feedback", body)


# ---------------------------------------------------------------------------
# 2. New AI words delete the edits, in the same transaction
# ---------------------------------------------------------------------------


class NewAIWordsReplaceTheEdits(EditsBase):
    def unrelease(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            is_published=False
        )

    def test_a_regrade_of_an_unreleased_paper_deletes_its_edits(self):
        self.unrelease()
        self.edit_everything()

        self.regrade(3)

        self.assertFalse(self.edits().exists())
        event = AuditEvent.objects.get(
            action="FEEDBACK_EDITS_REPLACED", target_id=self.submission.pk
        )
        self.assertEqual(event.metadata["reason"], "regrade")
        self.assertEqual(event.metadata["wording"], "released")

    def test_the_delete_is_in_the_grade_saves_transaction(self):
        """If deleting the edits fails, the new result is not saved either:
        the student never sees an edit on words it was not made for, and no
        edit is lost to a result that was not saved."""
        self.unrelease()
        self.edit("question:1:narrative")
        before = self.row().score

        with (
            patch(
                "students.services.drop_feedback_edits",
                side_effect=DatabaseError("boom"),
            ),
            self.assertRaises(DatabaseError),
        ):
            self.regrade(3)

        self.assertEqual(self.row().score, before)
        self.assertEqual(self.edits().count(), 1)

    def test_a_save_that_fails_keeps_the_edits(self):
        self.unrelease()
        self.edit("question:1:narrative")

        with (
            patch.object(StudentSubmission, "save", side_effect=DatabaseError("boom")),
            self.assertRaises(DatabaseError),
        ):
            self.regrade(3)

        self.assertEqual(self.edits().count(), 1)

    def test_a_held_regrade_keeps_the_released_edits_for_the_student(self):
        self.edit("question:1:feedback_for_student", "the teacher's fix")

        self.regrade(3)

        self.assertEqual(self.edits(FeedbackWording.RELEASED).count(), 1)
        self.assertIn("the teacher's fix", self.everything_the_student_receives())

    def test_a_newer_held_result_deletes_the_held_edits_only(self):
        self.edit("question:1:narrative")
        self.hold_words()
        self.edit("question:1:narrative", "held edit", wording=FeedbackWording.HELD)

        self.regrade(5, mark="second")

        self.assertFalse(self.edits(FeedbackWording.HELD).exists())
        self.assertEqual(self.edits(FeedbackWording.RELEASED).count(), 1)

    def test_new_words_from_the_formatter_delete_the_edits(self):
        """A refresh: the formatting task writes the new words."""
        self.edit_everything()

        self.run_task(self.stamp_now())

        self.assertFalse(self.edits().exists())

    def test_a_superseded_formatter_run_keeps_the_edits(self):
        self.edit("question:1:narrative")

        self.run_task("an older result's stamp")

        self.assertEqual(self.edits().count(), 1)

    def test_a_hand_score_change_with_nothing_held_keeps_the_edits(self):
        """Owner, 2026-12-23: the change waits for Publish with a copy of the
        edits on its (the same) words; Publish makes the copy the paper's."""
        self.edit("question:1:narrative")

        self.hand_edit(9)
        self.assertIn(TEACHER, self.everything_the_student_receives())
        self.publish()

        self.assertEqual(self.edits().count(), 1)
        self.assertIn(TEACHER, self.everything_the_student_receives())


# ---------------------------------------------------------------------------
# 3. Approval hands the held edits over
# ---------------------------------------------------------------------------


class ApprovalHandsOverTheHeldEdits(EditsBase):
    def setUp(self):
        super().setUp()
        self.edit("question:1:feedback_for_student", "edit of the old words")
        self.hold_words()
        self.edit(
            "question:1:feedback_for_student",
            "edit of the held words",
            wording=FeedbackWording.HELD,
        )

    def assert_handed_over(self):
        self.assertFalse(self.edits(FeedbackWording.HELD).exists())
        released = self.edits(FeedbackWording.RELEASED)
        self.assertEqual(
            list(released.values_list("edited", flat=True)),
            ["edit of the held words"],
        )
        body = self.everything_the_student_receives(earlier_grades=False)
        self.assertIn("edit of the held words", body)
        self.assertNotIn("edit of the old words", body)
        self.assertNotIn("HELD-AI q1 feedback", body)
        # Epic I-2 (owner Q5 X): the replaced grade the student was shown,
        # its edit laid over, is in the export's earlier grades; the held
        # words never reached the student and are not there either.
        everything = self.everything_the_student_receives()
        self.assertIn("edit of the old words", everything)
        self.assertNotIn("HELD-AI q1 feedback", everything)
        self.assertTrue(
            AuditEvent.objects.filter(
                action="FEEDBACK_EDITS_REPLACED",
                target_id=self.submission.pk,
                metadata__reason="regrade_approved",
            ).exists()
        )

    def test_before_approval_the_student_sees_the_released_edit(self):
        body = self.everything_the_student_receives()

        self.assertIn("edit of the old words", body)
        self.assertNotIn("edit of the held words", body)

    def test_a_publish_hands_them_over(self):
        self.publish()

        self.assert_handed_over()

    def test_a_hand_score_change_keeps_them_held_until_publish(self):
        """Owner, 2026-12-23: a hand score change of a held re-grade edits it
        and it stays held, its edits with it; its Publish hands them over."""
        self.hand_edit(9)

        self.assertEqual(self.edits(FeedbackWording.HELD).count(), 1)
        self.assertEqual(self.edits(FeedbackWording.RELEASED).count(), 1)
        self.test_before_approval_the_student_sees_the_released_edit()

        self.publish()

        self.assert_handed_over()

    def test_a_refused_hand_score_change_changes_no_edit(self):
        self.client.force_authenticate(self.teacher)
        response = self.client.patch(
            reverse(
                "student-submission-update-grade", kwargs={"pk": self.submission.pk}
            ),
            {"score": "not a number"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.edits(FeedbackWording.HELD).count(), 1)
        self.assertEqual(self.edits(FeedbackWording.RELEASED).count(), 1)
