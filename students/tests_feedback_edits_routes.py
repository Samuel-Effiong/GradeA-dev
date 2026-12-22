"""Epic E3: the feedback-edits routes (PLAN §4.4-4.6, §7).

GET / PATCH /submissions/{id}/feedback-edits and POST .../revert; the
refresh-feedback confirmation (FEEDBACK_HAS_EDITS); zero credit (QA-B-02);
labels (QA-ACC-13); access (owner Q10); W1-W9 word for word.
"""

from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from audit.models import AuditEvent
from billing.models import CreditBucket, CreditLedger, CreditUsageLog
from classrooms.models import School, Session, SessionOwnerType
from classrooms.tests_final_grade_zero_score import make_user
from students import feedback_edit_wording as wording
from students.feedback_edits import sections_of, words_of
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    FeedbackEdit,
    FeedbackWording,
    StudentSubmission,
)
from students.tests_feedback_edits_core import AI, EditsBase, words
from users.models import UserTypes

UNICODE = "  Spacing kept,\n$x^2 + y_1$ – “quotes” é 你好  "


@override_settings(FEEDBACK_EDITS_ENABLED=True)
class RoutesBase(EditsBase):
    def url(self, revert=False):
        name = "student-submission-feedback-edits" + ("-revert" if revert else "")
        return reverse(name, kwargs={"pk": self.submission.pk})

    def read(self, user=None):
        self.client.force_authenticate(user or self.teacher)
        return self.client.get(self.url())

    def tag(self):
        response = self.read()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response["ETag"]

    def save(self, edits, tag=None, user=None):
        tag = self.tag() if tag is None else tag
        self.client.force_authenticate(user or self.teacher)
        headers = {"HTTP_IF_MATCH": tag} if tag else {}
        return self.client.patch(self.url(), {"edits": edits}, format="json", **headers)

    def revert(self, body, tag=None):
        tag = self.tag() if tag is None else tag
        self.client.force_authenticate(self.teacher)
        return self.client.post(
            self.url(revert=True), body, format="json", HTTP_IF_MATCH=tag
        )

    def section(self, response, name):
        return next(s for s in response.data["sections"] if s["section"] == name)

    def message(self, response):
        return str(response.data)


class ReadAndSave(RoutesBase):
    def test_the_read_lists_every_section_with_the_ai_words(self):
        response = self.read()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["wording"], "released")
        self.assertTrue(response.data["can_edit"])
        names = [s["section"] for s in response.data["sections"]]
        self.assertEqual(names, list(self.sections()))
        q1 = self.section(response, "question:1:strengths")
        self.assertEqual(q1["kind"], "lines")
        self.assertEqual(q1["original"], [f"{AI} q1 strength"])
        self.assertFalse(q1["edited"])
        self.assertNotIn("edited_by", q1)

    def test_a_save_shows_the_edit_to_the_student_and_keeps_the_original(self):
        response = self.save(
            [
                {"section": "question:1:feedback_for_student", "text": "Well done."},
                {"section": "question:1:strengths", "lines": ["One.", "Two."]},
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        shown = self.section(response, "question:1:feedback_for_student")
        self.assertEqual(shown["shown"], "Well done.")
        self.assertEqual(shown["original"], f"{AI} q1 feedback")
        self.assertTrue(shown["edited"])
        body = self.everything_the_student_receives()
        self.assertIn("Well done.", body)
        self.assertNotIn(f"{AI} q1 feedback", body)
        # The AI's own words are kept as they were.
        self.assertIn(f"{AI} q1 feedback", self.row().formatted_grade)

    def test_a_second_save_overwrites_the_first_and_keeps_no_earlier_version(self):
        self.save([{"section": "overall:performance_narrative", "text": "First."}])
        self.save([{"section": "overall:performance_narrative", "text": "Second."}])

        rows = FeedbackEdit.objects.filter(submission_id=self.submission.pk)
        self.assertEqual(list(rows.values_list("edited", flat=True)), ["Second."])
        self.assertNotIn("First.", str(list(rows.values())))

    def test_saving_the_ai_words_removes_the_edit(self):
        self.save([{"section": "overall:performance_narrative", "text": "Mine."}])

        response = self.save(
            [
                {
                    "section": "overall:performance_narrative",
                    "text": f"{AI} overall narrative",
                }
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(FeedbackEdit.objects.exists())

    def test_the_edit_is_labelled(self):
        """QA-ACC-13: each label is attached and queryable."""
        row = self.row()
        self.save([{"section": "question:1:narrative", "text": "Labelled."}])

        edit = FeedbackEdit.objects.get(
            assignment_id=self.assignment.pk,
            question_number="1",
            level_achieved="good",
            strictness=row.grading_strictness,
            grading_prompt_version=row.grading_prompt_version,
        )
        self.assertEqual(edit.original, f"{AI} q1 narrative")
        self.assertEqual(edit.edited_by, self.teacher)
        self.assertEqual(edit.formatter_prompt_version, "unknown")

    def test_an_edit_is_not_a_regrade(self):
        """Edits never set regraded_at or was_regraded: that would mark the
        summaries stale and start a paid refresh (PLAN §4.2)."""
        before = self.row()

        self.save([{"section": "question:1:narrative", "text": "Not a regrade."}])

        after = self.row()
        self.assertEqual(after.regraded_at, before.regraded_at)
        self.assertEqual(after.was_regraded, before.was_regraded)
        self.assertEqual(after.score, before.score)

    def test_the_teachers_detail_says_whether_the_feedback_is_edited(self):
        self.assertFalse(self.teacher_reads()["feedback_edited"])

        self.save([{"section": "question:1:narrative", "text": "Edited."}])

        detail = self.teacher_reads()
        self.assertTrue(detail["feedback_edited"])
        # The teacher reads the words as the student is shown them.
        self.assertIn("Edited.", str(detail["formatted_grade"]))

    def test_the_audit_event_holds_no_text(self):
        self.save([{"section": "question:1:narrative", "text": "Secret words."}])

        event = AuditEvent.objects.get(
            action="FEEDBACK_EDIT", target_id=self.submission.pk
        )
        self.assertEqual(event.metadata["changed_fields"], ["question:1:narrative"])
        self.assertEqual(event.metadata["count"], 1)
        self.assertNotIn("Secret", str(event.metadata))
        self.assertEqual(event.retention_class, "STUDENT_RECORD")


class ZeroCredit(RoutesBase):
    def test_editing_spends_nothing_and_works_with_no_balance(self):
        """QA-B-02."""
        CreditBucket.objects.filter(wallet__user=self.teacher).update(
            used_credits=100_000
        )
        before = (CreditLedger.objects.count(), CreditUsageLog.objects.count())

        response = self.save([{"section": "question:1:narrative", "text": "Free."}])

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            (CreditLedger.objects.count(), CreditUsageLog.objects.count()), before
        )


class Revert(RoutesBase):
    def test_revert_restores_the_exact_ai_words(self):
        """Spacing, math and Unicode come back exactly: nothing was ever
        written over them."""
        row = self.row()
        stored = words(AI, self.numbers)
        stored["question_by_question_breakdown"][0]["narrative"] = UNICODE
        row.formatted_grade = str(stored)
        row.save(update_fields=["formatted_grade"])
        self.save([{"section": "question:1:narrative", "text": "Replaced."}])

        response = self.revert({"sections": ["question:1:narrative"]})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.section(response, "question:1:narrative")["shown"], UNICODE
        )
        self.assertFalse(FeedbackEdit.objects.exists())
        self.assertIn(
            UNICODE,
            words_of(self.row().formatted_grade)["question_by_question_breakdown"][0][
                "narrative"
            ],
        )
        self.assertTrue(
            AuditEvent.objects.filter(
                action="FEEDBACK_REVERT", target_id=self.submission.pk
            ).exists()
        )

    def test_revert_all(self):
        self.save(
            [
                {"section": "question:1:narrative", "text": "A."},
                {"section": "question:2:narrative", "text": "B."},
            ]
        )

        self.revert({"all": True})

        self.assertFalse(FeedbackEdit.objects.exists())

    def test_reverting_a_section_with_no_edit_is_not_an_error(self):
        response = self.revert({"sections": ["question:1:narrative"]})

        self.assertEqual(response.status_code, status.HTTP_200_OK)


class Versions(RoutesBase):
    def test_no_if_match_is_428_with_w5(self):
        response = self.save([{"section": "question:1:narrative", "text": "x"}], tag="")

        self.assertEqual(response.status_code, 428)
        self.assertIn(wording.VERSION_REQUIRED, self.message(response))
        self.assertFalse(FeedbackEdit.objects.exists())

    def test_the_same_teacher_saving_from_two_tabs_gets_412_with_w4(self):
        first_tab = self.tag()
        second_tab = self.tag()
        self.save([{"section": "question:1:narrative", "text": "Tab 1."}], first_tab)

        response = self.save(
            [{"section": "question:1:narrative", "text": "Tab 2."}], second_tab
        )

        self.assertEqual(response.status_code, 412)
        self.assertIn(wording.EDIT_CONFLICT, self.message(response))
        self.assertEqual(FeedbackEdit.objects.get().edited, "Tab 1.")

    def test_new_ai_words_change_the_version(self):
        tag = self.tag()
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            formatted_grade=str(words("NEW", self.numbers))
        )

        response = self.save([{"section": "question:1:narrative", "text": "x"}], tag)

        self.assertEqual(response.status_code, 412)


class Refusals(RoutesBase):
    def test_not_graded_is_400_with_w1(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(feedback=None)

        response = self.read()

        self.assertEqual(response.status_code, 400)
        self.assertIn(wording.NOT_GRADED, self.message(response))

    def test_no_readable_words_is_409_with_w2(self):
        StudentSubmission.objects.filter(pk=self.submission.pk).update(
            formatted_grade=None
        )

        response = self.read()

        self.assertEqual(response.status_code, 409)
        self.assertIn(wording.NOT_READY, self.message(response))

    def test_while_new_feedback_is_written_edits_are_refused_with_w3(self):
        tag = self.tag()
        BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            submission_id=self.submission.pk,
            task_type=BackgroundTaskType.FORMATTED_GRADE,
            status=BackgroundTaskStatus.PENDING,
        )

        self.assertFalse(self.read().data["can_edit"])
        response = self.save([{"section": "question:1:narrative", "text": "x"}], tag)

        self.assertEqual(response.status_code, 409)
        self.assertIn(wording.BEING_REWRITTEN, self.message(response))

    def test_an_unknown_section_is_400_with_w6(self):
        for section in ("overall:score_statement", "question:9:narrative", "x"):
            with self.subTest(section):
                response = self.save([{"section": section, "text": "x"}])

                self.assertEqual(response.status_code, 400)
                self.assertIn(wording.SECTION_NOT_EDITABLE, self.message(response))

    def test_text_over_5000_characters_is_400_with_w7(self):
        response = self.save([{"section": "question:1:narrative", "text": "x" * 5001}])

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "This text is too long. Keep it under 5,000 characters.",
            self.message(response),
        )
        ok = self.save([{"section": "question:1:narrative", "text": "x" * 5000}])
        self.assertEqual(ok.status_code, 200)

    def test_more_than_20_lines_is_400_with_w8(self):
        response = self.save([{"section": "question:1:strengths", "lines": ["a"] * 21}])

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "This list is too long. Keep it to 20 lines or fewer.",
            self.message(response),
        )

    def test_a_line_over_1000_characters_is_400_with_w7(self):
        response = self.save(
            [{"section": "question:1:strengths", "lines": ["x" * 1001]}]
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Keep it under 1,000 characters.", self.message(response))

    def test_one_refused_part_saves_nothing(self):
        """All or nothing."""
        response = self.save(
            [
                {"section": "question:1:narrative", "text": "Fine."},
                {"section": "question:1:strengths", "lines": ["x"] * 21},
            ]
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(FeedbackEdit.objects.exists())

    @override_settings(FEEDBACK_EDITS_ENABLED=False)
    def test_switched_off_the_routes_are_unknown_and_edits_still_show(self):
        self.edit("question:1:feedback_for_student", "Still shown.")

        self.assertEqual(self.read().status_code, 404)
        self.assertIn("Still shown.", self.everything_the_student_receives())


class Access(RoutesBase):
    def test_another_teacher_gets_404(self):
        other = make_user("e3-other@x.test", UserTypes.TEACHER)

        self.assertEqual(self.read(other).status_code, 404)

    def test_a_student_is_refused(self):
        self.assertEqual(self.read(self.student).status_code, 403)

    def test_a_school_admin_is_refused(self):
        admin = make_user("e3-admin@x.test", UserTypes.SCHOOL_ADMIN)

        self.assertEqual(self.read(admin).status_code, 403)

    def test_a_teacher_who_has_left_the_school_gets_404(self):
        """A school session course is reachable only while the teacher is in
        that school (owner Q10: the course's teacher, as for scores)."""
        school = School.objects.create(name="E3 School")
        Session.objects.filter(courses=self.course).update(
            owner_type=SessionOwnerType.SCHOOL, school=school
        )

        self.assertEqual(self.read().status_code, 404)


class HeldWords(RoutesBase):
    def test_while_a_regrade_waits_the_teacher_edits_the_held_words(self):
        self.edit("question:1:feedback_for_student", "Released edit.")
        self.hold_words()

        response = self.read()
        self.assertEqual(response.data["wording"], "held")
        self.assertEqual(
            self.section(response, "question:1:feedback_for_student")["original"],
            "HELD-AI q1 feedback",
        )
        saved = self.save(
            [{"section": "question:1:feedback_for_student", "text": "Held edit."}]
        )

        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(
            FeedbackEdit.objects.get(wording=FeedbackWording.HELD).edited, "Held edit."
        )
        body = self.everything_the_student_receives()
        self.assertIn("Released edit.", body)
        self.assertNotIn("Held edit.", body)


class RefreshNeedsConfirmation(RoutesBase):
    def refresh(self, body=None):
        self.client.force_authenticate(self.teacher)
        with patch("students.views.formatted_grade_async") as task:
            task.delay.return_value.id = "e3-refresh"
            return self.client.post(
                reverse(
                    "student-submission-refresh-feedback",
                    kwargs={"pk": self.submission.pk},
                ),
                body or {},
                format="json",
            )

    def test_edited_feedback_is_refused_without_confirmation_with_w9(self):
        self.edit("question:1:narrative")

        response = self.refresh()

        self.assertEqual(response.status_code, 409)
        self.assertIn(wording.HAS_EDITS, self.message(response))
        self.assertEqual(FeedbackEdit.objects.count(), 1)

    def test_with_confirmation_it_starts_and_the_edits_stay_until_new_words(self):
        self.edit("question:1:narrative")

        response = self.refresh({"replace_edits": True})

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(FeedbackEdit.objects.count(), 1)

    def test_feedback_with_no_edit_needs_no_confirmation(self):
        self.assertEqual(self.refresh().status_code, 202)

    @override_settings(FEEDBACK_EDITS_ENABLED=False)
    def test_the_check_holds_with_the_switch_off(self):
        self.edit("question:1:narrative")

        self.assertEqual(self.refresh().status_code, 409)


class TheSectionsAreTheOwnersList(RoutesBase):
    def test_q2_a_every_part_written_to_the_student_and_nothing_else(self):
        self.assertEqual(
            set(sections_of(words_of(self.row().formatted_grade))),
            {
                "overall:performance_narrative",
                "overall:grade_tier_context",
                *(
                    f"question:{n}:{name}"
                    for n in self.numbers
                    for name in (
                        "narrative",
                        "feedback_for_student",
                        "strengths",
                        "areas_for_improvement",
                    )
                ),
                "general:strengths",
                "general:areas_for_improvement",
                "recommendations:for_student",
            },
        )
