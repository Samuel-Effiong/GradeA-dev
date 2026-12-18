"""Word (.docx) uploads on the assignment and answer routes (owner 2026-12-17,
docs/evidence/word-uploads/PLAN.md §2.1, §4.2, §6, §7).

The converter is stubbed here (AutoGrader.word_files.convert_to_pdf returns a
PDF); its own checks and sandbox are in AutoGrader/tests_word_files.py.
"""

import contextlib
import logging
from unittest import addModuleCleanup
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

import assignments.tasks as upload_tasks
from assignments import tests_upload_task_retry_policy as retry_policy
from assignments import upload_door
from assignments.exceptions import (
    FileTooLargeError,
    FileTypeUnsupportedError,
    FileUnreadableError,
    SubmissionEmptyError,
)
from assignments.models import Assignment, AssignmentStatus
from assignments.services import AssignmentProcessingService
from assignments.tests_file_reason_codes import envelope, tenancy_world
from audit.enums import ReasonCode
from AutoGrader import word_files
from AutoGrader.reason_codes import ACCEPTED_FILE_TYPES
from AutoGrader.tests_word_files import (
    DOCX_MIME,
    MACRO_MAIN,
    OLE_MAGIC,
    damaged,
    docx_bytes,
    pdf_bytes,
)
from billing.models import CreditUsageLog
from classrooms.models import Course, Session
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskType,
    BatchUploadSession,
)
from users.models import CustomUser, UserTypes

TODAYS_TYPES = "PDF, JPEG, PNG, GIF, WebP"


def setUpModule():
    # These tests are about the routes; the sandbox has its own
    # (AutoGrader.tests_word_files), so a kernel without one changes nothing.
    ready = patch("AutoGrader.word_files.sandbox_ready", return_value=True)
    ready.start()
    addModuleCleanup(ready.stop)


@contextlib.contextmanager
def word_off(reason):
    """Word unavailable: the switch is off, or the sandbox is missing."""
    with patch(
        "AutoGrader.word_files.sandbox_ready", return_value=reason != "sandbox"
    ), override_settings(WORD_UPLOADS_ENABLED=reason != "switch"):
        yield


def word_upload(name="answers.docx", data=None, content_type=DOCX_MIME):
    return SimpleUploadedFile(
        name, docx_bytes() if data is None else data, content_type=content_type
    )


def converts_to(pages):
    """Patch the converter to return a PDF of `pages` pages."""
    return patch("AutoGrader.word_files.convert_to_pdf", return_value=pdf_bytes(pages))


def never_converts():
    return patch(
        "AutoGrader.word_files.convert_to_pdf",
        side_effect=AssertionError("nothing may be converted here"),
    )


def images_in(content):
    return [item for item in content if item.get("type") == "image_url"]


class PreparingAWordFile(SimpleTestCase):
    """prepare_ai_content: a Word file becomes the PDF's pages, through
    today's PDF branch; every refusal is an existing coded one (§6)."""

    def prepare(self, uploaded):
        return AssignmentProcessingService.prepare_ai_content(uploaded, "prompt")

    def test_a_docx_becomes_the_converted_pdfs_pages(self):
        with converts_to(3) as convert:
            content = self.prepare(word_upload())
        convert.assert_called_once_with(docx_bytes())
        self.assertEqual(len(images_in(content)), 3)
        self.assertEqual(content[0], {"type": "text", "text": "prompt"})

    def test_a_docx_sent_as_octet_stream_is_converted_too(self):
        with converts_to(1):
            content = self.prepare(
                word_upload("answers", content_type="application/octet-stream")
            )
        self.assertEqual(len(images_in(content)), 1)

    def test_other_word_formats_keep_todays_refusal_with_the_new_list(self):
        for uploaded, detected in (
            (
                word_upload("old.doc", OLE_MAGIC + b"\0" * 600, "application/msword"),
                "DOC",
            ),
            (
                word_upload(
                    "macro.docm",
                    docx_bytes(main_type=MACRO_MAIN),
                    "application/vnd.ms-word.document.macroEnabled.12",
                ),
                "DOCM",
            ),
        ):
            with self.subTest(detected), never_converts(), self.assertRaises(
                FileTypeUnsupportedError
            ) as caught:
                self.prepare(uploaded)
            self.assertEqual(caught.exception.params["detected_type"], detected)
            self.assertIn(ACCEPTED_FILE_TYPES, str(caught.exception))

    def test_a_docx_that_is_not_a_clean_word_file_is_unreadable(self):
        for data in (b"not a zip", pdf_bytes(), OLE_MAGIC + b"\0" * 600):
            with self.subTest(data=data[:8]), never_converts(), self.assertRaises(
                FileUnreadableError
            ) as caught:
                self.prepare(word_upload("answers.docx", data))
            self.assertEqual(caught.exception.params["file_name"], "answers.docx")

    def test_a_conversion_that_fails_is_unreadable(self):
        with patch(
            "AutoGrader.word_files.convert_to_pdf",
            side_effect=word_files.WordUnreadable(),
        ), self.assertRaises(FileUnreadableError):
            self.prepare(word_upload())

    def test_a_blank_document_is_an_empty_submission(self):
        with never_converts(), self.assertRaises(SubmissionEmptyError):
            self.prepare(word_upload(data=docx_bytes(body="<w:p/>")))

    def test_too_many_pages_after_conversion_is_too_large_in_pages(self):
        with converts_to(3), patch(
            "ai_processor.services.PDFService.MAX_PAGE_COUNT", 2
        ), self.assertRaises(FileTooLargeError) as caught:
            self.prepare(word_upload())
        self.assertEqual(caught.exception.params["dimension"], "pages")

    def test_switched_off_or_without_the_sandbox_word_gets_todays_refusal(self):
        # "Off" is today's behavior for every Word-looking file, broken or
        # empty ones too, and the list never names Word.
        files = {
            "clean": ("answers.docx", docx_bytes(), DOCX_MIME),
            "broken": ("answers.docx", b"not a zip", DOCX_MIME),
            "empty": ("answers.docx", b"", DOCX_MIME),
            "old": ("old.doc", OLE_MAGIC + b"\0" * 600, "application/msword"),
        }
        for reason in ("switch", "sandbox"):
            for label, (name, data, kind) in files.items():
                with self.subTest(reason=reason, file=label), word_off(
                    reason
                ), never_converts():
                    with self.assertRaises(FileTypeUnsupportedError) as caught:
                        self.prepare(word_upload(name, data, kind))
                    message = str(caught.exception)
                    self.assertIn(f"Accepted types: {TODAYS_TYPES}.", message)
                    self.assertNotIn("Word", message)

    def test_a_damaged_zip_is_unreadable(self):
        for part in ("[Content_Types].xml", "word/document.xml"):
            with self.subTest(part), never_converts(), self.assertRaises(
                FileUnreadableError
            ):
                self.prepare(word_upload(data=damaged(docx_bytes(), part, "deflate")))

    def test_a_busy_converter_is_not_the_users_fault(self):
        with patch(
            "AutoGrader.word_files.convert_to_pdf",
            side_effect=word_files.WordConversionBusy(),
        ), self.assertRaises(word_files.WordConversionBusy):
            self.prepare(word_upload())


class TheStudentsOwnUpload(APITestCase):
    """The synchronous student route (#4) converts in the request."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.world = tenancy_world()
        self.client.force_authenticate(user=self.world.student_a)
        target = patch(
            "users.permissions.HasCreditBalance.has_permission", return_value=True
        )
        target.start()
        self.addCleanup(target.stop)

    def post(self, uploaded):
        return self.client.post(
            reverse(
                "student-submission-upload-answers",
                kwargs={"assignment_id": str(self.world.assignment_a.id)},
            ),
            {"answer": uploaded},
            format="multipart",
        )

    def test_a_word_file_reaches_the_answer_engine_as_its_pages(self):
        with converts_to(2), patch(
            "students.views.upload_answers_engine",
            side_effect=RuntimeError("stop after the content is built"),
        ) as engine:
            self.post(word_upload())
        [call] = engine.call_args_list
        self.assertEqual(len(images_in(call.args[1])), 2)

    def test_an_old_word_file_is_415_and_lists_word(self):
        with never_converts():
            response = self.post(
                word_upload("old.doc", OLE_MAGIC + b"\0" * 600, "application/msword")
            )
        self.assertEqual(response.status_code, status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)
        body = envelope(response)
        self.assertEqual(body["reason_code"], ReasonCode.FILE_TYPE_UNSUPPORTED.value)
        self.assertIn(ACCEPTED_FILE_TYPES, body["error"])

    def test_a_broken_word_file_is_422_unreadable(self):
        with never_converts():
            response = self.post(word_upload("answers.docx", b"not a zip"))
        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(
            envelope(response)["reason_code"], ReasonCode.FILE_UNREADABLE.value
        )


class TheDoorReadsWordsPageCount(TestCase):
    """Owner 5A: the batch door never converts; Word's saved <Pages> gives
    the same figure a PDF of that many pages gets; missing means None."""

    def setUp(self):
        self.world = tenancy_world()

    def test_the_saved_page_count_is_estimated_like_a_pdf_of_that_length(self):
        pdf = SimpleUploadedFile("a.pdf", pdf_bytes(12), content_type="application/pdf")
        with never_converts():
            word = upload_door._estimate_for(
                word_upload(data=docx_bytes(pages=12)),
                "prompt",
                self.world.assignment_a,
            )
        self.assertEqual(
            word, upload_door._estimate_for(pdf, "prompt", self.world.assignment_a)
        )
        self.assertIsNotNone(word)

    def test_word_off_means_no_figure(self):
        for reason in ("switch", "sandbox"):
            with self.subTest(reason), word_off(reason), never_converts():
                self.assertIsNone(
                    upload_door._estimate_for(
                        word_upload(data=docx_bytes(pages=12)),
                        "prompt",
                        self.world.assignment_a,
                    )
                )

    def test_no_saved_page_count_leaves_it_to_the_task(self):
        with never_converts():
            self.assertIsNone(
                upload_door._estimate_for(
                    word_upload(), "prompt", self.world.assignment_a
                )
            )

    def test_the_door_log_names_no_file(self):
        # Owner 6A (BE-A-04): a student's file name can be their name.
        with self.assertLogs("assignments.upload_door", logging.WARNING) as logs:
            upload_door._estimate_for(
                SimpleUploadedFile("Jane_Doe.txt", b"x", content_type="text/plain"),
                "prompt",
                self.world.assignment_a,
            )
        self.assertFalse(any("Jane_Doe" in line for line in logs.output), logs.output)


class AnswerTaskWorld(TestCase):
    def setUp(self):
        self.teacher = CustomUser.objects.create_user(
            email="word-teacher@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.TEACHER,
        )
        self.student = CustomUser.objects.create_user(
            email="word-student@example.com",
            password="password123",  # pragma: allowlist secret
            user_type=UserTypes.STUDENT,
        )
        self.course = Course.objects.create(
            name="Word course",
            teacher=self.teacher,
            session=Session.objects.create(name="Word session", teacher=self.teacher),
        )
        self.assignment = Assignment.objects.create(
            title="Word homework",
            course=self.course,
            status=AssignmentStatus.PUBLISHED,
            questions=[{"question_number": 1, "question_text": "Q1?", "points": 10}],
        )
        self.tracked = BackgroundProcessingTask.objects.create(
            requested_by=self.student,
            task_type=BackgroundTaskType.ANSWER_EXTRACTION,
            assignment=self.assignment,
        )

    def run_answer_task(self, data=None):
        return upload_tasks.upload_answers_engine_async.apply(
            args=(
                str(self.assignment.id),
                retry_policy.payload("answers.docx", data or docx_bytes(), DOCX_MIME),
                "prompt",
                str(self.student.id),
            ),
            kwargs={"processing_task_id": str(self.tracked.id)},
        ).get()


class TheAnswerTaskConverts(AnswerTaskWorld):
    """The worker converts after the hold, before the first AI call (§4.2)."""

    def test_the_engine_gets_the_converted_pages(self):
        with converts_to(2) as convert, patch(
            "assignments.tasks.upload_answers_engine",
            side_effect=RuntimeError("stop after the content is built"),
        ) as engine, self.assertRaises(RuntimeError):
            self.run_answer_task()
        convert.assert_called()
        self.assertEqual(len(images_in(engine.call_args_list[0].kwargs["content"])), 2)

    def test_a_failed_conversion_fails_the_item_uncharged(self):
        with patch(
            "AutoGrader.word_files.convert_to_pdf",
            side_effect=word_files.WordUnreadable(),
        ), patch(
            "assignments.tasks.upload_answers_engine",
            side_effect=AssertionError("no AI call for a file that didn't convert"),
        ), patch(
            "assignments.tasks.mark_processing_task_failure",
            wraps=upload_tasks.mark_processing_task_failure,
        ) as mark_failure:
            result = self.run_answer_task()
        self.assertEqual(result["status"], "FAILURE")
        [call] = mark_failure.call_args_list
        self.assertEqual(call.args[1].reason_code, ReasonCode.FILE_UNREADABLE)
        self.assertFalse(CreditUsageLog.objects.exists())


@override_settings(WORD_CONVERT_MAX_SLOT_WAITS=3)
class WaitingForASlot(AnswerTaskWorld):
    """200 greenlets, 2 slots (§4.1): a task with no slot is sent again;
    those waits are not failures and don't use max_retries=3."""

    def test_a_busy_converter_retries_and_then_succeeds(self):
        outcomes = [word_files.WordConversionBusy(), word_files.WordConversionBusy()]
        outcomes += [pdf_bytes(1)] * 10
        with patch(
            "AutoGrader.word_files.convert_to_pdf", side_effect=outcomes
        ) as convert, patch(
            "assignments.tasks.upload_answers_engine",
            side_effect=RuntimeError("stop after the content is built"),
        ) as engine, self.assertRaises(
            RuntimeError
        ):
            self.run_answer_task()
        self.assertGreaterEqual(convert.call_count, 3)
        self.assertGreaterEqual(engine.call_count, 1)

    def test_slot_waits_do_not_use_up_the_failure_retries(self):
        # Two waits, then the file converts and the engine fails every time:
        # it still gets its 3 failure retries (1 + 3 engine calls).
        outcomes = [word_files.WordConversionBusy(), word_files.WordConversionBusy()]
        outcomes += [pdf_bytes(1)] * 10
        with patch("AutoGrader.word_files.convert_to_pdf", side_effect=outcomes), patch(
            "assignments.tasks.upload_answers_engine",
            side_effect=RuntimeError("the AI provider is down"),
        ) as engine, self.assertRaises(RuntimeError):
            self.run_answer_task()
        self.assertEqual(engine.call_count, 4)

    def test_past_the_wait_cap_the_item_fails_uncharged(self):
        with patch(
            "AutoGrader.word_files.convert_to_pdf",
            side_effect=word_files.WordConversionBusy(),
        ) as convert, patch(
            "assignments.tasks.upload_answers_engine",
            side_effect=AssertionError("no AI call"),
        ), self.assertRaises(
            word_files.WordConversionBusy
        ):
            self.run_answer_task()
        self.assertEqual(convert.call_count, 4)  # the first try + 3 waits
        self.tracked.refresh_from_db()
        self.assertEqual(self.tracked.status, "FAILURE")
        self.assertFalse(CreditUsageLog.objects.exists())


@override_settings(WORD_CONVERT_MAX_SLOT_WAITS=3)
class TheAssignmentTaskWaitsToo(AnswerTaskWorld):
    def test_a_busy_converter_retries_the_assignment_upload(self):
        tracked = BackgroundProcessingTask.objects.create(
            requested_by=self.teacher,
            task_type=BackgroundTaskType.ASSIGNMENT_EXTRACTION,
        )
        session = BatchUploadSession.objects.create(
            teacher=self.teacher, task_type="assignment"
        )
        outcomes = [word_files.WordConversionBusy(), pdf_bytes(1)]
        with patch(
            "AutoGrader.word_files.convert_to_pdf", side_effect=outcomes
        ) as convert, patch(
            "assignments.file_uploads.AssignmentProcessingService.extract_assignment_data",
            side_effect=RuntimeError("stop after the content is built"),
        ) as extract, self.assertRaises(
            RuntimeError
        ):
            upload_tasks.upload_assignment_async.apply(
                kwargs={
                    "user_id": str(self.teacher.id),
                    "course_id": str(self.course.id),
                    "session_id": str(session.id),
                    "file_payload": retry_policy.payload(
                        "quiz.docx", docx_bytes(), DOCX_MIME
                    ),
                    "prompt_text": "prompt",
                    "file_name": "quiz.docx",
                    "processing_task_id": str(tracked.id),
                }
            ).get()
        self.assertEqual(convert.call_count, 2)
        self.assertEqual(extract.call_count, 1)


class TheUploadQuoteTakesWord(SimpleTestCase):
    """The quote's cheap check lets Word through; its measure task converts
    in the worker, so the quote's pages are the converted PDF's (§4.2)."""

    def test_the_cheap_check_lets_a_docx_through_and_refuses_an_old_doc(self):
        from students.upload_quote_service import _refusal_of

        self.assertIsNone(_refusal_of(word_upload()))
        self.assertIsNone(
            _refusal_of(word_upload("answers", content_type="application/octet-stream"))
        )
        self.assertEqual(
            _refusal_of(
                word_upload("old.doc", OLE_MAGIC + b"\0" * 600, "application/msword")
            ),
            "FILE_TYPE_UNSUPPORTED",
        )

    def test_word_off_is_todays_refusal_at_the_quote_door(self):
        from students.upload_quote_service import _refusal_of

        for reason in ("switch", "sandbox"):
            with self.subTest(reason), word_off(reason):
                self.assertEqual(_refusal_of(word_upload()), "FILE_TYPE_UNSUPPORTED")

    def test_a_damaged_docx_does_not_break_the_quote_door(self):
        from students.upload_quote_service import _refusal_of

        data = damaged(docx_bytes(), "[Content_Types].xml", "encrypted")
        self.assertIsNone(_refusal_of(word_upload(data=data)))
