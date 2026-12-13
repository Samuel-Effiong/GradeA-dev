"""
What a teacher is sent in `review_reasons` (owner, 2026-12-13): real reasons
only, each one an object with a `type`.

When a teacher resolves a review, the resolution ({"resolved", "by", "at"})
is added to the same stored list, and it used to be sent with the reasons.
The submission page reads `type` from every entry, so it broke. The record
stays in the database (grading_eval reads it); it is not sent.

Run with:
    python manage.py test students.tests_review_reasons_shape
"""

import copy
import json
from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import status

from ai_processor.extraction_flags import OFF_TOPIC
from ai_processor.extraction_schemas import NOT_FOUND_IN_DOCUMENT
from students.exceptions import SubmissionAnswersUnreadableError
from students.models import StudentSubmission
from students.review_state import (
    AI_REPLY_CORRECTED,
    ALL_LEFT_OUT,
    ANSWER_NOT_FOUND_REASON,
    ANSWERS_UNREADABLE,
    EXTRACTION_FLAG,
    teacher_review_reasons,
)
from students.services import REPLY_CORRECTED, _refuse_unreadable_answers
from students.tests_h242_submission_flags import CLEAN, answer
from students.tests_no_grade_tell_before_release import plain
from students.tests_post_grading_submission_lock import VALID_GRADE
from students.tests_review_flags import QUESTION_KIND_REPLIES, Base

#: One stored reason of every type the code files.
REASONS = {
    EXTRACTION_FLAG: {
        "type": EXTRACTION_FLAG,
        "kind": OFF_TOPIC,
        "question_number": 2,
        "message": "m",
        "detail": "",
    },
    ANSWER_NOT_FOUND_REASON: {
        "type": ANSWER_NOT_FOUND_REASON,
        "question_number": 2,
        "answer_status": NOT_FOUND_IN_DOCUMENT,
        "score_awarded": 0,
        "max_points": 5,
    },
    ANSWERS_UNREADABLE: {"type": ANSWERS_UNREADABLE, "left_out": ALL_LEFT_OUT},
    AI_REPLY_CORRECTED: {
        "type": AI_REPLY_CORRECTED,
        "repeated_questions": [1],
        "repeated_dropped": 1,
        "unmatched_dropped": 0,
    },
}
CONFIRMED = {"resolved": "confirmed", "by": "t", "at": "2026-12-13T09:00:00+00:00"}
OVERRIDDEN = {"resolved": "overridden", "by": "t", "at": "2026-12-13T10:00:00+00:00"}


class ShapeTestCase(SimpleTestCase):
    def assert_shape(self, sent, types):
        """Every entry is an object with a non-empty `type`, and the types
        are exactly these (None: nothing to send)."""
        if not types:
            self.assertIsNone(sent)
            return
        self.assertIsInstance(sent, list)
        for entry in sent:
            self.assertIsInstance(entry, dict)
            self.assertIsInstance(entry.get("type"), str, entry)
            self.assertTrue(entry["type"], entry)
            self.assertNotIn("resolved", entry)
        self.assertEqual([entry["type"] for entry in sent], types)


class EveryEntryHasATypeTest(ShapeTestCase):
    def test_each_reason_with_and_without_resolutions(self):
        resolutions = ([], [CONFIRMED], [OVERRIDDEN], [CONFIRMED, OVERRIDDEN])
        for kind, reason in REASONS.items():
            for resolved in resolutions:
                with self.subTest(kind, resolved=len(resolved)):
                    stored = [reason, *resolved]
                    before = copy.deepcopy(stored)
                    self.assert_shape(teacher_review_reasons(stored), [kind])
                    self.assertEqual(stored, before)

    def test_every_reason_together_with_resolutions_between_them(self):
        stored = []
        for reason in REASONS.values():
            stored += [reason, CONFIRMED]
        self.assert_shape(teacher_review_reasons(stored), list(REASONS))

    def test_a_new_kind_of_record_without_a_type_is_not_sent(self):
        for record in ({"reopened": "x"}, {"type": None}, {"type": ""}, "text", None):
            with self.subTest(record=record):
                stored = [REASONS[ANSWER_NOT_FOUND_REASON], record]
                self.assert_shape(
                    teacher_review_reasons(stored), [ANSWER_NOT_FOUND_REASON]
                )

    def test_nothing_left_is_null(self):
        for stored in (None, [], [CONFIRMED], [CONFIRMED, OVERRIDDEN]):
            with self.subTest(stored=stored):
                self.assertIsNone(teacher_review_reasons(stored))


class ThroughTheRoutesTest(ShapeTestCase, Base):
    """Each reason as the code itself files it, then resolved by a teacher
    through the real routes."""

    tag = "rr-shape"

    # -- the papers, each flagged by the production code ------------------

    def graded(self, reply=CLEAN, answers=None, **grading):
        submission = self.upload(reply)
        if answers is not None:
            submission.answers = answers
        return self.grade(submission, {**copy.deepcopy(VALID_GRADE), **grading})

    def answer_not_found(self):
        return self.graded(
            answers_not_found=[
                {
                    "question_number": 2,
                    "answer_status": NOT_FOUND_IN_DOCUMENT,
                    "score_awarded": 0,
                    "max_points": 5,
                }
            ]
        )

    def extraction_flag(self):
        return self.graded(
            dict(CLEAN, answers=[answer(1, html="4"), QUESTION_KIND_REPLIES[OFF_TOPIC]])
        )

    def answers_unreadable(self):
        return self.graded(answers=[answer(1, html="4"), "not an answer"])

    def ai_reply_corrected(self):
        return self.graded(
            score_calculation_verification={
                "verification_status": REPLY_CORRECTED,
                "repeated_evaluations_dropped": [{"question_number": 1, "dropped": 1}],
                "unmatched_evaluations_dropped": 0,
            }
        )

    def papers(self):
        for kind in REASONS:
            submission = getattr(self, kind)()
            self.assertTrue(submission.needs_review, kind)
            self.assertEqual([r["type"] for r in submission.review_reasons], [kind])
            yield kind, submission

    # -- the teacher's routes ---------------------------------------------

    def call(self, method, name, submission, data=None):
        self.client.force_authenticate(user=self.teacher)
        with (
            patch("students.views.notify_student_of_graded_submission"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = getattr(self.client, method)(
                reverse(name, kwargs={"pk": submission.pk}), data, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return plain(response.data)

    def override(self, submission):
        return self.call(
            "patch", "student-submission-update-grade", submission, {"score": 7}
        )

    def confirm(self, submission):
        return self.call("post", "student-submission-mark-reviewed", submission)

    def publish(self, submission):
        return self.call("post", "student-submission-publish-grade", submission)

    def read(self, submission):
        """The detail and the list as a teacher's browser asks for them:
        through the cache, not around it."""
        self.client.force_authenticate(user=self.teacher)
        detail = self.client.get(
            reverse("student-submission-detail", kwargs={"pk": submission.pk})
        )
        rows = self.client.get(
            reverse("student-submission-list"), {"assignment": self.assignment.pk}
        )
        for response in (detail, rows):
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        page = plain(rows.data)
        page = page["results"] if isinstance(page, dict) else page
        [row] = [r for r in page if str(r["id"]) == str(submission.pk)]
        return {"detail": plain(detail.data), "list": row}

    def assert_resolved(self, kind, submission, reply, resolved):
        for route, sent in {"reply": reply, **self.read(submission)}.items():
            with self.subTest(kind, route=route, resolved=resolved):
                self.assertIs(sent["needs_review"], False)
                self.assert_shape(sent["review_reasons"], [kind])
        # The record itself is still saved, after the reason it resolves.
        submission.refresh_from_db()
        reason, *records = submission.review_reasons
        self.assertEqual(reason["type"], kind)
        self.assertEqual([r["resolved"] for r in records], resolved)
        for record in records:
            self.assertEqual(record["by"], str(self.teacher.id))
            self.assertTrue(record["at"])

    def test_before_a_resolution(self):
        for kind, submission in self.papers():
            for route, sent in self.read(submission).items():
                with self.subTest(kind, route=route):
                    self.assertIs(sent["needs_review"], True)
                    self.assert_shape(sent["review_reasons"], [kind])

    def test_update_grade(self):
        for kind, submission in self.papers():
            self.read(submission)  # cached before the change
            reply = self.override(submission)
            self.assert_resolved(kind, submission, reply, ["overridden"])

    def test_mark_reviewed(self):
        for kind, submission in self.papers():
            self.read(submission)
            reply = self.confirm(submission)
            self.assert_resolved(kind, submission, reply, ["confirmed"])

    def test_publish_after_a_resolution(self):
        submission = self.answer_not_found()
        self.confirm(submission)
        reply = self.publish(submission)
        self.assert_resolved(ANSWER_NOT_FOUND_REASON, submission, reply, ["confirmed"])

    def test_a_paper_resolved_more_than_once(self):
        # A resolved paper whose answers then cannot be read is flagged
        # again, and the earlier resolution is kept.
        submission = self.answer_not_found()
        self.confirm(submission)
        with self.assertRaises(SubmissionAnswersUnreadableError):
            _refuse_unreadable_answers(submission)
        reply = self.override(submission)

        types = [ANSWER_NOT_FOUND_REASON, ANSWERS_UNREADABLE]
        for route, sent in {"reply": reply, **self.read(submission)}.items():
            with self.subTest(route=route):
                self.assert_shape(sent["review_reasons"], types)
        submission.refresh_from_db()
        self.assertEqual(
            [r.get("type") or r["resolved"] for r in submission.review_reasons],
            [ANSWER_NOT_FOUND_REASON, "confirmed", ANSWERS_UNREADABLE, "overridden"],
        )

    def test_a_row_already_holding_a_resolution_is_right_on_the_next_read(self):
        submission = self.answer_not_found()
        StudentSubmission.objects.filter(pk=submission.pk).update(
            needs_review=False,
            review_reasons=[REASONS[ANSWER_NOT_FOUND_REASON], OVERRIDDEN],
        )
        cache.clear()
        for route, sent in self.read(submission).items():
            with self.subTest(route=route):
                self.assert_shape(sent["review_reasons"], [ANSWER_NOT_FOUND_REASON])

    def test_the_records_are_still_read_by_the_grading_evaluation(self):
        for resolve in (self.confirm, self.override):
            submission = self.graded(
                answers_not_found=[
                    {"question_number": 2, "answer_status": NOT_FOUND_IN_DOCUMENT}
                ],
                second_opinion={
                    "model": "second-model",
                    "selected": {"1": ["high_stakes"]},
                    "agreements": [1],
                    "disagreements": [],
                },
            )
            resolve(submission)
            self.read(submission)
        out = StringIO()
        call_command("grading_eval", "--days", "365", "--json", stdout=out)
        alignment = json.loads(out.getvalue())["teacher_alignment"]
        self.assertEqual(alignment["confirmed_a_vindicated"], 1)
        self.assertEqual(alignment["overridden"], 1)
