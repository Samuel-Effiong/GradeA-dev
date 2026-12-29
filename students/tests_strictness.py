"""Epic I-2 push 2: strictness (docs/evidence/epic-i2/PLAN.md §4; owner Q7 A,
2026-12-23): three levels, the most specific setting wins, fixed texts.

What is checked (plan §4.7):
- the order: request, assignment, course, the course teacher's default,
  then Standard, nulls falling through; whose settings for any starter;
- a non-level is a coded 400 on the grade routes and on the settings;
- the five grade routes keep a request level until the run starts
  (the tracked task's meta, the schedule's message);
- the run decides once: the label and the history carry the level, its
  source and its version, and a change during the run changes nothing;
- Standard's prompt is today's, byte for byte; Lenient and Strict add
  their block before the teacher's instructions;
- the same answer at two levels is two saved-answer keys;
- copies carry the level;
- the AI's low confidence is a review reason, read from the raw value.
"""

import inspect
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from django.urls import reverse
from django_celery_beat.models import PeriodicTask
from rest_framework import status

from ai_processor import grading_cache
from ai_processor.services import GRADING_ASSIGNMENT_PROMPT, AIProcessor
from ai_processor.strictness import TEXTS, Resolved, Strictness, block, version
from assignments.copy import content_values
from assignments.models import Assignment
from assignments.tasks import requested_strictness, strictness_meta
from AutoGrader.reason_codes import CodedError
from classrooms.models import Course
from classrooms.tests_final_grade_zero_score import make_user
from students.grading_label import STRICTNESS_LABEL_FIELDS
from students.models import (
    BackgroundProcessingTask,
    GradeHistoryEntry,
    StudentSubmission,
)
from students.review_state import (
    LOW_CONFIDENCE,
    LOW_CONFIDENCE_MESSAGE,
    reported_confidence,
    teacher_review_reasons,
)
from students.strictness import requested_level, resolve
from students.tests_h279_regrade_pending_approval import HeldBase, held_result
from users.models import Settings, UserTypes

LENIENT, STANDARD, STRICT = (level.value for level in Strictness)


class UnreleasedBase(HeldBase):
    """A paper graded 7, not released: an AI grading replaces it."""

    released = False

    def set_levels(self, assignment=None, course=None, teacher=None):
        Assignment.objects.filter(pk=self.assignment.pk).update(strictness=assignment)
        Course.objects.filter(pk=self.course.pk).update(strictness=course)
        Settings.objects.update_or_create(
            user=self.teacher, defaults={"default_strictness": teacher}
        )
        self.assignment.refresh_from_db()

    def grade(self, score=5, meanwhile=None, **engine_kwargs):
        """grade_engine with the AI replaced; returns the run it was given."""
        from students.services import grade_engine

        seen = {}

        def the_ai_call(*args, **kwargs):
            seen["run"] = kwargs.get("run")
            if meanwhile:
                meanwhile()
            return held_result(score)

        with (
            patch("students.services.ai_processor") as ai,
            patch("students.services._formatted_grade_task") as formatter,
            self.captureOnCommitCallbacks(execute=True),
        ):
            ai.extract_grade_with_retry.side_effect = the_ai_call
            formatter.return_value.delay.return_value.id = str(uuid4())
            grade_engine(self.teacher, self.row(), **engine_kwargs)
        return seen["run"]


# ---------------------------------------------------------------------------
# Which level (BE-I-03)
# ---------------------------------------------------------------------------


class TheMostSpecificLevelWins(UnreleasedBase):
    def test_each_source_in_turn(self):
        cases = [
            ((STRICT, LENIENT, LENIENT), LENIENT, (LENIENT, "request")),
            ((STRICT, LENIENT, LENIENT), None, (STRICT, "assignment")),
            ((None, STRICT, LENIENT), None, (STRICT, "course")),
            ((None, None, STRICT), None, (STRICT, "teacher_default")),
            ((None, None, None), None, (STANDARD, "system_default")),
        ]
        for (assignment, course, teacher), requested, expected in cases:
            with self.subTest(set=(assignment, course, teacher), requested=requested):
                self.set_levels(assignment, course, teacher)
                found = resolve(self.assignment, requested)
                self.assertEqual((found.level, found.source), expected)

    def test_the_course_teachers_default_whoever_starts_the_run(self):
        admin = make_user("strict-admin@example.com", UserTypes.SCHOOL_ADMIN)
        Settings.objects.update_or_create(
            user=admin, defaults={"default_strictness": LENIENT}
        )
        self.set_levels(teacher=STRICT)

        found = resolve(self.assignment)

        self.assertEqual((found.level, found.source), (STRICT, "teacher_default"))

    def test_a_request_value_that_is_not_a_level_is_refused(self):
        for value in ("harsh", "STRICT", 3, ["strict"]):
            with self.subTest(value=value):
                with self.assertRaises(CodedError) as caught:
                    requested_level({"strictness": value})
                self.assertEqual(caught.exception.reason_code, "INVALID_STRICTNESS")
        self.assertIsNone(requested_level({}))
        self.assertIsNone(requested_level({"strictness": None}))
        self.assertEqual(requested_level({"strictness": STRICT}), STRICT)


# ---------------------------------------------------------------------------
# The run: decided once, labelled, copied into the history
# ---------------------------------------------------------------------------


class TheRunDecidesOnce(UnreleasedBase):
    def test_the_label_carries_the_level_its_source_and_version(self):
        self.set_levels(assignment=STRICT)

        run = self.grade()

        row = self.row()
        self.assertEqual(run.strictness, Resolved(STRICT, "assignment"))
        self.assertEqual(row.grading_strictness, STRICT)
        self.assertEqual(row.grading_strictness_source, "assignment")
        self.assertEqual(row.grading_strictness_version, version(STRICT))

    def test_a_request_level_wins_for_that_run_only(self):
        self.set_levels(assignment=STRICT)

        self.grade(strictness=LENIENT)

        self.assertEqual(self.row().grading_strictness, LENIENT)
        self.assertEqual(self.row().grading_strictness_source, "request")
        self.assertEqual(
            Assignment.objects.get(pk=self.assignment.pk).strictness, STRICT
        )

    def test_a_change_during_the_run_does_not_change_its_label(self):
        self.set_levels(assignment=STRICT)

        self.grade(
            meanwhile=lambda: Assignment.objects.filter(pk=self.assignment.pk).update(
                strictness=LENIENT
            )
        )

        self.assertEqual(self.row().grading_strictness, STRICT)

    def test_with_nothing_set_it_is_standard(self):
        self.set_levels()

        self.grade()

        row = self.row()
        self.assertEqual(
            (row.grading_strictness, row.grading_strictness_source),
            (STANDARD, "system_default"),
        )

    def test_the_history_copies_the_level_its_source_and_version(self):
        self.set_levels(course=LENIENT)
        self.grade(5)

        self.grade(6)

        # The newest entry is the 5 graded at the course's level; the older
        # one is the fixture's own grade.
        entry = GradeHistoryEntry.objects.filter(submission=self.submission).first()
        assert entry is not None
        self.assertEqual(entry.score, 5)
        self.assertEqual(entry.grading_strictness, LENIENT)
        self.assertEqual(entry.grading_strictness_source, "course")
        self.assertEqual(entry.grading_strictness_version, version(LENIENT))

    def test_a_grade_from_before_push_2_reads_unrecorded(self):
        for name in STRICTNESS_LABEL_FIELDS:
            for model in (StudentSubmission, GradeHistoryEntry):
                with self.subTest(model=model.__name__, field=name):
                    field = model._meta.get_field(name)
                    db_default = getattr(field, "db_default", None)
                    default = getattr(db_default, "value", db_default)
                    self.assertEqual(default, "unrecorded")


class AnOlderHeldResultStillPromotes(HeldBase):
    def test_a_held_payload_without_the_new_keys_promotes(self):
        from students.services import promote_pending

        self.regrade(3)
        row = self.row()
        payload = dict(row.pending_result)
        for name in STRICTNESS_LABEL_FIELDS:
            payload.pop(name, None)
        StudentSubmission.objects.filter(pk=row.pk).update(pending_result=payload)

        promote_pending(self.submission.pk, actor=self.teacher)

        row = self.row()
        self.assertIsNone(row.pending_result)
        self.assertEqual(row.grading_strictness_source, "unrecorded")


# ---------------------------------------------------------------------------
# The prompt and the saved-answer key (BE-I-02, BE-I-06)
# ---------------------------------------------------------------------------


class ThePrompt(SimpleTestCase):
    def test_standard_adds_nothing(self):
        self.assertEqual(TEXTS[Strictness.STANDARD], "")
        self.assertEqual(block(STANDARD), "")
        run = SimpleNamespace(strictness=Resolved())
        self.assertEqual(AIProcessor._strictness_block(run), "")
        self.assertEqual(AIProcessor._strictness_block(None), "")

    def test_lenient_and_strict_add_their_block(self):
        for level in (LENIENT, STRICT):
            with self.subTest(level=level):
                run = SimpleNamespace(strictness=Resolved(level, "request"))
                added = AIProcessor._strictness_block(run)
                self.assertTrue(added.startswith("\n\n### Marking strictness"))
                self.assertIn(TEXTS[Strictness(level)], added)

    def test_the_block_sits_before_the_teachers_instructions(self):
        source = " ".join(
            inspect.getsource(
                __import__("ai_processor.services", fromlist=["x"])
            ).split()
        ).replace("( ", "(")
        self.assertEqual(
            source.count(
                "GRADING_ASSIGNMENT_PROMPT + self._strictness_block(run) + "
                "self._custom_instructions_block("
            ),
            3,
        )
        self.assertNotIn(
            "GRADING_ASSIGNMENT_PROMPT + self._custom_instructions_block(", source
        )
        self.assertTrue(GRADING_ASSIGNMENT_PROMPT)

    def test_a_version_is_the_level_and_a_hash_of_its_text(self):
        for level in Strictness:
            with self.subTest(level=level):
                found = version(level)
                name, digest = found.split(":")
                self.assertEqual(name, level.value)
                self.assertEqual(len(digest), 12)
                self.assertNotIn("@", found)
        self.assertEqual(len({version(level) for level in Strictness}), 3)


class TheSavedAnswerKey(SimpleTestCase):
    def key(self, level):
        run = SimpleNamespace(
            prompt_version="p",
            config=SimpleNamespace(version="c"),
            strictness=Resolved(level, "request"),
        )
        context = grading_cache.MatchContext.for_run(
            SimpleNamespace(id="a", title="t", instructions="i"), run, ""
        )
        return grading_cache.build_cache_key(
            {"question_number": 1}, "answer", model_name="m", context=context
        )

    def test_two_levels_are_two_keys(self):
        self.assertEqual(len({self.key(level) for level in Strictness}), 3)

    def test_the_version_was_bumped(self):
        self.assertEqual(grading_cache.CACHE_VERSION, "v3")


# ---------------------------------------------------------------------------
# The routes keep a request level until the run starts
# ---------------------------------------------------------------------------


class TheGradeRoutes(UnreleasedBase):
    def post(self, name, pk, body):
        self.client.force_authenticate(self.teacher)
        return self.client.post(reverse(name, kwargs={"pk": pk}), body, format="json")

    def test_a_non_level_is_a_coded_400_on_every_grade_route(self):
        future = "2099-01-01T00:00:00Z"
        routes = [
            ("student-submission-grade", self.submission.pk, {}),
            ("student-submission-grade-async", self.submission.pk, {}),
            (
                "student-submission-schedule-grade-async",
                self.submission.pk,
                {"schedule_time": future},
            ),
            ("assignment-grade-all", self.assignment.pk, {}),
            (
                "assignment-schedule-grade-all-submission",
                self.assignment.pk,
                {"schedule_time": future},
            ),
        ]
        for name, pk, body in routes:
            with self.subTest(route=name):
                response = self.post(name, pk, {**body, "strictness": "harsh"})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["reason_code"], "INVALID_STRICTNESS")

    def test_grade_async_keeps_the_level_on_its_tracked_task(self):
        with patch("students.views.launch_processing_task") as launch:
            launch.return_value.id = "task"
            response = self.post(
                "student-submission-grade-async",
                self.submission.pk,
                {"strictness": STRICT},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        task = BackgroundProcessingTask.objects.get(submission=self.submission)
        self.assertEqual(task.meta["strictness"], STRICT)
        self.assertEqual(requested_strictness(task.pk), STRICT)

    def test_a_scheduled_grading_keeps_the_level_in_its_message(self):
        response = self.post(
            "student-submission-schedule-grade-async",
            self.submission.pk,
            {"schedule_time": "2099-01-01T00:00:00Z", "strictness": LENIENT},
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        task = PeriodicTask.objects.get(name=self.row().grading_task_name)
        self.assertEqual(json.loads(task.kwargs)["strictness"], LENIENT)

    def test_a_scheduled_grade_all_keeps_the_level_in_its_message(self):
        response = self.post(
            "assignment-schedule-grade-all-submission",
            self.assignment.pk,
            {"schedule_time": "2099-01-01T00:00:00Z", "strictness": STRICT},
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        task = PeriodicTask.objects.get(task="assignments.tasks.grade_batch_async")
        self.assertEqual(json.loads(task.kwargs), {"strictness": STRICT})

    def test_without_a_level_nothing_extra_is_kept(self):
        self.assertEqual(strictness_meta(None), {})
        self.assertIsNone(requested_strictness(None))


# ---------------------------------------------------------------------------
# The settings (assignment, course, teacher default) and copies
# ---------------------------------------------------------------------------


class TheSettings(UnreleasedBase):
    def patch(self, url, body):
        self.client.force_authenticate(self.teacher)
        return self.client.patch(url, body, format="json")

    def urls(self):
        return {
            "assignment": reverse(
                "assignment-detail", kwargs={"pk": self.assignment.pk}
            ),
            "course": reverse("course-detail", kwargs={"pk": self.course.pk}),
        }

    def test_the_assignment_and_the_course_take_a_level_and_null(self):
        for name, url in self.urls().items():
            with self.subTest(setting=name):
                response = self.patch(url, {"strictness": STRICT})
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertEqual(response.data["strictness"], STRICT)
                response = self.patch(url, {"strictness": None})
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertIsNone(response.data["strictness"])

    def test_a_non_level_setting_is_a_coded_400(self):
        for name, url in self.urls().items():
            with self.subTest(setting=name):
                response = self.patch(url, {"strictness": "harsh"})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["reason_code"], "INVALID_STRICTNESS")

    def test_a_copy_carries_the_level(self):
        self.set_levels(assignment=LENIENT)

        self.assertEqual(content_values(self.assignment)["strictness"], LENIENT)

    def test_the_teachers_page_does_not_return_the_recorded_label(self):
        # Plan §2.5 / BE-I-04: the recorded label is not returned. The
        # level shown at grading time comes from the settings fields.
        self.set_levels(course=STRICT)
        self.grade()

        page = self.teacher_reads()

        for name in ("grading_strictness", *STRICTNESS_LABEL_FIELDS):
            self.assertNotIn(name, page)


# ---------------------------------------------------------------------------
# Confidence (BE-I-08)
# ---------------------------------------------------------------------------


class TheAIsConfidence(UnreleasedBase):
    def test_how_a_raw_value_reads(self):
        cases = [
            (None, None),
            ("85", None),
            (True, None),
            (float("nan"), None),
            (-1, None),
            (101, None),
            (0.85, 85.0),
            (1.0, 100.0),
            (0, 0.0),
            (1, 1.0),
            (79, 79.0),
            (80, 80.0),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(reported_confidence(raw), expected)

    def grade_with_confidence(self, raw):
        from students.services import grade_engine

        result = held_result(5)
        if raw is not None:
            result["grading_confidence"] = raw
        else:
            result.pop("grading_confidence", None)
        with (
            patch("students.services.ai_processor") as ai,
            patch("students.services._formatted_grade_task") as formatter,
            self.captureOnCommitCallbacks(execute=True),
        ):
            ai.extract_grade_with_retry.return_value = result
            formatter.return_value.delay.return_value.id = str(uuid4())
            grade_engine(self.teacher, self.row())
        return [
            reason
            for reason in self.row().review_reasons or []
            if reason.get("type") == LOW_CONFIDENCE
        ]

    def test_below_80_is_a_moderate_reason_with_its_message(self):
        (reason,) = self.grade_with_confidence(79)

        self.assertEqual(reason["confidence"], 79)
        self.assertTrue(self.row().needs_review)
        self.assertEqual(self.row().review_tier, "moderate")
        (sent,) = [
            item
            for item in teacher_review_reasons(self.row().review_reasons)
            if item["type"] == LOW_CONFIDENCE
        ]
        self.assertEqual(sent["message"], LOW_CONFIDENCE_MESSAGE)

    def test_a_fraction_is_read_as_a_percentage(self):
        self.assertEqual(self.grade_with_confidence(0.85), [])
        self.assertEqual(len(self.grade_with_confidence(0.5)), 1)

    def test_missing_is_unknown_and_files_nothing(self):
        self.assertEqual(self.grade_with_confidence(None), [])
        self.assertEqual(self.grade_with_confidence(80), [])
