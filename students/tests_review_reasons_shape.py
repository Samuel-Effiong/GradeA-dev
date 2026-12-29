"""
What a teacher is sent in `review_reasons` (owner, 2026-12-13): real reasons
only, each one an object with a `type`, a `message` and a `level`.

When a teacher resolves a review, the resolution ({"resolved", "by", "at"})
is added to the same stored list, and it used to be sent with the reasons.
The submission page reads `type` from every entry, so it broke. The record
stays in the database (grading_eval reads it); it is not sent.

Run with:
    python manage.py test students.tests_review_reasons_shape
"""

import ast
import copy
import importlib
import json
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import status

from ai_processor.extraction_flags import MESSAGES, OFF_TOPIC, flags_from_extraction
from ai_processor.extraction_schemas import (
    FLAG_OFF_TOPIC,
    ILLEGIBLE,
    NOT_FOUND_IN_DOCUMENT,
    REVIEW_REQUIRED_STATUSES,
)
from students.exceptions import SubmissionAnswersUnreadableError
from students.models import StudentSubmission
from students.review_state import (
    AI_REPLY_CORRECTED,
    ALL_LEFT_OUT,
    ANSWER_NOT_FOUND_REASON,
    ANSWERS_UNREADABLE,
    EXTRACTION_FLAG,
    LOW_CONFIDENCE,
    SCORE_MISMATCH,
    teacher_review_reasons,
)
from students.services import REPLY_CORRECTED, _refuse_unreadable_answers
from students.tests_h242_submission_flags import CLEAN, answer
from students.tests_no_grade_tell_before_release import plain
from students.tests_post_grading_submission_lock import VALID_GRADE
from students.tests_review_flags import QUESTION_KIND_REPLIES, Base

#: One stored reason of every type the code files.
REASONS: dict[str, dict[str, Any]] = {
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
    SCORE_MISMATCH: {
        "type": SCORE_MISMATCH,
        "total_score": 18,
        "questions_total": 15,
    },
    LOW_CONFIDENCE: {"type": LOW_CONFIDENCE, "confidence": 62},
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
            self.assertIsInstance(entry.get("message"), str, entry)
            self.assertTrue(entry["message"].strip(), entry)
            self.assertNotIn("None", entry["message"])
            self.assertIn(entry.get("level"), ("assignment", "question"), entry)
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


NOT_FOUND_13 = "Question 13: no answer to this question could be found in the upload."
ILLEGIBLE_13 = (
    "Question 13: part or all of this answer could not be read clearly "
    "from the upload."
)
SOME_UNREADABLE = "Some answers on this paper couldn't be read."
ALL_UNREADABLE = "The answers on this paper couldn't be read."
CORRECTED = "The AI's marking had an error that we corrected. Please check this grade."


class TheSentencesTest(SimpleTestCase):
    """The owner's wording (2026-12-13), added when a reason is sent."""

    def sent(self, **reason):
        [entry] = teacher_review_reasons([reason])
        return entry

    def not_found(self, **extra):
        return self.sent(
            **{
                "type": ANSWER_NOT_FOUND_REASON,
                "question_number": 13,
                "answer_status": NOT_FOUND_IN_DOCUMENT,
                **extra,
            }
        )

    def test_each_sentence_and_level(self):
        cases = [
            (self.not_found(), NOT_FOUND_13, "question"),
            (self.not_found(answer_status=ILLEGIBLE), ILLEGIBLE_13, "question"),
            (
                self.sent(type=ANSWERS_UNREADABLE, left_out=2),
                SOME_UNREADABLE,
                "question",
            ),
            (
                self.sent(type=ANSWERS_UNREADABLE, left_out=ALL_LEFT_OUT),
                ALL_UNREADABLE,
                "assignment",
            ),
            (self.sent(type=AI_REPLY_CORRECTED), CORRECTED, "assignment"),
        ]
        for entry, message, level in cases:
            with self.subTest(message):
                self.assertEqual((entry["message"], entry["level"]), (message, level))

    def test_every_status_that_is_filed_has_its_own_sentence(self):
        self.assertEqual(
            set(REVIEW_REQUIRED_STATUSES), {ILLEGIBLE, NOT_FOUND_IN_DOCUMENT}
        )

    def test_a_stored_message_wins_unless_it_is_empty(self):
        self.assertEqual(self.not_found(message="Stored.")["message"], "Stored.")
        for empty in (None, "", "  "):
            with self.subTest(empty=empty):
                self.assertEqual(self.not_found(message=empty)["message"], NOT_FOUND_13)

    def test_a_missing_question_number_is_never_printed(self):
        for answer_status, sentence in (
            (NOT_FOUND_IN_DOCUMENT, NOT_FOUND_13),
            (ILLEGIBLE, ILLEGIBLE_13),
        ):
            bare = sentence.removeprefix("Question 13: ")
            bare = bare[0].upper() + bare[1:]
            for number in (None, "", " "):
                with self.subTest(answer_status, number=number):
                    entry = self.not_found(
                        answer_status=answer_status, question_number=number
                    )
                    self.assertEqual(entry["message"], bare)

    def test_an_upload_flag_stored_or_made_without_a_number(self):
        stored = self.sent(
            type=EXTRACTION_FLAG,
            kind=OFF_TOPIC,
            question_number=None,
            message=MESSAGES[OFF_TOPIC].format(n=None),
        )
        made = flags_from_extraction(
            {"answers": [answer(None, html="x", flag=FLAG_OFF_TOPIC)]}
        )
        for entry in (stored, *made):
            self.assertEqual(
                entry["message"],
                "The answer does not appear to be about this question.",
            )

    def test_a_type_the_code_does_not_know_is_sent_as_it_is(self):
        for reason in (
            {"type": "something_old", "note": "x"},
            {"type": EXTRACTION_FLAG, "kind": "SOMETHING_OLD"},
        ):
            with self.subTest(reason=reason):
                self.assertEqual(teacher_review_reasons([reason]), [reason])


class EveryTypeTheCodeFilesTest(ShapeTestCase):
    """Reads the code for the reasons it files, so a new type added without
    a sentence and a level fails here."""

    APPS = ("ai_processor", "assignments", "classrooms", "dashboard", "students")

    #: Where reasons are made: read whole, helpers included.
    FILING = ("students.services", "students.score_mismatch")

    def functions(self):
        for app in self.APPS:
            for path in sorted((Path(settings.BASE_DIR) / app).rglob("*.py")):
                if "test" in path.name or {"migrations", "tests"} & set(path.parts):
                    continue
                source = path.read_text()
                parts = path.relative_to(settings.BASE_DIR).with_suffix("").parts
                name = ".".join(parts)
                if "review_reasons" not in source and name not in self.FILING:
                    continue
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, ast.FunctionDef) and (
                        name in self.FILING or "review_reasons" in ast.unparse(node)
                    ):
                        yield name, node

    def filed_types(self):
        found = set()
        for module, function in self.functions():
            for node in ast.walk(function):
                if not isinstance(node, ast.Dict):
                    continue
                for key, value in zip(node.keys, node.values, strict=True):
                    if not (isinstance(key, ast.Constant) and key.value == "type"):
                        continue
                    if isinstance(value, ast.Constant):
                        kind = value.value
                    else:
                        assert isinstance(value, ast.Name), ast.unparse(node)
                        kind = getattr(importlib.import_module(module), value.id)
                    if kind != "text":  # a prompt's part, not a reason
                        found.add(kind)
        return found

    def test_each_has_a_sentence_and_a_level(self):
        filed = self.filed_types()
        # The scan finds them; REASONS above has an example of each.
        self.assertEqual(filed, set(REASONS))
        for kind in filed:
            with self.subTest(kind):
                example = {k: v for k, v in REASONS[kind].items() if k != "message"}
                self.assert_shape(teacher_review_reasons([example]), [kind])

    def test_each_kind_of_upload_flag(self):
        for kind in MESSAGES:
            with self.subTest(kind):
                self.assert_shape(
                    teacher_review_reasons([{"type": EXTRACTION_FLAG, "kind": kind}]),
                    [EXTRACTION_FLAG],
                )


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

    def score_mismatch(self):
        return self.graded(
            question_evaluations=[
                {"question_number": 1, "score_awarded": 4, "max_points": 5},
                {"question_number": 2, "score_awarded": 2, "max_points": 5},
            ]
        )

    def low_confidence(self):
        # Epic I-2 push 2 (BE-I-08): the AI's own confidence below 80.
        return self.graded(grading_confidence=62)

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

    def override(self, submission, score=7):
        return self.call(
            "patch", "student-submission-update-grade", submission, {"score": score}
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
            if kind == "score_mismatch":
                # A total that still differs stays in the queue (owner,
                # 2026-12-15): made the questions' sum (4 + 2), nothing is
                # left to send, and the record is kept.
                reply = self.override(submission, 6)
                for route, sent in {"reply": reply, **self.read(submission)}.items():
                    with self.subTest(kind, route=route):
                        self.assertIs(sent["needs_review"], False)
                        self.assertIsNone(sent["review_reasons"])
                submission.refresh_from_db()
                self.assertEqual(
                    [r.get("type") or r["resolved"] for r in submission.review_reasons],
                    [kind, "overridden"],
                )
                continue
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

    def test_a_held_regrade_has_the_same_shape(self):
        for kind in (
            ANSWER_NOT_FOUND_REASON,
            ANSWERS_UNREADABLE,
            AI_REPLY_CORRECTED,
            EXTRACTION_FLAG,
        ):
            with self.subTest(kind):
                submission = getattr(self, kind)()
                StudentSubmission.objects.filter(pk=submission.pk).update(
                    is_published=True,
                    pending_result={
                        "score": 3,
                        "review_reasons": submission.review_reasons,
                    },
                )
                cache.clear()
                held = self.read(submission)["detail"]["pending_result"]
                self.assertEqual(held["score"], 3)
                self.assert_shape(held["review_reasons"], [kind])
                submission.refresh_from_db()
                # Stored as grading wrote it: no level was added.
                self.assertNotIn(
                    "level", submission.pending_result["review_reasons"][0]
                )
                # The student is sent neither list.
                self.client.force_authenticate(user=submission.student)
                page = self.client.get(
                    reverse("student-submission-detail", kwargs={"pk": submission.pk})
                )
                self.assertEqual(page.status_code, status.HTTP_200_OK)
                data = plain(page.data)
                self.assertIsNone(data.get("review_reasons"))
                self.assertIsNone(data.get("pending_result"))
                for sentence in (SOME_UNREADABLE, CORRECTED):
                    self.assertNotIn(sentence, json.dumps(data))
                rows = self.client.get(reverse("student-submission-list"))
                rows = plain(rows.data)
                for row in rows["results"] if isinstance(rows, dict) else rows:
                    self.assertIsNone(row["review_reasons"])

    def test_no_held_regrade_is_null(self):
        submission = self.answer_not_found()
        self.assertIsNone(self.read(submission)["detail"]["pending_result"])
