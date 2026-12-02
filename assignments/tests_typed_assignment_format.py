"""A typed assignment is processed like an uploaded one (owner, 2026-12-02:
Q1 A, Q2 A, Q4 A).

The four typed callers - create, create-async's task, PATCH with raw_input
and update-async's task - used to store the teacher's own text as the
assignment document, so the teacher never saw the rubric grading would use,
and every edit re-extracted from text with no rubric in it. Now:

* G1: the stored document is the standard one uploads store
  (format_assignment_standard_html: points, rubric, model answers). The AI
  still reads the teacher's own text, and raw_input_hash stays the typed
  text's, so the duplicate guard is unchanged.
* Q4: create and create-async check the credit balance first, as upload
  does, with the existing refusal. No new charge.
* G3: an edit hands the AI the "raw_input" too, so a long document is split
  into chunks as on create.
* G4: an edit keeps the teacher's title (an untitled assignment still takes
  the AI's).
* Q2: the typed prompt carries the upload prompt's word-for-word rule.
"""

import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from assignments.models import Assignment, AssignmentStatus
from assignments.services import AssignmentProcessingService
from assignments.tasks import (
    extract_assignment_background_task,
    update_assignment_background_task,
)
from assignments.tests_rigor import RigorFixtureMixin
from billing.models import CreditBucket, CreditBucketType

TYPED = "Q1. Explain photosynthesis. (10 points)"

EXTRACT = "assignments.services.ai_processor.extract_assignment_with_retry"


def payload():
    """What the extraction model returns for TYPED: one essay question with
    a rubric and a model answer the teacher never typed."""
    return {
        "title": "AI Title",
        "instructions": "<p>Answer in full sentences.</p>",
        "total_points": 10,
        "question_count": 1,
        "assignment_type": "ESSAY",
        "questions": [
            {
                "question_number": 1,
                "question_text": "<p>Explain photosynthesis.</p>",
                "question_type": "ESSAY",
                "question_image": "",
                "points": 10,
                "blooms_level": "Understand",
                "options": [],
                "rubric": [
                    {
                        "level": "excellent",
                        "points": 10,
                        "description": "<p>RUBRIC-EXCELLENT-MARKER</p>",
                    },
                    {
                        "level": "good",
                        "points": 7,
                        "description": "<p>RUBRIC-GOOD-MARKER</p>",
                    },
                    {
                        "level": "fair",
                        "points": 4,
                        "description": "<p>RUBRIC-FAIR-MARKER</p>",
                    },
                    {
                        "level": "poor",
                        "points": 1,
                        "description": "<p>RUBRIC-POOR-MARKER</p>",
                    },
                ],
                "model_answer": "<p>MODEL-ANSWER-MARKER</p>",
            }
        ],
        "potential_issues": [],
        "self_assessment": "<p>Rubric generated.</p>",
        "extraction_confidence": 90,
    }


def give_credits(teacher):
    CreditBucket.objects.create(
        wallet=teacher.credit_wallet,
        bucket_type=CreditBucketType.MONTHLY,
        total_credits=1000,
        used_credits=0,
        expires_at=timezone.now() + timedelta(days=30),
    )


class TypedBase(RigorFixtureMixin, APITestCase):
    def setUp(self):
        self.course = self.make_course()
        self.teacher = self.course.teacher
        self.client.force_authenticate(user=self.teacher)

    def assert_standard_document(self, assignment):
        """The stored document is the standard one, rubric included."""
        doc = json.loads(assignment.raw_input)
        self.assertEqual(doc.get("type"), "doc")
        text = assignment.raw_input
        for marker in ("RUBRIC-EXCELLENT-MARKER", "MODEL-ANSWER-MARKER"):
            self.assertIn(marker, text)
        self.assertNotEqual(assignment.raw_input, TYPED)

    def assert_ai_read_the_typed_text(self, mock_ai):
        content = mock_ai.call_args.args[1]
        self.assertEqual(content[0]["raw_input"], TYPED)
        self.assertIn(TYPED, content[0]["text"])

    def make_assignment(self, title="Teacher Title"):
        return Assignment.objects.create(
            title=title,
            course=self.course,
            status=AssignmentStatus.DRAFT,
            raw_input="old text",
            questions=payload()["questions"],
        )


class CreateIsFormatted(TypedBase):
    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_sync_create_stores_the_standard_document(self, mock_ai):
        give_credits(self.teacher)
        response = self.client.post(
            reverse("assignment-list"),
            {"course": str(self.course.id), "raw_input": TYPED, "title": "Mine"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        assignment = Assignment.objects.get(course=self.course, title="Mine")
        self.assert_standard_document(assignment)
        self.assert_ai_read_the_typed_text(mock_ai)
        # The duplicate guard is still the typed text's.
        self.assertEqual(
            assignment.raw_input_hash,
            hashlib.sha256(TYPED.encode("utf-8")).hexdigest(),
        )

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_the_create_async_task_stores_the_standard_document(self, mock_ai):
        give_credits(self.teacher)
        with patch("assignments.views.launch_processing_task") as launch:
            response = self.client.post(
                reverse("assignment-create-async"),
                {"course": str(self.course.id), "raw_input": TYPED, "title": "Mine"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        assignment = Assignment.objects.get(course=self.course, title="Mine")
        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        extract_assignment_background_task.apply(args=list(args), kwargs=kwargs).get()
        assignment.refresh_from_db()
        self.assert_standard_document(assignment)
        self.assert_ai_read_the_typed_text(mock_ai)
        self.assertEqual(assignment.title, "Mine")


class CreateChecksCreditsFirst(TypedBase):
    """Q4 A: as upload does, with the existing refusal; nothing is saved
    and no AI call is made."""

    @patch(EXTRACT)
    def test_sync_create_without_credits(self, mock_ai):
        response = self.client.post(
            reverse("assignment-list"),
            {"course": str(self.course.id), "raw_input": TYPED, "title": "Mine"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data["code"], "insufficient_credits")
        self.assertFalse(Assignment.objects.filter(title="Mine").exists())
        mock_ai.assert_not_called()

    @patch("assignments.views.launch_processing_task")
    def test_create_async_without_credits(self, launch):
        response = self.client.post(
            reverse("assignment-create-async"),
            {"course": str(self.course.id), "raw_input": TYPED, "title": "Mine"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data["code"], "insufficient_credits")
        self.assertFalse(Assignment.objects.filter(title="Mine").exists())
        launch.assert_not_called()


class EditsAreFormattedAndKeepTheTitle(TypedBase):
    def setUp(self):
        super().setUp()
        give_credits(self.teacher)

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_patch(self, mock_ai):
        assignment = self.make_assignment()
        response = self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"raw_input": TYPED},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        assignment.refresh_from_db()
        self.assert_standard_document(assignment)
        self.assert_ai_read_the_typed_text(mock_ai)  # G3: raw_input reaches the AI
        self.assertEqual(assignment.title, "Teacher Title")  # G4

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_patch_with_a_new_title_keeps_the_new_title(self, mock_ai):
        assignment = self.make_assignment()
        self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"raw_input": TYPED, "title": "Renamed"},
            format="json",
        )
        assignment.refresh_from_db()
        self.assertEqual(assignment.title, "Renamed")

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_an_untitled_assignment_still_takes_the_ai_title(self, mock_ai):
        assignment = self.make_assignment(title=None)
        self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"raw_input": TYPED},
            format="json",
        )
        assignment.refresh_from_db()
        self.assertEqual(assignment.title, "AI Title")

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_the_update_async_task(self, mock_ai):
        assignment = self.make_assignment()
        with patch("assignments.views.launch_processing_task") as launch:
            response = self.client.patch(
                reverse("assignment-update-async", kwargs={"pk": assignment.id}),
                {"raw_input": TYPED, "title": "Renamed"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        update_assignment_background_task.apply(args=list(args), kwargs=kwargs).get()
        assignment.refresh_from_db()
        self.assert_standard_document(assignment)
        self.assert_ai_read_the_typed_text(mock_ai)
        self.assertEqual(assignment.title, "Renamed")

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_a_second_edit_reads_the_rubric_back(self, mock_ai):
        """The teacher's next edit starts from the standard document, so the
        rubric is in what the AI reads instead of being made up again."""
        assignment = self.make_assignment()
        url = reverse("assignment-detail", kwargs={"pk": assignment.id})
        self.client.patch(url, {"raw_input": TYPED}, format="json")
        assignment.refresh_from_db()
        self.client.patch(url, {"raw_input": assignment.raw_input}, format="json")
        self.assertIn("RUBRIC-EXCELLENT-MARKER", mock_ai.call_args.args[1][0]["text"])


class UploadIsUnchanged(TypedBase):
    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_upload_still_stores_the_same_standard_document(self, mock_ai):
        data = AssignmentProcessingService.extract_assignment_data(
            self.teacher,
            [{"type": "text", "text": "x"}],
            course=self.course,
            generate_raw_input=True,
            upload=True,
        )
        self.assertIn("RUBRIC-EXCELLENT-MARKER", data["raw_input"])


class TypedPromptIsWordForWord(SimpleTestCase):
    """Q2 A: the upload prompt's rule, shared word for word where it applies
    to typed text (only its image/page and step references differ)."""

    SHARED = (
        "You are a transcriber for extracted content, not an editor or co-author.",
        '- **Never substitute synonyms or "clean up" wording** for a question, '
        "instruction, or option you can read",
        "- **Never restructure or reorder** an extracted question's clauses, "
        "even to improve grammar or flow.",
        "None of these may change a single word of wording.",
        "- **Never invent or infer a point value, rubric level, or model answer "
        "that is not present in the document** and label it as extracted",
    )

    def test_both_prompts_carry_the_rule(self):
        from ai_processor.services import (
            ASSIGNMENT_EXTRACTION_PROMPT,
            ASSIGNMENT_EXTRACTION_PROMPT_FROM_UPLOADS,
        )

        for line in self.SHARED:
            with self.subTest(line=line[:40]):
                self.assertIn(line, ASSIGNMENT_EXTRACTION_PROMPT_FROM_UPLOADS)
                self.assertIn(line, ASSIGNMENT_EXTRACTION_PROMPT)


#: Owner-approved 2026-12-02 (Q3 = A2), split at its sentence break into the
#: coded message and remediation.
NOT_PROCESSED_MESSAGE = (
    "This assignment hasn't been processed yet, so it can't be published."
)
NOT_PROCESSED_REMEDIATION = "Save it again to retry."


class NotPublishedUntilProcessed(TypedBase):
    """Q3 = A2: a typed assignment whose processing has not succeeded is held
    in DRAFT, the status the teacher asked for is remembered and applied by
    the first save that processes it, and no route publishes an assignment
    with no questions."""

    def setUp(self):
        super().setUp()
        give_credits(self.teacher)

    def create_async(self, body):
        with patch("assignments.views.launch_processing_task") as launch:
            response = self.client.post(
                reverse("assignment-create-async"),
                {"course": str(self.course.id), "raw_input": TYPED, **body},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        return Assignment.objects.get(pk=response.data["assignment_id"]), launch

    def run_task(self, launch, task=extract_assignment_background_task):
        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        return task.apply(args=list(args), kwargs=kwargs)

    def assert_not_processed_refusal(self, response):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        envelope = body["error"]["field_errors"]
        self.assertEqual(envelope["reason_code"], "ASSIGNMENT_NOT_PROCESSED")
        self.assertEqual(envelope["error_class"], "USER")
        self.assertEqual(envelope["remediation"], NOT_PROCESSED_REMEDIATION)
        self.assertIs(envelope["retryable"], False)
        self.assertEqual(body["message"], NOT_PROCESSED_MESSAGE)

    def unprocessed(self, **fields):
        return Assignment.objects.create(
            title="Unprocessed",
            course=self.course,
            status=AssignmentStatus.DRAFT,
            raw_input=TYPED,
            questions=None,
            **fields,
        )

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_create_async_publishes_only_once_processed(self, mock_ai):
        assignment, launch = self.create_async({"status": "PUBLISHED"})
        self.assertEqual(assignment.status, AssignmentStatus.DRAFT)
        self.assertEqual(assignment.requested_status, AssignmentStatus.PUBLISHED)
        self.run_task(launch).get()
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.PUBLISHED)
        self.assertIsNone(assignment.requested_status)

    @patch(EXTRACT, side_effect=RuntimeError("model down"))
    def test_a_failed_create_async_is_kept_in_draft_with_the_teachers_text(
        self, mock_ai
    ):
        assignment, launch = self.create_async({"status": "PUBLISHED"})
        self.run_task(launch)  # fails; the task's own failure message stands
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.DRAFT)
        self.assertEqual(assignment.raw_input, TYPED)
        self.assertEqual(assignment.requested_status, AssignmentStatus.PUBLISHED)

    def test_the_next_successful_save_applies_the_remembered_status(self):
        assignment, launch = self.create_async({"status": "PUBLISHED"})
        with patch(EXTRACT, side_effect=RuntimeError("model down")):
            self.run_task(launch)
        with patch(EXTRACT, side_effect=lambda *a, **k: payload()):
            response = self.client.patch(
                reverse("assignment-detail", kwargs={"pk": assignment.id}),
                {"raw_input": TYPED},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.PUBLISHED)
        self.assertIsNone(assignment.requested_status)

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_sync_create_published_is_published_as_today(self, mock_ai):
        response = self.client.post(
            reverse("assignment-list"),
            {
                "course": str(self.course.id),
                "raw_input": TYPED,
                "title": "Pub",
                "status": "PUBLISHED",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        assignment = Assignment.objects.get(title="Pub")
        self.assertEqual(assignment.status, AssignmentStatus.PUBLISHED)
        self.assertIsNone(assignment.requested_status)

    def test_patch_cannot_publish_an_unprocessed_assignment(self):
        assignment = self.unprocessed()
        response = self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"status": "PUBLISHED"},
            format="json",
        )
        self.assert_not_processed_refusal(response)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.DRAFT)

    def test_update_async_cannot_publish_an_unprocessed_assignment(self):
        assignment = self.unprocessed()
        response = self.client.patch(
            reverse("assignment-update-async", kwargs={"pk": assignment.id}),
            {"status": "PUBLISHED"},
            format="json",
        )
        self.assert_not_processed_refusal(response)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.DRAFT)

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_update_async_with_text_holds_and_then_publishes(self, mock_ai):
        assignment = self.unprocessed()
        with patch("assignments.views.launch_processing_task") as launch:
            response = self.client.patch(
                reverse("assignment-update-async", kwargs={"pk": assignment.id}),
                {"status": "PUBLISHED", "raw_input": TYPED},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.DRAFT)
        self.run_task(launch, update_assignment_background_task).get()
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.PUBLISHED)

    def test_a_processed_assignment_publishes_exactly_as_today(self):
        assignment = self.make_assignment()
        for url_name in ("assignment-detail", "assignment-update-async"):
            with self.subTest(route=url_name):
                Assignment.objects.filter(pk=assignment.pk).update(
                    status=AssignmentStatus.DRAFT
                )
                response = self.client.patch(
                    reverse(url_name, kwargs={"pk": assignment.id}),
                    {"status": "PUBLISHED"},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                assignment.refresh_from_db()
                self.assertEqual(assignment.status, AssignmentStatus.PUBLISHED)

    def test_another_status_on_an_unprocessed_assignment_forgets_the_request(self):
        assignment = self.unprocessed(requested_status=AssignmentStatus.PUBLISHED)
        response = self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"status": "UNPUBLISHED"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.UNPUBLISHED)
        self.assertIsNone(assignment.requested_status)

    def test_the_refusal_text_is_the_owners(self):
        from audit.enums import ReasonCode
        from AutoGrader.reason_codes import REASON_CODES

        spec = REASON_CODES[ReasonCode.ASSIGNMENT_NOT_PROCESSED]
        self.assertEqual(
            f"{spec.message} {spec.remediation}",
            "This assignment hasn't been processed yet, so it can't be "
            "published. Save it again to retry.",
        )


class RequestedStatusInTeacherReplies(TypedBase):
    """Owner ruling A (2026-12-02): the teacher's assignment replies carry a
    read-only `requested_status` - the status asked for while processing was
    still running, null when nothing is waiting. Students never see it."""

    def setUp(self):
        super().setUp()
        give_credits(self.teacher)

    def detail(self, assignment):
        return self.client.get(
            reverse("assignment-detail", kwargs={"pk": assignment.id})
        ).data

    def list_row(self, assignment):
        rows = self.client.get(reverse("assignment-list")).data
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        [row] = [r for r in rows if str(r["id"]) == str(assignment.id)]
        return row

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_create_async_shows_the_request_while_processing_then_null(self, mock_ai):
        with patch("assignments.views.launch_processing_task") as launch:
            response = self.client.post(
                reverse("assignment-create-async"),
                {
                    "course": str(self.course.id),
                    "raw_input": TYPED,
                    "status": "PUBLISHED",
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["requested_status"], "PUBLISHED")
        assignment = Assignment.objects.get(pk=response.data["assignment_id"])

        for reply in (self.detail(assignment), self.list_row(assignment)):
            self.assertEqual(
                (reply["status"], reply["requested_status"]), ("DRAFT", "PUBLISHED")
            )

        args, kwargs = launch.call_args.args[2:], launch.call_args.kwargs
        extract_assignment_background_task.apply(args=list(args), kwargs=kwargs).get()

        for reply in (self.detail(assignment), self.list_row(assignment)):
            self.assertEqual(
                (reply["status"], reply["requested_status"]), ("PUBLISHED", None)
            )

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_sync_create_and_patch_replies_are_null_when_nothing_waits(self, mock_ai):
        response = self.client.post(
            reverse("assignment-list"),
            {
                "course": str(self.course.id),
                "raw_input": TYPED,
                "title": "Pub",
                "status": "PUBLISHED",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertIn("requested_status", response.data)
        self.assertIsNone(response.data["requested_status"])

        response = self.client.patch(
            reverse("assignment-detail", kwargs={"pk": response.data["id"]}),
            {"title": "Renamed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("requested_status", response.data)
        self.assertIsNone(response.data["requested_status"])

    def test_update_async_with_text_reply_shows_the_request(self):
        assignment = Assignment.objects.create(
            title="Unprocessed",
            course=self.course,
            status=AssignmentStatus.DRAFT,
            raw_input=TYPED,
            questions=None,
        )
        with patch("assignments.views.launch_processing_task"):
            response = self.client.patch(
                reverse("assignment-update-async", kwargs={"pk": assignment.id}),
                {"status": "PUBLISHED", "raw_input": TYPED},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["requested_status"], "PUBLISHED")

    def test_read_only(self):
        assignment = self.make_assignment()
        response = self.client.patch(
            reverse("assignment-detail", kwargs={"pk": assignment.id}),
            {"requested_status": "PUBLISHED"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        assignment.refresh_from_db()
        self.assertIsNone(assignment.requested_status)

    def test_students_never_see_it(self):
        from assignments.tests_security import enroll, make_student

        assignment = self.make_assignment()
        Assignment.objects.filter(pk=assignment.pk).update(
            status=AssignmentStatus.PUBLISHED,
            requested_status=AssignmentStatus.PUBLISHED,
        )
        student = make_student("typed-requested-student@example.com")
        enroll(student, self.course)
        self.client.force_authenticate(user=student)

        detail = self.client.get(
            reverse("assignment-detail", kwargs={"pk": assignment.id})
        )
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertNotIn("requested_status", detail.data)

        rows = self.client.get(reverse("assignment-list")).data
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("requested_status", row)

        course = self.client.get(
            reverse("course-detail", kwargs={"pk": self.course.id})
        )
        self.assertEqual(course.status_code, status.HTTP_200_OK)
        self.assertTrue(course.data["assignments"])
        self.assertNotIn("requested_status", course.content.decode())


class RequestedStatusIsNotCopied(TypedBase):
    """A copy (to a course or the department library) starts with nothing
    waiting: requested_status belongs to one assignment in one course, like
    status, category and relative_weight."""

    def test_not_a_content_field(self):
        from assignments import copy as copying
        from library.models import LibraryEntry

        self.assertNotIn("requested_status", copying.CONTENT_FIELDS)
        self.assertNotIn(
            "requested_status", {f.name for f in LibraryEntry._meta.get_fields()}
        )
        assignment = self.make_assignment()
        assignment.requested_status = AssignmentStatus.PUBLISHED
        self.assertNotIn("requested_status", copying.content_values(assignment))
