import logging
import random
from contextlib import nullcontext
from datetime import datetime, timedelta
from functools import partial

from celery import shared_task, states
from celery.exceptions import Reject, Retry
from django.conf import settings
from django.db import InterfaceError
from django.db import OperationalError as DatabaseOperationalError
from django.db import transaction
from django.db.models import F, Max
from django.template.loader import render_to_string
from django.utils import timezone
from django_celery_beat.models import PeriodicTask
from rest_framework.exceptions import ParseError

from ai_processor.services import (
    GRADE_FORMATTER,
    GRADING_ASSIGNMENT_PROMPT,
    ai_processor,
)
from audit import history
from audit.context import trace_context
from audit.emitter import emit
from audit.enums import AuditAction, AuditOutcome, ErrorClass, ReasonCode
from AutoGrader import beat_locks
from AutoGrader.beat_locks import single_instance
from AutoGrader.dispatch import (
    BROKER_UNAVAILABLE_ERRORS,
    ProcessingTemporarilyUnavailable,
)
from AutoGrader.error_messages import (
    classify_infra_error,
    describe_background_task_error,
)
from AutoGrader.reason_codes import (
    REASON_CODES,
    CodedError,
    ExpectedUserError,
    reason_of,
)
from AutoGrader.safe_logging import describe_error_for_log
from AutoGrader.tasks import send_email_task
from AutoGrader.word_files import WordConversionBusy
from billing.errors import InsufficientCreditsError
from billing.holds import holds_for_new_work, metered_unit, note_saved_after_failure
from billing.refusals import PERMANENT_AI_REFUSALS, log_refusal
from classrooms.models import (
    EnrollmentStatusType,
    reachable_courses,
    teacher_can_reach_course,
)
from students import grade_history
from students.exceptions import (
    STUDENT_UPLOAD_NOT_PROCESSED,
    AssignmentNotOpenError,
    CannotAssociateStudentError,
    CourseNotReachableError,
    RubricMissingError,
    StudentUploadNotProcessedError,
    SubmissionAlreadyGradedError,
    SubmissionBeingGradedError,
    SubmissionGradedMeanwhileError,
    SubmissionGradingInProgressError,
    SubmissionLimitReachedError,
    TaskCancelledError,
)
from students.feedback_edits import CAUSE_REWRITTEN, drop_feedback_edits
from students.formatted_feedback import stamp_formatted_at
from students.grading_gates import rubric_missing
from students.kept_uploads import KeptFileLost, is_kept, open_upload
from students.models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    BatchUploadSession,
    BatchUploadType,
    FeedbackWording,
    HeldOutcome,
    ReplacedBy,
    StudentSubmission,
)
from students.question_feedback import with_question_feedback
from students.services import (
    GRADING_TASK_TIME_LIMIT_SECONDS,
    GRADING_WAIT_SECONDS,
    GRADING_WAIT_TRIES,
    emit_grading_completed,
    grade_engine,
    graded_since,
    grading_result_stamp,
    held_result_stamp,
    held_view,
    last_claimed_by_a_cancelled_run,
    update_submission_from_raw_text,
    upload_answers_engine,
)
from students.task_access import teacher_may_reach
from students.task_tracking import (
    TaskAlreadyFinishedError,
    already_succeeded,
    cancellable_final_save,
    claim_processing_task_start,
    cleanup_cancelled_task_artifacts,
    create_processing_task,
    ensure_batch_has_credits,
    ensure_task_not_cancelled,
    finish_saved_task,
    get_processing_task_by_id,
    launch_processing_task,
    lock_processing_task_for_final_save,
    log_error_after_save,
    mark_processing_task_cancelled,
    mark_processing_task_failure,
    mark_processing_task_started,
    mark_processing_task_success,
    metered_task_id,
    record_refused_item,
    reopen_failed_task,
    update_processing_task,
    wait_processing_task,
)
from users.models import CustomUser, UserTypes

from . import pending
from .exceptions import InvalidUploadFileError
from .file_uploads import sha256_of_upload_payload, upload_assignment_file
from .models import Assignment, AssignmentStatus
from .services import AssignmentProcessingService

logger = logging.getLogger(__name__)

#: H-38: stored on a grading run (and an auto-grade skip) refused because its
#: course is not reachable by the teacher it would run as. The same plain
#: "not found" as S7b's run-time check (SM ruling, N2): it doesn't tell the
#: reader that they once had access.
COURSE_NOT_FOUND = "This course wasn't found."

# Final answers about one upload - never retried, always reported with the
# exception's own (user-facing) message. See upload_answers_engine_async.
# A STARTED extraction claim older than this was left by a dead worker and
# may be taken over by a redelivery. Sized above the extraction's own retry
# budget (3 attempts of a multi-minute call is still well under this).
EXTRACTION_TASK_STALE_AFTER_SECONDS = 60 * 60


def _refusal_code(exc):
    """The refusal's stable code beside its sentence, when it has one
    (H-133: the four refusals that close a submission to changes). It is
    put in the task's return value AND in the tracked row's meta: a client
    that polls the task-status route is served the row, not the return
    value."""
    code = getattr(exc, "code", None)
    return {"code": code} if code else {}


UPLOAD_REFUSALS = (
    AssignmentNotOpenError,
    CannotAssociateStudentError,
    InvalidUploadFileError,
    SubmissionAlreadyGradedError,
    SubmissionBeingGradedError,
    SubmissionLimitReachedError,
    # The plan doesn't include the feature, or the wallet can't pay: the
    # same answer on every attempt (billing/refusals.py).
    *PERMANENT_AI_REFUSALS,
)


@shared_task(bind=True, throws=(ExpectedUserError,))
def grade_all_submissions(self, user_id, assignment_id, processing_task_id=None):
    """
    Legacy bulk-grading task. No code dispatches this anymore (the
    grade-all view fans out per-submission grade_engine_async tasks, and
    scheduled batches use grade_batch_async) — kept only because a
    celery-beat PeriodicTask row could still reference it by dotted path.

    Scoped to UNGRADED submissions, matching every live bulk path: the old
    unfiltered query re-ran the full billed AI pipeline over already-graded
    submissions on every invocation.
    """
    submissions = StudentSubmission.objects.filter(
        assignment_id=assignment_id, graded_at__isnull=True
    )
    submissions_count = submissions.count()

    user = CustomUser.objects.get(id=user_id)
    ensure_task_not_cancelled(processing_task_id)
    mark_processing_task_started(
        processing_task_id,
        meta={
            "current": 0,
            "total": submissions_count,
            "percent": 0,
            "step": "Initializing",
        },
    )

    self.update_state(
        state="PROGRESS",
        meta={
            "current": 0,
            "total": submissions_count,
            "percent": 0,
            "step": "Initializing",
        },
    )

    for index, submission in enumerate(submissions):
        ensure_task_not_cancelled(processing_task_id)
        self.update_state(
            state="PROGRESS",
            meta={
                "current": index,
                "total": submissions_count,
                "percent": (index) / submissions_count * 100,
                "step": "Grading",
            },
        )
        update_processing_task(
            processing_task_id,
            meta={
                "current": index,
                "total": submissions_count,
                "percent": (
                    (index) / submissions_count * 100 if submissions_count else 0
                ),
                "step": "Grading",
            },
        )
        try:
            submission = grade_engine(
                user, submission, processing_task_id=processing_task_id
            )
            logger.info(
                "Grade-all progress: assignment=%s %s/%s",
                assignment_id,
                index + 1,
                submissions_count,
            )
        except TaskCancelledError:
            mark_processing_task_cancelled(
                processing_task_id,
                meta={
                    "current": index,
                    "total": submissions_count,
                    "step": "Cancelled",
                },
            )
            raise
        except Exception as e:
            # H-209: the stored result names the class and the ids; the error
            # text and the traceback are not kept (the error is re-raised
            # below, so error reporting receives it from the task machinery).
            self.update_state(
                state=states.FAILURE,
                meta={
                    "error": type(e).__name__,
                    "assignment_id": assignment_id,
                    "current_submission_id": submission.id,
                },
            )
            mark_processing_task_failure(
                processing_task_id,
                e,
                meta={
                    "current": index,
                    "total": submissions_count,
                    "step": "Failed",
                    "assignment_id": assignment_id,
                    "current_submission_id": str(submission.id),
                },
                fallback_message=(
                    "We couldn't finish grading all submissions. Please try "
                    "again, or contact support if this continues."
                ),
            )
            raise

    mark_processing_task_success(
        processing_task_id,
        meta={"current": submissions_count, "total": submissions_count, "percent": 100},
    )
    return {"status": "Completed", "assignment_id": assignment_id}


@shared_task(bind=True, throws=(ExpectedUserError,))
def extract_assignment_background_task(
    self,
    user_id,
    assignment_id,
    content,
    raw_input=None,
    keep_existing_title=True,
    processing_task_id=None,
):
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS, "assignment_id": assignment_id}
    logger.info(
        "Assignment extraction started: user=%s assignment=%s keep_existing_title=%s",
        user_id,
        assignment_id,
        keep_existing_title,
    )
    try:
        ensure_task_not_cancelled(processing_task_id)
        user = CustomUser.objects.get(id=user_id)
        # Not saved yet: it is made by the save below, once it is ready.
        assignment = pending.load(assignment_id, user, processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Extracting assignment content"}
        )
        self.update_state(
            state="PROGRESS", meta={"step": "Extracting assignment content"}
        )

        ensure_task_not_cancelled(processing_task_id)
        assignment = AssignmentProcessingService.update_assignment_from_extraction(
            user,
            assignment,
            content,
            raw_input=raw_input,
            keep_existing_title=keep_existing_title,
            # The standard document, as uploads store (owner 2026-12-02, Q1 A).
            generate_raw_input=True,
            processing_task_id=processing_task_id,
        )

        logger.info("Assignment extraction saved: assignment=%s", assignment_id)
        mark_processing_task_success(
            processing_task_id,
            meta={
                "step": "Assignment extracted successfully",
                "assignment_id": str(assignment.id),
            },
        )

        return {
            "status": states.SUCCESS,
            "assignment_id": assignment_id,
            "message": "Assignment extracted successfully",
        }
    except pending.NothingToDo:
        logger.info("Assignment extraction already over: assignment=%s", assignment_id)
        return {"status": "ENDED", "assignment_id": assignment_id}
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id, meta={"step": "Assignment extraction cancelled"}
        )
        processing_task = get_processing_task_by_id(processing_task_id)
        cleanup_cancelled_task_artifacts(processing_task)
        raise
    except Exception as exc:
        mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={
                "step": "Assignment extraction failed",
                "assignment_id": assignment_id,
            },
            fallback_message=(
                # Typed text (owner 2026-12-03, approved): this task runs
                # for create-async only, never for an upload.
                "We couldn't extract the assignment content from your text. "
                "Please check the text and try again, or contact support if "
                "this continues."
            ),
        )
        # Its ASSIGNMENT_CREATE FAILURE event is pending.drop's, written as
        # the task ends, under the task's stored trace.
        raise


@shared_task(bind=True, throws=(ExpectedUserError,))
def update_assignment_background_task(
    self,
    user_id,
    assignment_id,
    content,
    raw_input=None,
    processing_task_id=None,
):
    """
    Async re-extraction task triggered when a teacher updates an assignment
    with new raw_input content. Non-AI fields (title, status, due_date, etc.)
    are saved synchronously in the view before this task fires.
    """
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS, "assignment_id": assignment_id}
    saved = False

    def finish():
        # In the transaction that saves it (owner, 2026-12-13).
        nonlocal saved
        finish_saved_task(
            processing_task_id,
            {
                "step": "Assignment updated and re-extracted successfully",
                "assignment_id": str(assignment_id),
            },
        )
        saved = True

    try:
        ensure_task_not_cancelled(processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Extracting updated assignment content"}
        )
        self.update_state(
            state="PROGRESS", meta={"step": "Extracting updated assignment content"}
        )

        assignment = Assignment.objects.get(id=assignment_id)
        user = CustomUser.objects.get(id=user_id)

        ensure_task_not_cancelled(processing_task_id)
        assignment = AssignmentProcessingService.update_assignment_from_extraction(
            user,
            assignment,
            content,
            raw_input=raw_input,
            # The teacher's title survives an edit (an untitled assignment
            # still takes the AI's), and the stored document is the
            # standard one (owner 2026-12-02, Q1 A).
            keep_existing_title=True,
            generate_raw_input=True,
            processing_task_id=processing_task_id,
            on_saved=finish,
        )

        # It already says SUCCESS: this returns a hold no AI call used.
        mark_processing_task_success(processing_task_id)
        return {
            "status": states.SUCCESS,
            "assignment_id": assignment_id,
            "message": "Assignment updated and re-extracted successfully",
        }
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id, meta={"step": "Assignment re-extraction cancelled"}
        )
        processing_task = get_processing_task_by_id(processing_task_id)
        cleanup_cancelled_task_artifacts(processing_task)
        raise
    except TaskAlreadyFinishedError:
        return {"status": states.SUCCESS, "assignment_id": assignment_id}
    except Exception as exc:
        if log_error_after_save(processing_task_id, saved, exc):
            raise
        task = mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={
                "step": "Assignment re-extraction failed",
                "assignment_id": assignment_id,
            },
            fallback_message=(
                "We couldn't re-extract the updated assignment content. "
                "Please try again, or contact support if this continues."
            ),
        )
        _emit_task_failure(
            AuditAction.ASSIGNMENT_UPDATE,
            task,
            exc,
            target_type="Assignment",
            target_id=assignment_id,
            metadata={"course_id": _task_course_id(task)},
        )
        raise


@shared_task(bind=True, max_retries=3, throws=(ExpectedUserError,))
def extract_answer_background_task(
    self, submission_id, raw_input, user_id, processing_task_id=None
):
    """
    Asynchronous twin of the raw-text edit (PATCH submissions/<pk>): the
    edited ProseMirror text is re-extracted into answers off the request
    thread. Dispatched by StudentSubmissionViewSet.update_async. Same
    retry policy as upload_answers_engine_async: refusals are final and
    recorded verbatim; anything else is retried up to max_retries and only
    then recorded as a failure.
    """
    user = None
    saved = False

    def finish():
        # In the transaction that saves them (owner, 2026-12-13).
        nonlocal saved
        finish_saved_task(
            processing_task_id,
            {
                "step": "Answers extracted successfully",
                "submission_id": str(submission_id),
            },
        )
        saved = True

    try:
        ensure_task_not_cancelled(processing_task_id)
        # The tracked row is the idempotency claim (there is no RUNNING
        # state on the submission for an extraction): a redelivery of this
        # message while the original execution is still running must not
        # run the billed extraction a second time.
        # A Celery retry (retries > 0) is this same execution continuing
        # and already holds the row; only a first delivery contends for it.
        if self.request.retries == 0 and not claim_processing_task_start(
            processing_task_id,
            stale_after=timedelta(seconds=EXTRACTION_TASK_STALE_AFTER_SECONDS),
            meta={"step": "Extracting answer content"},
        ):
            logger.info(
                "Redelivered answer-extraction task %s for submission %s skipped: "
                "the original delivery still holds tracked task %s.",
                self.request.id,
                submission_id,
                processing_task_id,
            )
            return {
                "status": states.SUCCESS,
                "submission_id": str(submission_id),
                "message": (
                    "This submission is already being processed by another "
                    "worker — duplicate run skipped."
                ),
            }
        self.update_state(state="PROGRESS", meta={"step": "Extracting answer content"})

        submission = StudentSubmission.objects.select_related("assignment").get(
            id=submission_id
        )
        user = CustomUser.objects.get(id=user_id)

        submission = update_submission_from_raw_text(
            user,
            submission,
            raw_input,
            processing_task_id=processing_task_id,
            on_saved=finish,
        )

        # It already says SUCCESS: this returns a hold no AI call used.
        mark_processing_task_success(processing_task_id)
        return {
            "status": states.SUCCESS,
            "submission_id": str(submission.id),
            "message": "Answers extracted successfully",
        }
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id, meta={"step": "Answer extraction cancelled"}
        )
        raise
    except UPLOAD_REFUSALS as exc:
        # H-211: as in the upload task (H-180), a STUDENT who started the edit
        # reads the fixed sentence for a credit refusal, never the gate's own
        # text or the generic one that names the wallet; a teacher who started
        # it keeps the generic text. `user` is None if the refusal came before
        # the user was loaded.
        shown = exc
        if isinstance(exc, InsufficientCreditsError) and (
            getattr(user, "user_type", None) == UserTypes.STUDENT
        ):
            log_refusal(logger, f"Background task {processing_task_id}", exc)
            shown = StudentUploadNotProcessedError(STUDENT_UPLOAD_NOT_PROCESSED)
        mark_processing_task_failure(
            processing_task_id,
            shown,
            # The code goes on the tracked row too: the task-status route
            # serves the row's meta, not this task's return value (H-133).
            meta={
                "step": "Submission edit refused",
                "submission_id": submission_id,
                **_refusal_code(exc),
            },
        )
        return {
            "status": states.FAILURE,
            "message": describe_background_task_error(shown),
            **_refusal_code(exc),
        }
    except TaskAlreadyFinishedError:
        return {"status": states.SUCCESS, "submission_id": str(submission_id)}
    except Exception as exc:
        if log_error_after_save(processing_task_id, saved, exc):
            raise
        if self.request.retries < self.max_retries:
            update_processing_task(
                processing_task_id,
                meta={
                    "step": (
                        f"Retrying ({self.request.retries + 1}/{self.max_retries})"
                    ),
                    "last_error": describe_background_task_error(exc),
                },
            )
            raise self.retry(exc=exc, countdown=3) from exc
        task = mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Answer extraction failed", "submission_id": submission_id},
            fallback_message=(
                "We couldn't extract the answers from this text. Please "
                "try again, or contact support if this continues."
            ),
        )
        _emit_task_failure(
            AuditAction.SUBMISSION_UPLOAD,
            task,
            exc,
            target_type="StudentSubmission",
            target_id=submission_id,
            metadata={"assignment_id": _task_assignment_id(task)},
        )
        raise


def _emit_task_failure(action, task, exc, *, target_type, target_id, metadata):
    """Error reference (owner OK, 2026-12-26): one FAILURE event for a
    background item that failed for good, under the item's stored trace_id
    (the `reference` tasks/status and session-results give), so a super
    admin finds it. The code is the one stored on the row; the class is that
    code's spec class, else PROVIDER for a recognised infra fault, else
    SYSTEM. Ids only in metadata; never the error's text."""
    if task is None:
        return
    code = task.reason_code or None
    try:
        spec = REASON_CODES.get(ReasonCode(code)) if code else None
    except ValueError:
        spec = None
    if spec is not None:
        error_class = spec.error_class
    elif classify_infra_error(exc) is not None:
        error_class = ErrorClass.PROVIDER
    else:
        error_class = ErrorClass.SYSTEM
    scope = trace_context(task.trace_id) if task.trace_id else nullcontext()
    with scope:
        emit(
            action,
            actor=task.requested_by,
            target_type=target_type,
            target_id=target_id,
            outcome=AuditOutcome.FAILURE,
            error_class=error_class,
            reason_code=code,
            metadata={key: value for key, value in metadata.items() if value},
        )


def _task_assignment_id(task):
    return str(task.assignment_id) if task and task.assignment_id else None


def _task_course_id(task):
    """The course of the task's assignment, when the row names one (a
    typed create's assignment is not saved until it succeeds)."""
    if task is None or not task.assignment_id:
        return None
    course_id = (
        Assignment.objects.filter(pk=task.assignment_id)
        .values_list("course_id", flat=True)
        .first()
    )
    return str(course_id) if course_id else None


def _grading_failure_error_class(exc):
    """FR-A-05's fixed taxonomy, applied to what grade_engine_async's except
    block actually sees. A coded failure (FR-A-06) and the two AI refusals
    (credits, plan: the user's to resolve, so USER; they used to be
    misfiled as MODEL, 08a §2.2) carry their own class. PROVIDER_FAILURE
    is the provider's fault when its cause is a recognised infra failure
    (timeout, rate limit, dropped connection, 5xx), and the model's when
    it is not (unusable output). A teacher who lost access to the course
    (H-38; uncoded) is the user's case. Any other recognised infra failure
    is the provider's, and anything else an unclassified system fault."""
    reason = reason_of(exc)
    if reason is not None:
        code = reason[0]
        if (
            code == ReasonCode.PROVIDER_FAILURE
            and classify_infra_error(exc.__cause__) is None
        ):
            return ErrorClass.MODEL
        return REASON_CODES[code].error_class
    if isinstance(exc, CourseNotReachableError):
        return ErrorClass.USER
    if classify_infra_error(exc) is not None:
        return ErrorClass.PROVIDER
    return ErrorClass.SYSTEM


def _grading_failure_reason_code(exc):
    """The reason recorded on GRADING_FAILED: a coded failure's own code
    (FR-A-06), or the audit-only COURSE_NOT_REACHABLE for H-38's uncoded
    refusal (N3). That one is for the trail only; the client is still told
    the plain "not found"."""
    if isinstance(exc, CodedError):
        return exc.reason_code
    if isinstance(exc, CourseNotReachableError):
        return ReasonCode.COURSE_NOT_REACHABLE
    return None


def _course_school_id(course):
    """The school a course belongs to, or None for a course in a teacher's
    own (individual) session."""
    session = course.session if course is not None else None
    return session.school_id if session is not None else None


def _unreachable_course_school_id(exc, submission):
    """H-38 N3: the school a refused run's GRADING_FAILED is filed under.
    For the reachability refusal only, it is the course's school: the
    teacher removed from it has none left, and the school must find the
    refusal in its own trail. Any other failure returns None, which keeps
    the emitter's rule (the actor's school)."""
    if not isinstance(exc, CourseNotReachableError):
        return None
    if not isinstance(submission, StudentSubmission):
        return None
    try:
        return _course_school_id(submission.assignment.course)
    except Exception as error:
        # Never let the audit's own lookup break the failure handling it
        # sits in: the event is then filed by the emitter's rule.
        logger.error(
            "The course's school could not be read for the refused grading "
            "of submission %s: %s",
            submission.id,
            type(error).__name__,
        )
        return None


def _audit_unreachable_course_refusal(teacher_id, assignment, processing_task_id=None):
    """H-38 N3: one GRADING_FAILED for a batch or an auto-grade refused as a
    whole because the teacher it would run as can no longer reach the
    course. No submission was reached, so the event is about the teacher.
    The actor is the tracked task's requester when the run has one, else
    SYSTEM (as grade_engine_async's own event). It is filed under the
    course's school: the removed teacher no longer has one. Ids only."""
    # The lookups are guarded: emit() never raises, and nothing here may
    # turn the refusal into a task failure. On an error the event is still
    # written with whatever was read before it: nothing if the requester
    # lookup failed (the system's, no school), or the requester alone if
    # only the school lookup failed (the emitter then files it under the
    # requester's own school, which is none for a removed teacher).
    actor = school_id = None
    try:
        task = get_processing_task_by_id(processing_task_id)
        actor = task.requested_by if task else None
        school_id = _course_school_id(assignment.course)
    except Exception as error:
        logger.error(
            "The requester or school could not be read for the refused "
            "grading of assignment %s: %s",
            assignment.id,
            type(error).__name__,
        )
    emit(
        AuditAction.GRADING_FAILED,
        actor=actor,
        request=None,
        target_type="CustomUser",
        target_id=teacher_id,
        outcome=AuditOutcome.FAILURE,
        error_class=ErrorClass.USER,
        reason_code=ReasonCode.COURSE_NOT_REACHABLE,
        school_id=school_id,
        metadata={
            "assignment_id": str(assignment.id),
            "task_id": str(processing_task_id) if processing_task_id else None,
        },
    )


def _finish_grading(processing_task_id, batch_id, submission):
    """End a paper's grading: the task's SUCCESS and the batch result.

    Runs in the transaction that saves the grade (owner, 2026-12-13), as
    _finish_assignment_upload does: a cancel before it stops the save, and one
    after it finds a finished task. A row marked failed while this worker was
    still running ends as finished too: the grade is there."""
    task = lock_processing_task_for_final_save(processing_task_id)
    if task and reopen_failed_task(task):
        note_saved_after_failure()
    update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.SUCCESS,
        meta={
            "step": "Completed",
            "submission_id": str(submission.id),
            "batch_id": str(batch_id) if batch_id else None,
        },
        finished=True,
        error="",
    )
    if batch_id:
        BatchUploadSession.objects.get(id=batch_id).update_result(
            f"Submission for {submission.student.get_full_name()}",
            "SUCCESS",
            batch_type=BatchUploadType.GRADE,
            submission_id=submission.id,
        )


@shared_task(
    bind=True,
    # Hard kill point for a hung grading run. The grading claim's staleness
    # window (students.services.GRADING_CLAIM_STALE_AFTER) is derived from
    # this, so a RUNNING claim older than that window is guaranteed
    # abandoned - the worker holding it has been killed - and reclaiming it
    # can never double-bill a still-live run. soft_time_limit fires 60s
    # earlier so the normal failure path (mark task failed, release the
    # claim, refund in-flight charges) gets a chance to run before SIGKILL.
    soft_time_limit=GRADING_TASK_TIME_LIMIT_SECONDS - 60,
    time_limit=GRADING_TASK_TIME_LIMIT_SECONDS,
    # E2E F8: a user's error is logged by Celery as expected (INFO), not
    # "raised unexpected" (ERROR); real faults are unchanged.
    throws=(ExpectedUserError,),
)
def grade_engine_async(
    self,
    user_id,
    submission_id,
    batch_id=None,
    processing_task_id=None,
    only_if_ungraded=False,
    scheduled_for=None,
    strictness=None,
):
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS, "submission_id": submission_id}
    saved = audited = False
    # Epic I-2 push 2: a level the request chose - in the message (a
    # scheduled run) or on the tracked task (grade-async, grade-all, a
    # queued batch item). Anything else is decided when the run starts.
    strictness = strictness or requested_strictness(processing_task_id)
    started_for = datetime.fromisoformat(scheduled_for) if scheduled_for else None

    def finish(graded):
        nonlocal saved
        _finish_grading(processing_task_id, batch_id, graded)
        saved = True

    try:
        ensure_task_not_cancelled(processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Retrieving submission"}
        )
        # FR-A-07 (S7c): if the batch already ran out of credits, stop here,
        # before any provider call (never charged).
        ensure_batch_has_credits(processing_task_id)
        self.update_state(state="PROGRESS", meta={"step": "Retrieving submission"})
        submission = StudentSubmission.objects.select_related("assignment").get(
            id=submission_id
        )

        # Clear scheduling info if it exists, but never a later schedule: a
        # second delivery of an older one would hide it from the teacher.
        scheduled_at = submission.scheduled_grading_at
        newer = started_for and scheduled_at and scheduled_at > started_for
        if not newer and (scheduled_at or submission.grading_task_name):
            # A run started early: the waiting message goes with the schedule,
            # or it would mark and charge again unseen. Not for a scheduled
            # run (beat still has to save that row), nor for an automatic one
            # that is about to skip this paper.
            early = scheduled_at and scheduled_at > timezone.now() and not started_for
            skips = only_if_ungraded and submission.graded_at is not None
            waiting = submission.grading_task_name if early and not skips else None
            submission.scheduled_grading_at = None
            submission.grading_task_name = None
            with transaction.atomic():
                submission.save(
                    update_fields=["scheduled_grading_at", "grading_task_name"]
                )
                if waiting:
                    PeriodicTask.objects.filter(name=waiting).delete()

        if (
            started_for
            and StudentSubmission.objects.filter(
                graded_since(started_for), pk=submission_id
            ).exists()
        ):
            raise SubmissionGradedMeanwhileError(
                f"Submission {submission.id} was graded after it was scheduled."
            )

        user = CustomUser.objects.get(id=user_id)
        # H-38, checked when the run starts, not only when it was requested:
        # a retry, a scheduled grading or a queued batch item must not grade
        # (or bill) for a teacher since removed from the course's school.
        # This is the one chokepoint every grading route, the scheduled
        # grading and the auto-grade beat go through. Merge-down of bundle 4
        # (SM ruling): Epic A keeps this coded refusal; beta's H-38 soft
        # return is intentionally not carried here. Ids only.
        # For a teacher the two halves agree; the reachable_courses half
        # keeps S7b's refusal of a non-teacher who isn't the course's teacher.
        if not teacher_may_reach(user, submission) or not (
            reachable_courses(user).filter(pk=submission.assignment.course_id).exists()
        ):
            logger.warning(
                "Grading refused (H-38): submission %s, user %s can no longer "
                "reach its course.",
                submission.id,
                user.id,
            )
            raise CourseNotReachableError()

        self.update_state(state="PROGRESS", meta={"step": "Grading"})
        update_processing_task(processing_task_id, meta={"step": "Grading"})
        ensure_task_not_cancelled(processing_task_id)
        # Epic A S4: the grade as stored before this run, for the
        # before/after on GRADING_COMPLETED.
        grade_before = history.snapshot(submission)
        # grade_engine performs the final (cancellation-guarded) save
        # itself; a second full save here would race formatted_grade_async's
        # write to the same row and clobber formatted_grade (H4).
        # H-215a: the flag is passed only when set.
        try:
            submission = grade_engine(
                user,
                submission,
                processing_task_id=processing_task_id,
                on_saved=finish,
                **({"only_if_ungraded": True} if only_if_ungraded else {}),
                **({"scheduled_for": started_for} if started_for else {}),
                **({"strictness": strictness} if strictness else {}),
            )
        except SubmissionGradingInProgressError as exc:
            if (
                self.request.retries >= GRADING_WAIT_TRIES
                or not last_claimed_by_a_cancelled_run(submission_id)
            ):
                raise
            # That run will save no grade: wait until it lets go of the paper,
            # then grade it. Nothing was called or charged yet.
            wait_processing_task(processing_task_id)
            try:
                raise self.retry(
                    exc=exc,
                    countdown=GRADING_WAIT_SECONDS,
                    max_retries=GRADING_WAIT_TRIES,
                ) from exc
            except Reject as unsent:
                # The queue is down, so nothing would run it: a failure.
                raise unsent.reason from unsent

        # It already says SUCCESS: this returns a hold no AI call used, once
        # the charge has settled.
        completed_task = mark_processing_task_success(processing_task_id)
        audited = True
        emit_grading_completed(
            submission,
            actor=completed_task.requested_by if completed_task else None,
            before=grade_before,
            task_id=processing_task_id,
        )
        return {
            "status": states.SUCCESS,
            "submission_id": submission_id,
            "message": "Grading completed successfully",
        }
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id,
            meta={"step": "Grading cancelled", "submission_id": submission_id},
        )
        raise
    except SubmissionGradedMeanwhileError:
        # H-215a: an automatic run (the due-date auto grading or the
        # teacher's scheduled batch) found the paper graded since it was
        # queued, or a second delivery of the same message found it graded
        # by the first. The grade already given stands: no AI call, no
        # charge. A clean skip, so SUCCESS.
        mark_processing_task_success(
            processing_task_id,
            meta={
                "step": "Skipped - already graded",
                "skipped": True,
                "submission_id": submission_id,
            },
        )
        if batch_id:
            skipped = StudentSubmission.objects.select_related("student").get(
                id=submission_id
            )
            BatchUploadSession.objects.get(id=batch_id).update_result(
                f"Submission for {skipped.student.get_full_name()}",
                "SUCCESS",
                batch_type=BatchUploadType.GRADE,
                submission_id=submission_id,
                note="already graded",
            )
        return {
            "status": states.SUCCESS,
            "submission_id": submission_id,
            "message": "This submission was already graded - run skipped.",
        }
    except Retry:
        raise
    except SubmissionGradingInProgressError:
        # C3: this is a redelivered/duplicate task racing a still-running
        # original - a clean skip, not a failure. Return SUCCESS so Celery
        # doesn't retry it and the user isn't shown an error for a run that
        # is, in fact, happening.
        #
        # Which tracked task to touch depends on WHO the duplicate is:
        #
        # * A Redis redelivery of the ORIGINAL's own message carries the
        #   same Celery task id and the same processing_task_id. The
        #   tracked row belongs to the run that holds the claim, so this
        #   execution must leave it alone: marking it SUCCESS+skipped here
        #   told the frontend "done" with no grade, and then the terminal-
        #   status guard blocked the original's real FAILURE from ever
        #   being recorded.
        # * A genuinely separate dispatch (a second grade-async click, or a
        #   task racing the synchronous grade view) has its own tracked
        #   row, which nobody else will finish - so it is closed here as a
        #   skip.
        #
        # A tracked row with no celery id yet is treated as this delivery's
        # own: attach_celery_task runs right after publish, so an unset id
        # means the row was created microseconds ago for this very message,
        # and leaving a row open is recoverable while closing the wrong one
        # is not.
        tracked = get_processing_task_by_id(processing_task_id)
        own_delivery = tracked is not None and (
            tracked.celery_task_id in (None, "", str(self.request.id))
        )
        if own_delivery:
            logger.info(
                "Redelivered grading task %s for submission %s skipped: the "
                "original delivery still holds the claim; tracked task %s "
                "left to it.",
                self.request.id,
                submission_id,
                processing_task_id,
            )
        else:
            mark_processing_task_success(
                processing_task_id,
                meta={
                    "step": "Skipped — already being graded",
                    "skipped": True,
                    "submission_id": submission_id,
                },
            )
        return {
            "status": states.SUCCESS,
            "submission_id": submission_id,
            "message": (
                "This submission is already being graded by another worker — "
                "duplicate run skipped."
            ),
        }
    except Exception as exc:
        if saved and (not processing_task_id or already_succeeded(processing_task_id)):
            # The grade is saved and the task finished: what went wrong after
            # that is ours to look at, not a failed grading.
            logger.error(
                "Grading task %s: an error after its grade was saved: %s",
                processing_task_id,
                describe_error_for_log(exc),
            )
            if not audited:
                # `submission` is the paper grade_engine saved.
                task = get_processing_task_by_id(processing_task_id)
                emit_grading_completed(
                    submission,
                    actor=task.requested_by if task else None,
                    before=grade_before,
                    task_id=processing_task_id,
                )
            raise
        fallback_message = (
            "We couldn't grade this submission. Please try again, or "
            "contact support if this continues."
        )
        task = mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Grading failed", "submission_id": submission_id},
            fallback_message=fallback_message,
        )
        emit(
            AuditAction.GRADING_FAILED,
            actor=task.requested_by if task else None,
            request=None,
            target_type="StudentSubmission",
            target_id=submission_id,
            outcome=AuditOutcome.FAILURE,
            error_class=_grading_failure_error_class(exc),
            reason_code=_grading_failure_reason_code(exc),
            school_id=_unreachable_course_school_id(exc, locals().get("submission")),
            metadata={
                "assignment_id": (
                    str(task.assignment_id) if task and task.assignment_id else None
                ),
                "submission_id": str(submission_id),
                "task_id": str(processing_task_id) if processing_task_id else None,
                "prompt_version": GRADING_ASSIGNMENT_PROMPT.version,
            },
        )
        if batch_id:
            session = BatchUploadSession.objects.get(id=batch_id)
            submission_obj = locals().get("submission")
            file_name = (
                f"Submission for {submission_obj.student.get_full_name()}"
                if isinstance(submission_obj, StudentSubmission)
                else f"Submission {submission_id}"
            )
            session.update_result(
                file_name,
                "FAILED",
                # Auto-grade and grade_batch_async dispatch with no tracked
                # task: the batch row is the only place the reason lands.
                error=(
                    task.error
                    if task
                    else describe_background_task_error(exc, fallback_message)
                ),
                batch_type=BatchUploadType.GRADE,
                submission_id=submission_id,
            )
        raise


def _reconcile_formatted_grade_numbers(formatted, submission):
    """
    Force the student-facing formatted grade's numbers to agree with the
    authoritative stored grade. GRADE_FORMATTER's prompt forbids altering
    numbers, but nothing else guarantees an LLM restatement got them right —
    and this text is shown directly to students with no other cross-check.
    The overall score sentence is rebuilt deterministically from the stored
    columns, and each per-question max_score is overwritten from the stored
    feedback JSON, and each question's student_answer copied from it.
    Purely corrective: unexpected shapes are left untouched.
    """
    if not isinstance(formatted, dict):
        return formatted

    summary = formatted.get("overall_performance_summary")
    if (
        isinstance(summary, dict)
        and submission.score is not None
        and submission.max_points
        and submission.score_percentage is not None
    ):
        summary["score_statement"] = (
            f"You scored {float(submission.score):g} out of "
            f"{float(submission.max_points):g} points, giving you a final "
            f"grade of {float(submission.score_percentage):.2f}%."
        )

    evaluations = (
        submission.feedback.get("question_evaluations", [])
        if isinstance(submission.feedback, dict)
        else []
    )
    authoritative = {
        ai_processor._question_number_key(ev.get("question_number")): ev
        for ev in evaluations
        if isinstance(ev, dict)
    }

    breakdown = formatted.get("question_by_question_breakdown")
    if isinstance(breakdown, list):
        for item in breakdown:
            if not isinstance(item, dict):
                continue
            ev = authoritative.get(
                ai_processor._question_number_key(item.get("question_number"))
            )
            # The student's own answer beside the question's feedback, from
            # the stored grading by question number, never from the AI's
            # restatement (owner, 2026-12-15, point 5). No matching
            # evaluation: no key, nothing guessed.
            if ev and "student_answer" in ev:
                item["student_answer"] = ev["student_answer"]
            else:
                item.pop("student_answer", None)
            if not ev:
                continue
            if "max_points" in ev:
                item["max_score"] = ev["max_points"]
            if "score_awarded" in item and "score_awarded" in ev:
                item["score_awarded"] = ev["score_awarded"]

    return formatted


def _task_actor(processing_task_id):
    """Who asked for this work (the processing task's requester), for a
    grade history entry; None when there is no task row."""
    if not processing_task_id:
        return None
    task = (
        BackgroundProcessingTask.objects.filter(pk=processing_task_id)
        .select_related("requested_by")
        .first()
    )
    return task.requested_by if task is not None else None


@shared_task(bind=True, throws=(ExpectedUserError,))
def format_grade(self, submission_id, prompt, processing_task_id=None):
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS, "submission_id": submission_id}
    try:
        ensure_task_not_cancelled(processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Retrieving submission"}
        )
        self.update_state(state="PROGRESS", meta={"step": "Retrieving submission"})

        submission = StudentSubmission.objects.get(id=submission_id)

        self.update_state(state="PROGRESS", meta={"step": "Formatting grade"})
        update_processing_task(processing_task_id, meta={"step": "Formatting grade"})
        ensure_task_not_cancelled(processing_task_id)
        # Feedback that fails, or that we cannot save, is not charged
        # (owner, 2026-12-13; NFR-CRD-04).
        with metered_unit(
            processing_task_id=metered_task_id(processing_task_id),
            reason="formatted feedback failed",
        ):
            # Each question's own strengths and areas for improvement, and
            # the old top-level lists rebuilt from them (owner, 2026-12-15).
            formatted_grade = with_question_feedback(
                ai_processor.formatted_grade(
                    submission.student,
                    prompt,
                    assignment_model=submission.assignment,
                    processing_task_id=processing_task_id,
                )
            )

            self.update_state(state="PROGRESS", meta={"step": "Saving formatted grade"})
            update_processing_task(
                processing_task_id, meta={"step": "Saving formatted grade"}
            )
            submission.formatted_grade = stamp_formatted_at(
                _reconcile_formatted_grade_numbers(formatted_grade, submission),
                prompt_version=GRADE_FORMATTER.version,
            )
            # Only its own field (BE-I-04): this row was read before a slow AI
            # call. A whole-row save would write the score and the label it
            # read back over a grading that landed meanwhile.
            with cancellable_final_save(processing_task_id):
                # Epic I-2 (owner Q4 A): the words this replaces, if any, go
                # to the history, read under the row lock (this task read
                # the row before its slow AI call, and took no lock).
                current = StudentSubmission.objects.select_for_update().get(
                    pk=submission.pk
                )
                if current.formatted_grade:
                    grade_history.record_replaced(
                        current,
                        replaced_by=ReplacedBy.FEEDBACK_REWORDED,
                        actor=_task_actor(processing_task_id),
                    )
                submission.save(update_fields=["formatted_grade"])
                # Epic E3 (owner Q6): new words replace the edits of the old.
                drop_feedback_edits(
                    submission, FeedbackWording.RELEASED, cause=CAUSE_REWRITTEN
                )

        self.update_state(
            state="PROGRESS", meta={"step": "Grade formatted successfully"}
        )
        mark_processing_task_success(
            processing_task_id,
            meta={
                "step": "Grade formatted successfully",
                "submission_id": str(submission.id),
            },
        )
        return {
            "status": states.SUCCESS,
            "submission_id": submission_id,
            "message": "Grade formatted successfully",
        }
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id,
            meta={"step": "Formatted grade generation cancelled"},
        )
        raise
    except Exception as exc:
        mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Formatted grade generation failed"},
            fallback_message=(
                "We couldn't generate the formatted grade for this "
                "submission. Please try again, or contact support if this "
                "continues."
            ),
        )
        raise


#: What a failed answer upload says (also a lost kept file's, B1b-5 SM Q3).
ANSWER_UPLOAD_FALLBACK = (
    "We couldn't process this submission upload. Please check "
    "the file and try again, or contact support if this "
    "continues."
)


def _finish_answer_upload(
    processing_task_id, session_id, file_name, assignment_id, submission, outcome
):
    """End an answer upload: the task's SUCCESS and the batch result.

    Runs in the transaction that saves the answers (owner, 2026-12-13), as
    _finish_assignment_upload does: a cancel before it stops the save, and one
    after it finds a finished task. A row marked failed while this worker was
    still running ends as finished too: the answers are there."""
    task = lock_processing_task_for_final_save(processing_task_id)
    if task and reopen_failed_task(task):
        note_saved_after_failure()
    update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.SUCCESS,
        meta={
            "step": "Answers extracted successfully",
            "submission_id": str(submission.id),
            "assignment_id": assignment_id,
            # F3 (S6c): true when this upload overwrote an existing ungraded
            # submission; S7a lifts it into the per-item result.
            "replaced_existing": bool(outcome.get("replaced_existing")),
        },
        finished=True,
        error="",
    )
    if session_id:
        BatchUploadSession.objects.get(id=session_id).update_result(
            file_name,
            "SUCCESS",
            batch_type=BatchUploadType.SUBMISSION,
            submission_id=submission.id,
        )


# soft/hard limits sized against ai_processor.services.PDFService.MAX_PAGE_COUNT
# (300) and ANSWERS_EXTRACTION_PAGES_PER_CHUNK (3) - see the comments on
# both for the real-endpoint timing this is derived from. Re-derive this
# alongside those two if either changes; it must stay safely under
# CELERY_BROKER_TRANSPORT_OPTIONS' visibility_timeout=3600s in settings.py.
@shared_task(
    bind=True,
    max_retries=3,
    soft_time_limit=2700,
    time_limit=3000,
    throws=(ExpectedUserError,),
)
def upload_answers_engine_async(
    self,
    assignment_id,
    file_payload,
    prompt,
    user_id,
    session_id=None,
    file_name=None,
    processing_task_id=None,
    word_waits=0,
):
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS}
    user = None
    saved = False
    outcome: dict = {}

    def finish(submission):
        nonlocal saved
        _finish_answer_upload(
            processing_task_id,
            session_id,
            file_name,
            assignment_id,
            submission,
            outcome,
        )
        saved = True

    try:
        ensure_task_not_cancelled(processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Retrieving requirements"}
        )
        self.update_state(state="PROGRESS", meta={"step": "Retrieving requirements"})

        assignment = Assignment.objects.get(id=assignment_id)
        user = CustomUser.objects.get(id=user_id)

        is_teacher = user.user_type == UserTypes.TEACHER

        self.update_state(
            state="PROGRESS", meta={"step": "Preparing submission content"}
        )
        update_processing_task(
            processing_task_id, meta={"step": "Preparing submission content"}
        )
        ensure_task_not_cancelled(processing_task_id)
        # B1b-5: a kept file is loaded and checked; an inline one (storage
        # down at the door, or sent before F4) is rebuilt as before.
        if is_kept(file_payload):
            uploaded_file, _ = open_upload(file_payload)
        else:
            uploaded_file = AssignmentProcessingService.rebuild_uploaded_file(
                file_payload
            )
        try:
            content = AssignmentProcessingService.prepare_ai_content(
                uploaded_file, prompt
            )
        except InvalidUploadFileError:
            # A coded file refusal (FR-A-06 S6b) goes on as itself, so the
            # item keeps its reason code.
            raise
        except ParseError as exc:
            # An unreadable or mislabelled file fails the same way on every
            # attempt: a final refusal (UPLOAD_REFUSALS), never a retry.
            raise InvalidUploadFileError(exc.detail) from exc

        self.update_state(state="PROGRESS", meta={"step": "Extracting answers"})
        update_processing_task(processing_task_id, meta={"step": "Extracting answers"})
        ensure_task_not_cancelled(processing_task_id)
        # FR-A-07 (S7c): stop before the billed extraction if the batch
        # already ran out of credits.
        ensure_batch_has_credits(processing_task_id)
        submission = upload_answers_engine(
            assignment=assignment,
            content=content,
            request_user=user,
            is_proxy_upload=is_teacher,
            processing_task_id=processing_task_id,
            file_name=file_name or getattr(uploaded_file, "name", None),
            upload_outcome=outcome,
            on_saved=finish,
        )

        # It already says SUCCESS: this lets go of the kept file and of a hold
        # no AI call used, once the charge has settled.
        mark_processing_task_success(processing_task_id)
        return {
            "status": states.SUCCESS,
            "submission_id": str(submission.id),
            "message": "Answers extracted successfully",
        }

    except TaskCancelledError as exc:
        mark_processing_task_cancelled(
            processing_task_id,
            meta={
                "step": "Answer extraction cancelled",
                "assignment_id": assignment_id,
            },
        )
        if session_id:
            session = BatchUploadSession.objects.get(id=session_id)
            session.update_result(file_name, "CANCELLED", error=str(exc))
        raise
    except UPLOAD_REFUSALS as exc:
        # A refusal is a final answer about THIS upload (no student to
        # attach it to; the student is locked out of the assignment), not
        # a transient fault - retrying it three times would only re-bill
        # the extraction. Recorded with their user-facing message (never a
        # credit refusal's internal text) and reported as a non-retried
        # failure.
        # H-180: a STUDENT reads the fixed sentence, never the gate's own
        # text (the balance and the estimate); a teacher keeps the old one.
        shown = exc
        if isinstance(exc, InsufficientCreditsError) and (
            getattr(user, "user_type", None) == UserTypes.STUDENT
        ):
            log_refusal(logger, f"Background task {processing_task_id}", exc)
            shown = StudentUploadNotProcessedError(STUDENT_UPLOAD_NOT_PROCESSED)
        message = describe_background_task_error(shown)
        task = mark_processing_task_failure(
            processing_task_id,
            shown,
            # The code on the tracked row too, for the one who polls (H-133).
            meta={
                "step": "Submission refused",
                "assignment_id": assignment_id,
                **_refusal_code(exc),
            },
        )
        if session_id:
            session = BatchUploadSession.objects.get(id=session_id)
            session.update_result(
                file_name, "FAILED", error=task.error if task else message
            )
        return {"status": states.FAILURE, "message": message, **_refusal_code(exc)}
    except KeptFileLost as exc:
        # B1b-5 (SM Q3): the kept file is gone or corrupt. No retry can
        # succeed, so the item fails at once, with the usual text and no
        # code (a retry is then refused: the file isn't kept).
        task = mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Answer extraction failed", "assignment_id": assignment_id},
            fallback_message=ANSWER_UPLOAD_FALLBACK,
        )
        if session_id:
            session = BatchUploadSession.objects.get(id=session_id)
            session.update_result(
                file_name, "FAILED", error=task.error if task else None
            )
        return {"status": states.FAILURE, "message": ANSWER_UPLOAD_FALLBACK}
    except Exception as exc:
        if isinstance(exc, WordConversionBusy):
            # No Word conversion slot (PLAN §4.1): not a failure, sent again
            # later; past the cap, a failure like any other (uncharged: no
            # AI call has run).
            _wait_for_a_word_slot(self, exc, word_waits)
        if saved and (not processing_task_id or already_succeeded(processing_task_id)):
            # The answers are saved and the task finished: what went wrong
            # after that is ours to look at. It isn't a failed upload, and a
            # retry would read, count and charge the file again.
            logger.error(
                "Answer upload task %s: an error after its answers were saved: %s",
                processing_task_id,
                describe_error_for_log(exc),
            )
            raise
        # Slot waits are counted apart from failure retries (max_retries).
        failure_retries = self.request.retries - word_waits
        if (
            not isinstance(exc, WordConversionBusy)
            and failure_retries < self.max_retries
        ):
            # Not a failure yet. Marking FAILURE here (as this used to)
            # made the tracked row terminal, so the retry's own success
            # could never be recorded - the UI showed a failed upload for
            # a submission that had in fact been created.
            update_processing_task(
                processing_task_id,
                meta={
                    "step": (f"Retrying ({failure_retries + 1}/{self.max_retries})"),
                    "last_error": describe_background_task_error(exc),
                },
            )
            raise self.retry(
                exc=exc, countdown=3, max_retries=self.max_retries + word_waits
            ) from exc

        task = mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Answer extraction failed", "assignment_id": assignment_id},
            fallback_message=ANSWER_UPLOAD_FALLBACK,
        )
        _emit_task_failure(
            AuditAction.SUBMISSION_UPLOAD,
            task,
            exc,
            target_type="Assignment",
            target_id=assignment_id,
            metadata={"assignment_id": str(assignment_id)},
        )
        if session_id:
            session = BatchUploadSession.objects.get(id=session_id)
            # The classified, user-safe message - never the raw exception.
            session.update_result(
                file_name, "FAILED", error=task.error if task else None
            )
        raise exc


def _wait_for_a_word_slot(task, exc, word_waits):
    """Send an upload task again 30-60 s later when no Word conversion slot
    came free (200 greenlets, 2 slots: PLAN §4.1), up to
    WORD_CONVERT_MAX_SLOT_WAITS times. Counted in its own `word_waits`
    kwarg, not against max_retries. Returns past the cap (the caller fails
    the item)."""
    if word_waits >= settings.WORD_CONVERT_MAX_SLOT_WAITS:
        return
    raise task.retry(
        exc=exc,
        countdown=random.uniform(30, 60),  # nosec B311 - jitter only
        # Celery reads max_retries=None as "the task's own limit", so the
        # wait is allowed explicitly: one more than the tries so far.
        max_retries=task.request.retries + 1,
        kwargs={**task.request.kwargs, "word_waits": word_waits + 1},
    ) from exc


#: How a formatting task ends when the result it worded is no longer the
#: row's. A success: nothing went wrong. It names no score.
FORMATTED_GRADE_SUPERSEDED = "Superseded by a newer grade; nothing written"


@shared_task(throws=(ExpectedUserError,))
def formatted_grade_async(
    submission_id, user_prompt, processing_task_id=None, result_stamp=None
):
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS, "submission_id": submission_id}
    saved = False
    try:
        ensure_task_not_cancelled(processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Formatting grade"}
        )
        submission = StudentSubmission.objects.get(id=submission_id)
        # Feedback that fails, or that we cannot save, is not charged
        # (owner, 2026-12-13; NFR-CRD-04).
        with metered_unit(
            processing_task_id=metered_task_id(processing_task_id),
            reason="formatted feedback failed",
        ):
            # Each question's own strengths and areas for improvement, and
            # the old top-level lists rebuilt from them (owner, 2026-12-15).
            formatted_grade = with_question_feedback(
                ai_processor.formatted_grade(
                    submission.student,
                    user_prompt,
                    assignment_model=submission.assignment,
                    processing_task_id=processing_task_id,
                )
            )
            with cancellable_final_save(processing_task_id):
                # The prompt was built from the grading result as it was when
                # this task was queued, and the AI call takes seconds. If the
                # row holds another result by now (a regrade, a teacher's
                # manual grade), this wording is of a result that is gone:
                # write nothing. The row lock holds a grade being saved at
                # this moment back until this has written, or lets it finish
                # first. A message with no stamp was queued before H-145 and
                # writes as it always did.
                #
                # H-279: a task queued for a held re-grade carries the held
                # result's stamp. While the result is held its wording goes into
                # the held result, never over the released text; once approved
                # the released stamp is that stamp, and it writes the row.
                row = (
                    StudentSubmission.objects.select_for_update()
                    .only(
                        "graded_at",
                        "regraded_at",
                        "pending_result",
                        "pending_graded_at",
                    )
                    .get(id=submission_id)
                )
                for_held = (
                    result_stamp is not None
                    and grading_result_stamp(row) != result_stamp
                    and row.pending_result is not None
                    and held_result_stamp(row) == result_stamp
                )
                superseded = (
                    result_stamp is not None
                    and not for_held
                    and grading_result_stamp(row) != result_stamp
                )
                if for_held:
                    # Epic I-2 (owner Q4 A): held words being reworded go to
                    # the history first (a first wording replaces nothing).
                    if row.pending_result.get("formatted_grade"):
                        grade_history.record_replaced(
                            StudentSubmission.objects.get(pk=row.pk),
                            held=True,
                            replaced_by=ReplacedBy.FEEDBACK_REWORDED,
                            held_outcome=HeldOutcome.WORDS_REWRITTEN_WHILE_HELD,
                            actor=_task_actor(processing_task_id),
                        )
                    submission.pending_result = row.pending_result
                    worded = stamp_formatted_at(
                        _reconcile_formatted_grade_numbers(
                            formatted_grade, held_view(submission)
                        ),
                        prompt_version=GRADE_FORMATTER.version,
                    )
                    row.pending_result = {
                        **row.pending_result,
                        "formatted_grade": str(worded),
                    }
                    row.save(update_fields=["pending_result"])
                    # Epic E3 (owner Q6): new words for the held result
                    # replace any edits made on its old ones.
                    drop_feedback_edits(
                        row, FeedbackWording.HELD, cause=CAUSE_REWRITTEN
                    )
                elif not superseded:
                    # Epic I-2 (owner Q4 A): the words this rewrite replaces
                    # (none at a first wording) go to the history first.
                    current = StudentSubmission.objects.get(pk=row.pk)
                    if current.formatted_grade:
                        grade_history.record_replaced(
                            current,
                            replaced_by=ReplacedBy.FEEDBACK_REWORDED,
                            actor=_task_actor(processing_task_id),
                        )
                    # The numbers as the row holds them now, under the lock: a
                    # held result approved during the AI call is this result.
                    submission.refresh_from_db(
                        fields=["score", "score_percentage", "max_points", "feedback"]
                    )
                    submission.formatted_grade = stamp_formatted_at(
                        _reconcile_formatted_grade_numbers(formatted_grade, submission),
                        prompt_version=GRADE_FORMATTER.version,
                    )
                    submission.save(update_fields=["formatted_grade"])
                    # Epic E3 (owner Q6): the new words replace the teacher's
                    # edits of the old ones (refresh-feedback asked first).
                    drop_feedback_edits(
                        submission, FeedbackWording.RELEASED, cause=CAUSE_REWRITTEN
                    )
                # A superseded run is charged too: the AI did its work.
                message = (
                    FORMATTED_GRADE_SUPERSEDED
                    if superseded
                    else "Grade formatted successfully"
                )
                # With the save, or not at all (owner, 2026-12-13).
                finish_saved_task(
                    processing_task_id,
                    {"step": message, "submission_id": str(submission.id)},
                )
            saved = True

        # It already says SUCCESS: this returns a hold no AI call used.
        mark_processing_task_success(processing_task_id)
        return {
            "status": states.SUCCESS,
            "submission_id": submission_id,
            "message": message,
        }
    except TaskCancelledError:
        mark_processing_task_cancelled(
            processing_task_id,
            meta={"step": "Formatted grade generation cancelled"},
        )
        raise
    except TaskAlreadyFinishedError:
        return {"status": states.SUCCESS, "submission_id": submission_id}
    except Exception as exc:
        if log_error_after_save(processing_task_id, saved, exc):
            raise
        mark_processing_task_failure(
            processing_task_id,
            exc,
            meta={"step": "Formatted grade generation failed"},
            fallback_message=(
                "We couldn't generate the formatted grade for this "
                "submission. Please try again, or contact support if this "
                "continues."
            ),
        )
        raise


def _finish_assignment_upload(processing_task_id, session_id, file_name, outcome):
    """End an assignment upload: the task's SUCCESS and the batch result.

    Runs in the transaction that saves the assignment (owner, 2026-12-13), so
    no cancel or crash can come between them: a cancel before it stops the
    save, and one after it finds a finished task.

    A row marked failed while this worker was still running (a status check
    can do that) ends as finished too: the assignment is there."""
    task = lock_processing_task_for_final_save(processing_task_id)
    if task and reopen_failed_task(task):
        note_saved_after_failure()
    update_processing_task(
        processing_task_id,
        status=BackgroundTaskStatus.SUCCESS,
        meta={
            "step": (
                "This file was already uploaded; the existing assignment was kept"
                if outcome.already_uploaded
                else "Assignment uploaded successfully"
            ),
            "assignment_id": str(outcome.assignment.id),
            "file_name": file_name,
            "already_uploaded": outcome.already_uploaded,
        },
        finished=True,
        error="",
    )
    if session_id:
        BatchUploadSession.objects.get(id=session_id).update_result(
            file_name,
            "SUCCESS",
            batch_type=BatchUploadType.ASSIGNMENT,
            assignment_id=outcome.assignment.id,
        )


@shared_task(
    bind=True,
    max_retries=3,
    soft_time_limit=1800,
    time_limit=2100,
    throws=(ExpectedUserError,),
)
def upload_assignment_async(
    self,
    *,
    user_id,
    course_id,
    session_id=None,
    file_payload=None,
    prompt_text=None,
    file_name=None,
    processing_task_id=None,
    category_id=None,
    word_waits=0,
):
    if already_succeeded(processing_task_id):
        return {"status": states.SUCCESS}
    finish = partial(
        _finish_assignment_upload, processing_task_id, session_id, file_name
    )
    try:
        ensure_task_not_cancelled(processing_task_id)
        mark_processing_task_started(
            processing_task_id, meta={"step": "Loading assignment context"}
        )

        user = CustomUser.objects.get(id=user_id)
        course = reachable_courses(user).get(id=course_id)
        # Epic E2 (Q3): the category the request checked, carried through.
        from assignments.category_fields import upload_category_for_task

        category = upload_category_for_task(course, category_id)

        update_processing_task(
            processing_task_id, meta={"step": "Preparing assignment content"}
        )
        ensure_task_not_cancelled(processing_task_id)
        # B1b-5: a kept file is loaded and checked (its row's digest); an
        # inline one is rebuilt and digested as before.
        if is_kept(file_payload):
            uploaded_file, digest = open_upload(file_payload)
        else:
            uploaded_file = AssignmentProcessingService.rebuild_uploaded_file(
                file_payload
            )
            digest = sha256_of_upload_payload(file_payload)
        # Checks the file, extracts and saves it with its charges refunded if
        # it fails, and answers a file this course already has an assignment
        # for with that assignment instead of extracting it again.
        outcome = upload_assignment_file(
            user,
            uploaded_file,
            prompt_text,
            course=course,
            **({"category": category} if category else {}),
            sha256=digest,
            processing_task_id=processing_task_id,
            on_saved=finish,
        )
        if outcome.already_uploaded:
            with transaction.atomic():
                finish(outcome)

        # It already says SUCCESS: this lets go of the kept file and of a hold
        # no AI call used, once the charge has settled.
        mark_processing_task_success(processing_task_id)
        return {
            "status": states.SUCCESS,
            "assignment_id": str(outcome.assignment.id),
            "already_uploaded": outcome.already_uploaded,
            "message": "Assignment uploaded successfully",
        }

    except TaskCancelledError as exc:
        mark_processing_task_cancelled(
            processing_task_id,
            meta={"step": "Assignment upload cancelled", "file_name": file_name},
        )
        processing_task = get_processing_task_by_id(processing_task_id)
        cleanup_cancelled_task_artifacts(processing_task)
        session = BatchUploadSession.objects.get(id=session_id)
        session.update_result(file_name, "CANCELLED", error=str(exc))
        raise
    except Exception as e:
        if isinstance(e, WordConversionBusy):
            _wait_for_a_word_slot(self, e, word_waits)
        if already_succeeded(processing_task_id):
            # The assignment is saved and the upload finished: what went wrong
            # after that is ours to look at, not a failed upload.
            logger.error(
                "Assignment upload task %s: an error after its assignment was "
                "saved: %s",
                processing_task_id,
                describe_error_for_log(e),
            )
            raise
        fallback_message = (
            "We couldn't upload and save this assignment. Please check "
            "the file and try again, or contact support if this "
            "continues."
        )
        mark_processing_task_failure(
            processing_task_id,
            e,
            meta={"step": "Assignment upload failed", "file_name": file_name},
            fallback_message=fallback_message,
        )

        # H-219: the tracked row's own sentence, never the error's text.
        session = BatchUploadSession.objects.get(id=session_id)
        session.update_result(
            file_name,
            "FAILED",
            error=describe_background_task_error(e, fallback_message),
        )
        raise


def _refuse_batch_without_rubric(assignment, submissions, session, actor):
    """
    The run-time RUBRIC_MISSING check for a scheduled or automatic batch
    (S6d): the rubric was there when grading was scheduled (the route
    checks) but is gone now. Nothing is dispatched, claimed or charged.
    Each ungraded submission becomes a refused tracked item in S7a's
    per-item shape (item_index 1..n, reason_code RUBRIC_MISSING), is
    recorded FAILED in the batch's legacy results as a failed tracked
    item also is, and is audited with its code (the SM's ruling on
    S6d x S7a).
    """
    refusal = RubricMissingError()
    for item_index, submission in enumerate(submissions, start=1):
        item = None
        if actor is not None:
            item = record_refused_item(
                requested_by=actor,
                task_type=BackgroundTaskType.BATCH_SUBMISSION_GRADING,
                error=refusal,
                batch_session=session,
                assignment=assignment,
                submission=submission,
                file_name=f"Submission for {submission.student.get_full_name()}",
                item_index=item_index,
            )
        if session is not None:
            session.update_result(
                f"Submission for {submission.student.get_full_name()}",
                "FAILED",
                error=str(refusal),
                batch_type=BatchUploadType.GRADE,
                submission_id=submission.id,
            )
        emit(
            AuditAction.GRADING_FAILED,
            actor=actor,
            request=None,
            target_type="StudentSubmission",
            target_id=submission.id,
            outcome=AuditOutcome.FAILURE,
            error_class=REASON_CODES[ReasonCode.RUBRIC_MISSING].error_class,
            reason_code=ReasonCode.RUBRIC_MISSING,
            metadata={
                "assignment_id": str(assignment.id),
                "submission_id": str(submission.id),
                "task_id": str(item.id) if item is not None else None,
                "prompt_version": GRADING_ASSIGNMENT_PROMPT.version,
            },
        )
    logger.warning(
        "Grading of assignment %s refused at run time: RUBRIC_MISSING "
        "(%d submission(s) not dispatched).",
        assignment.id,
        len(submissions),
    )


@shared_task(bind=True, max_retries=3, throws=(ExpectedUserError,))
def grade_batch_async(
    self,
    user_id,
    assignment_id,
    batch_id=None,
    processing_task_id=None,
    strictness=None,
):
    submissions = StudentSubmission.objects.filter(
        assignment_id=assignment_id, graded_at__isnull=True
    )

    # Clear assignment-level scheduling info and create BatchUploadSession if missing
    # H-38: refuse the whole batch up front when the requester can no longer
    # reach the course (grade_engine_async also refuses each item).
    batch_user = CustomUser.objects.filter(id=user_id).first()
    batch_assignment = (
        Assignment.objects.select_related("course").filter(id=assignment_id).first()
    )
    if (
        batch_user is not None
        and batch_assignment is not None
        and not teacher_may_reach(batch_user, batch_assignment)
    ):
        logger.warning(
            "Batch grading refused (H-38): assignment %s, user %s can no longer "
            "reach its course.",
            assignment_id,
            user_id,
        )
        _audit_unreachable_course_refusal(
            batch_user.id, batch_assignment, processing_task_id
        )
        return COURSE_NOT_FOUND

    try:
        assignment = Assignment.objects.get(id=assignment_id)
        if assignment.scheduled_grading_at or assignment.grading_task_name:
            assignment.scheduled_grading_at = None
            assignment.grading_task_name = None
            assignment.save(update_fields=["scheduled_grading_at", "grading_task_name"])

        if not batch_id and submissions.exists():
            user = CustomUser.objects.get(id=user_id)
            session = BatchUploadSession.objects.create(
                teacher=user,
                course=assignment.course,
                task_type=BatchUploadType.GRADE,
                total_files=submissions.count(),
            )
            batch_id = str(session.id)
    except Exception as e:
        # H-219: class and frames, never the text (H-209's form).
        logger.error(
            "Failed to clear scheduling info or create session: assignment=%s %s",
            assignment_id,
            describe_error_for_log(e),
        )

    # S6d x S7a (the SM's ruling): the run-time RUBRIC_MISSING re-check
    # (the rubric was removed after scheduling) comes before any item is
    # dispatched. Each submission is recorded as a refused tracked item in
    # S7a's per-item shape, with no AI call, claim or charge.
    batch_assignment = Assignment.objects.filter(id=assignment_id).first()
    if batch_assignment is not None and rubric_missing(batch_assignment.questions):
        _refuse_batch_without_rubric(
            batch_assignment,
            list(submissions.select_related("student")),
            (
                BatchUploadSession.objects.filter(id=batch_id).first()
                if batch_id
                else None
            ),
            CustomUser.objects.filter(id=user_id).first(),
        )
        return "Refused: RUBRIC_MISSING"

    ensure_task_not_cancelled(processing_task_id)
    if submissions.exists():
        # With no session (its creation failed above, and was logged) the
        # items are still tracked, just not grouped: grading is never dropped.
        _dispatch_tracked_grading(
            CustomUser.objects.get(id=user_id),
            Assignment.objects.get(id=assignment_id),
            submissions,
            (
                BatchUploadSession.objects.filter(id=batch_id).first()
                if batch_id
                else None
            ),
            only_if_ungraded=True,
            # Epic I-2 push 2: a level chosen when the run was scheduled.
            strictness=strictness,
        )


def _dispatch_tracked_grading(
    teacher,
    assignment,
    submissions,
    session,
    only_if_ungraded=False,
    first_index=1,
    *,
    request=None,
    batch_id=None,
    adopt=(),
    strictness=None,
):
    """Grade each submission as a tracked batch item, as grade-all does
    (FR-A-07 S7a): the session then answers in session-results' per-item
    shape, with codes, instead of the legacy results list. Items are
    numbered from first_index (1 unless a retry continues a session) in
    dispatch order.

    H-215a: the automatic paths pass only_if_ungraded=True, so a paper
    graded after it was queued is skipped when its run starts. It is sent
    only when set, so the other callers' messages are unchanged.

    Epic B1b-6 (08b §1.4, NOTES §6.2): the one dispatch path. grade-all's
    view passes its `request` (for the audit row) and its own `batch_id`
    (the session's id as the view always sent it). Returns one
    (processing_task, async result or None) pair per paper, in order.

    With BILLING_HOLDS_ENABLED on and a wallet to bill, the papers form one
    BATCH_GRADING job: the papers that fit are held and launched after
    commit, the rest wait (None). `adopt` are an H-215a retry's reset
    items, joined to the new job ahead of the new papers. With the flag off
    (or no wallet) every paper is launched as before."""
    # B1b-9: not while draining (new work runs flag-off).
    if holds_for_new_work():
        from billing import batch_queue

        wallet = batch_queue.wallet_of(teacher)
        if wallet is not None:
            return _dispatch_as_batch_job(
                wallet,
                teacher,
                assignment,
                submissions,
                session,
                only_if_ungraded,
                first_index,
                request,
                adopt,
                strictness,
            )
    pairs = []
    for item_index, submission in enumerate(submissions, start=first_index):
        processing_task = create_processing_task(
            requested_by=teacher,
            task_type=BackgroundTaskType.BATCH_SUBMISSION_GRADING,
            batch_session=session,
            assignment=assignment,
            submission=submission,
            file_name=f"Submission for {submission.student.get_full_name()}",
            meta={"step": "Queued for batch grading", **strictness_meta(strictness)},
            item_index=item_index,
        )
        task = _launch_tracked_grading(
            teacher,
            assignment,
            submission,
            session,
            processing_task,
            only_if_ungraded,
            request=request,
            batch_id=batch_id,
        )
        pairs.append((processing_task, task))
    return pairs


def _dispatch_as_batch_job(
    wallet,
    teacher,
    assignment,
    submissions,
    session,
    only_if_ungraded,
    first_index,
    request,
    adopt,
    strictness=None,
):
    """The flag-on batch (plan 08 §3.7): one job, k papers held and launched
    on commit, the rest waiting."""
    from billing import batch_queue

    papers = list(submissions)
    launched = {}
    with transaction.atomic():
        rows = list(adopt)
        for item_index, submission in enumerate(papers, start=first_index):
            rows.append(
                create_processing_task(
                    requested_by=teacher,
                    task_type=BackgroundTaskType.BATCH_SUBMISSION_GRADING,
                    batch_session=session,
                    assignment=assignment,
                    submission=submission,
                    file_name=f"Submission for {submission.student.get_full_name()}",
                    meta={
                        "step": "Queued for batch grading",
                        **strictness_meta(strictness),
                    },
                    item_index=item_index,
                )
            )
        if not rows:
            return []
        representative = rows[0].submission
        job = batch_queue.open_batch_job(
            wallet=wallet,
            teacher=teacher,
            assignment=assignment,
            n=len(rows),
            representative=representative,
            meta={"only_if_ungraded": bool(only_if_ungraded)},
        )
        BackgroundProcessingTask.objects.filter(pk__in=[r.pk for r in rows]).update(
            job=job
        )
        for row in rows:
            _audit_grading_requested(teacher, assignment, row, request)
        claimed = batch_queue.start_batch(job, rows)
        claimed_ids = [row.pk for row in claimed]

        def _launch():
            launched.update(launch_batch_items(claimed_ids, raise_outage=True))

        transaction.on_commit(_launch)
    return [(row, launched.get(row.pk)) for row in rows]


def launch_batch_items(item_ids, *, raise_outage=False):
    """Send held batch papers' messages, in order, after commit (at the
    batch's start and at promotion). Returns {item id: async result}.

    As the flag-off loop, the first launch that fails stops the rest: the
    launcher marks that paper FAILURE, and the papers not yet sent are marked
    FAILURE with the same error, so each returns its hold (D6-c) and an
    H-215a retry reuses them. raise_outage (the batch's start) re-raises the
    error, as the flag-off loop does, so auto-grade retries the outage."""
    rows = BackgroundProcessingTask.objects.filter(pk__in=item_ids).select_related(
        "job", "submission", "batch_session"
    )
    by_pk = {row.pk: row for row in rows}
    results = {}
    for position, item_id in enumerate(item_ids):
        row = by_pk.get(item_id)
        if row is None:
            continue
        try:
            results[item_id] = _launch_batch_item(row)
        except Exception as exc:  # the launcher marked this paper FAILURE
            for rest in item_ids[position + 1 :]:
                mark_processing_task_failure(rest, exc)
            logger.error(
                "Batch paper %s was not launched: %s",
                row.pk,
                describe_error_for_log(exc),
            )
            if raise_outage:
                raise
            break
    return results


def _launch_batch_item(row):
    job = row.job
    only_if_ungraded = bool((job.meta or {}).get("only_if_ungraded")) if job else False
    flag = {"only_if_ungraded": True} if only_if_ungraded else {}
    return launch_processing_task(
        grade_engine_async,
        row,
        str(row.requested_by_id),
        str(row.submission_id),
        batch_id=str(row.batch_session_id) if row.batch_session_id else None,
        **flag,
    )


def _audit_grading_requested(teacher, assignment, processing_task, request=None):
    emit(
        AuditAction.GRADING_REQUESTED,
        actor=teacher,
        **({"request": request} if request is not None else {}),
        target_type="StudentSubmission",
        target_id=processing_task.submission_id,
        outcome=AuditOutcome.SUCCESS,
        metadata={
            "assignment_id": str(assignment.id),
            "submission_id": str(processing_task.submission_id),
            "task_id": str(processing_task.id),
            "task_type": BackgroundTaskType.BATCH_SUBMISSION_GRADING,
        },
    )


def _launch_tracked_grading(
    teacher,
    assignment,
    submission,
    session,
    processing_task,
    only_if_ungraded,
    *,
    request=None,
    batch_id=None,
):
    """Launch one tracked item's grading and audit the request. A broker
    outage leaves the item FAILURE with no celery id (the launcher)."""
    flag = {"only_if_ungraded": True} if only_if_ungraded else {}
    if batch_id is None:
        batch_id = str(session.id) if session else None
    task = launch_processing_task(
        grade_engine_async,
        processing_task,
        str(teacher.id),
        str(submission.id),
        batch_id=batch_id,
        **flag,
    )
    emit(
        AuditAction.GRADING_REQUESTED,
        actor=teacher,
        **({"request": request} if request is not None else {}),
        target_type="StudentSubmission",
        target_id=submission.id,
        outcome=AuditOutcome.SUCCESS,
        metadata={
            "assignment_id": str(assignment.id),
            "submission_id": str(submission.id),
            "task_id": str(processing_task.id),
            "task_type": BackgroundTaskType.BATCH_SUBMISSION_GRADING,
        },
    )
    logger.info("Grading queued: submission=%s", submission.id)
    return task


#: H-215a: the outages auto_grade_due_assignment retries: the database,
#: and the broker (the launcher's wrapper and the raw classes it wraps).
AUTO_GRADE_TRANSIENT_ERRORS = (
    DatabaseOperationalError,
    InterfaceError,
    ProcessingTemporarilyUnavailable,
    *BROKER_UNAVAILABLE_ERRORS,
)
AUTO_GRADE_MAX_RETRIES = 5


def _auto_grade_retry_countdown(retries):
    """60 s doubling to 15 min, plus up to 30 s so retries spread out."""
    return min(60 * 2**retries, 900) + random.randint(0, 30)  # nosec B311


def _papers_not_yet_sent(ungraded_submissions, session):
    """H-215a: on a retry, the papers whose dispatch never reached the
    broker. A tracked item with a celery id was queued and is left alone
    (queued, running, finished, or failed in the pipeline, which is not
    this task's to retry); a paper whose dispatch failed has none. Items
    with no paper are left out: NOT IN over a NULL would match nothing."""
    reached = (
        BackgroundProcessingTask.objects.filter(
            batch_session=session, submission_id__isnull=False
        )
        .exclude(celery_task_id__isnull=True)
        .exclude(celery_task_id="")
        .values("submission_id")
    )
    # B1b-6: a paper waiting in a queued batch job was dispatched too (it
    # has no message until its job is promoted). Only flag-on rows wait.
    waiting = BackgroundProcessingTask.objects.filter(
        batch_session=session,
        submission_id__isnull=False,
        job__isnull=False,
        status=BackgroundTaskStatus.PENDING,
        hold_state__isnull=True,
    ).values("submission_id")
    return ungraded_submissions.exclude(id__in=reached).exclude(id__in=waiting)


def _relaunch_failed_dispatches(teacher, assignment, papers, session, collect=None):
    """H-215a, on a retry: a paper whose dispatch failed gets its own item
    back, reset in place and launched again, so the row keeps one item per
    paper (the teacher reads "3 / 3", with no failure line for a paper
    graded later). Returns the papers that have no such item and need a
    new one.

    The reset is one conditional UPDATE on the item still FAILURE with no
    celery id, so a run that lost a race to another (a duplicate delivery
    of this retry) launches nothing. Only one such item can exist per
    paper in a row a retry reads: a paper gets a new item only when it has
    none, and the run-time RUBRIC_MISSING refusal, which records refused
    items for every ungraded paper, ends the task without a retry. The
    highest index is taken all the same."""
    reused = []
    for submission in papers:
        item = (
            BackgroundProcessingTask.objects.filter(
                batch_session=session,
                submission=submission,
                status=BackgroundTaskStatus.FAILURE,
                celery_task_id__isnull=True,
            )
            .order_by("-item_index")
            .first()
        )
        if item is None:
            continue
        reused.append(submission.id)
        reset = BackgroundProcessingTask.objects.filter(
            pk=item.pk,
            status=BackgroundTaskStatus.FAILURE,
            celery_task_id__isnull=True,
        ).update(
            status=BackgroundTaskStatus.PENDING,
            retry_count=F("retry_count") + 1,
            reason_code="",
            error="",
            started_at=None,
            finished_at=None,
            updated_at=timezone.now(),
        )
        if not reset:
            continue
        item.refresh_from_db()
        if collect is not None:
            # B1b-6 (Q10): flag on, the item joins this retry's new batch
            # job; its old job keeps its numbers (billing.holds.detach_item).
            from billing.holds import detach_item

            collect.append(detach_item(item))
            continue
        _launch_tracked_grading(
            teacher, assignment, submission, session, item, only_if_ungraded=True
        )
    return papers.exclude(id__in=reused)


@shared_task(
    bind=True,
    name="assignments.tasks.auto_grade_due_assignment",
    throws=(ExpectedUserError,),
)
def auto_grade_due_assignment(self, assignment_id, session_id=None):
    session = None
    try:
        assignment = Assignment.objects.get(id=assignment_id)

        if not assignment.auto_grade_on_due_date:
            return "Auto grade disabled."

        ungraded_submissions = assignment.submissions.filter(graded_at__isnull=True)

        if not ungraded_submissions.exists():
            return "No ungraded submissions."

        # H-38: the course's teacher (a permanent owner) may have left the
        # school. Grading the school's students in their name - and billing
        # them - is exactly what removal must stop. Ids only.
        if not teacher_can_reach_course(assignment.course.teacher, assignment.course):
            logger.warning(
                "Auto-grade skipped (H-38): assignment %s, course %s is no "
                "longer reachable by its teacher %s.",
                assignment.id,
                assignment.course_id,
                assignment.course.teacher_id,
            )
            _audit_unreachable_course_refusal(assignment.course.teacher_id, assignment)
            return COURSE_NOT_FOUND

        # H-215a: a retry carries the batch row it made before the outage.
        if session_id:
            session = BatchUploadSession.objects.get(id=session_id)
        else:
            session = BatchUploadSession.objects.create(
                teacher=assignment.course.teacher,
                course=assignment.course,
                task_type=BatchUploadType.GRADE,
                total_files=ungraded_submissions.count(),
            )

        # S6d x S7a: the run-time re-check, before any item is dispatched
        # (see grade_batch_async).
        if rubric_missing(assignment.questions):
            _refuse_batch_without_rubric(
                assignment,
                list(ungraded_submissions.select_related("student")),
                session,
                assignment.course.teacher,
            )
            return "Refused: RUBRIC_MISSING"

        to_send = ungraded_submissions
        first_index = 1
        if session_id:
            to_send = _papers_not_yet_sent(ungraded_submissions, session)
        count = to_send.count()
        adopt = None
        if session_id:
            from billing.batch_queue import wallet_of

            if (
                holds_for_new_work()
                and wallet_of(assignment.course.teacher) is not None
            ):
                adopt = []
            to_send = _relaunch_failed_dispatches(
                assignment.course.teacher, assignment, to_send, session, collect=adopt
            )
            last = session.processing_tasks.aggregate(last=Max("item_index"))["last"]
            first_index = (last or 0) + 1
        _dispatch_tracked_grading(
            assignment.course.teacher,
            assignment,
            to_send,
            session,
            only_if_ungraded=True,
            first_index=first_index,
            adopt=adopt or (),
        )

        return f"Auto-grading started for {count} submissions."
    except AUTO_GRADE_TRANSIENT_ERRORS as exc:
        # H-215a: a short database or broker outage is retried, carrying
        # the batch row (if made) so the retry sends only the missed
        # papers. After the last retry Celery raises exc: the task fails.
        # args is given too: beat starts the task positionally, and a
        # retry without args keeps the first message's args, so the id
        # would arrive twice.
        raise self.retry(
            exc=exc,
            countdown=_auto_grade_retry_countdown(self.request.retries),
            max_retries=AUTO_GRADE_MAX_RETRIES,
            args=(assignment_id,),
            kwargs={"session_id": str(session.id) if session else session_id},
        ) from exc
    except Exception as e:
        # H-209: swallowed here, so this line is the only report of it: class
        # and frames, never the text; the stored result names the class only.
        logger.error(
            "%s failed: assignment=%s %s",
            "auto_grade_due_assignment",
            assignment_id,
            describe_error_for_log(e),
        )
        return f"Error: {type(e).__name__}"


@shared_task(name="assignments.tasks.send_assignment_due_reminder")
def send_assignment_due_reminder(assignment_id, hours_before):
    try:
        assignment = Assignment.objects.select_related("course", "course__teacher").get(
            id=assignment_id
        )

        if not assignment.due_date or assignment.status != AssignmentStatus.PUBLISHED:
            return "Assignment is not eligible for due date reminders."

        reminder_label = {24: "24 hours", 1: "1 hour"}.get(hours_before)
        if reminder_label is None:
            return f"Invalid reminder offset: {hours_before}"

        due_date_display = timezone.localtime(assignment.due_date).strftime(
            "%B %d, %Y at %I:%M %p"
        )

        teacher = assignment.course.teacher
        notifications_sent = 0

        if (
            teacher
            and teacher.email
            and hasattr(teacher, "settings")
            and teacher.settings.notify_assignment_due_reminder
        ):
            try:
                teacher_html = render_to_string(
                    "email/assignment_due_reminder.html",
                    {
                        "recipient": teacher,
                        "assignment": assignment,
                        "course": assignment.course,
                        "due_date_display": due_date_display,
                        "reminder_label": reminder_label,
                        "is_teacher": True,
                    },
                )

                send_email_task.delay(
                    subject=(
                        f"Assignment due reminder: "
                        f"{assignment.title or assignment.course.name}"
                    ),
                    message=(
                        f"Reminder: {assignment.title or 'An assignment'} "
                        f"is due in {reminder_label}."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[teacher.email],
                    html_message=teacher_html,
                )
                notifications_sent += 1
            except Exception as exc:
                # H-219: class and frames, never the text or the traceback
                # (a broker error's text can carry its address: H-208).
                logger.error(
                    "Failed to queue due reminder email for teacher: %s",
                    describe_error_for_log(exc),
                    extra={
                        "assignment_id": str(assignment.id),
                        "teacher_id": str(teacher.id),
                        "hours_before": hours_before,
                    },
                )

        students = (
            CustomUser.objects.filter(
                user_type=UserTypes.STUDENT,
                enrollments__course=assignment.course,
                enrollments__enrollment_status=EnrollmentStatusType.ENROLLED,
                settings__notify_assignment_due_reminder=True,
            )
            .exclude(email__iendswith="@student.local")
            .exclude(submissions__assignment=assignment)
        )

        for student in students.distinct():
            try:
                student_html = render_to_string(
                    "email/assignment_due_reminder.html",
                    {
                        "recipient": student,
                        "assignment": assignment,
                        "course": assignment.course,
                        "due_date_display": due_date_display,
                        "reminder_label": reminder_label,
                        "is_teacher": False,
                    },
                )

                send_email_task.delay(
                    subject=(
                        f"Assignment due reminder: "
                        f"{assignment.title or assignment.course.name}"
                    ),
                    message=(
                        f"Reminder: {assignment.title or 'An assignment'} "
                        f"is due in {reminder_label}."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[student.email],
                    html_message=student_html,
                )
                notifications_sent += 1
            except Exception as exc:
                logger.error(
                    "Failed to queue due reminder email for student: %s",
                    describe_error_for_log(exc),
                    extra={
                        "assignment_id": str(assignment.id),
                        "student_id": str(student.id),
                        "hours_before": hours_before,
                    },
                )

        return f"Queued {notifications_sent} assignment due reminder emails."
    except Exception as e:
        # H-209: swallowed here, so this line is the only report of it: class
        # and frames, never the text; the stored result names the class only.
        logger.error(
            "%s failed: assignment=%s %s",
            "send_assignment_due_reminder",
            assignment_id,
            describe_error_for_log(e),
        )
        return f"Error: {type(e).__name__}"


@shared_task(name="assignments.tasks.send_new_assignment_posted_notification")
def send_new_assignment_posted_notification(assignment_id):
    try:
        assignment = Assignment.objects.select_related("course", "course__teacher").get(
            id=assignment_id
        )

        if assignment.status != AssignmentStatus.PUBLISHED:
            return "Assignment is not published."

        students = (
            CustomUser.objects.filter(
                user_type=UserTypes.STUDENT,
                enrollments__course=assignment.course,
                enrollments__enrollment_status=EnrollmentStatusType.ENROLLED,
                settings__notify_new_assignment_posted=True,
            )
            .exclude(email__isnull=True)
            .exclude(email="")
            .exclude(email__iendswith="@student.local")
            .distinct()
        )

        due_date_display = (
            timezone.localtime(assignment.due_date).strftime("%B %d, %Y at %I:%M %p")
            if assignment.due_date
            else "No due date set"
        )
        notifications_sent = 0

        for student in students:
            try:
                html_message = render_to_string(
                    "email/new_assignment_posted.html",
                    {
                        "student": student,
                        "assignment": assignment,
                        "course": assignment.course,
                        "teacher": assignment.course.teacher,
                        "due_date_display": due_date_display,
                    },
                )

                send_email_task.delay(
                    subject=(
                        f"New assignment posted: "
                        f"{assignment.title or assignment.course.name}"
                    ),
                    message=(
                        f"A new assignment, {assignment.title or 'Untitled Assignment'}, "
                        f"has been posted for {assignment.course.name}. "
                        f"Due date: {due_date_display}."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[student.email],
                    html_message=html_message,
                )
                notifications_sent += 1
            except Exception as exc:
                # H-219: class and frames, never the text or the traceback.
                logger.error(
                    "Failed to queue new assignment notification for student: %s",
                    describe_error_for_log(exc),
                    extra={
                        "assignment_id": str(assignment.id),
                        "student_id": str(student.id),
                    },
                )

        return f"Queued {notifications_sent} new assignment notification email(s)."
    except Exception as e:
        # H-209: swallowed here, so this line is the only report of it: class
        # and frames, never the text; the stored result names the class only.
        logger.error(
            "%s failed: assignment=%s %s",
            "send_new_assignment_posted_notification",
            assignment_id,
            describe_error_for_log(e),
        )
        return f"Error: {type(e).__name__}"


@shared_task(
    bind=True,
    name="assignments.tasks.prerender_assignment_pdfs",
    max_retries=5,
    default_retry_delay=60,
)
def prerender_assignment_pdfs(self, assignment_id):
    """
    Render and cache both PDF views of a freshly published assignment.

    Publishing is the moment a whole class opens the same assignment at
    once, and it is also the one moment the cache is guaranteed cold - a
    newly published assignment has never been rendered. Warming it here
    turns that burst into cache hits. Single-flight already cut a measured
    30-simultaneous-request burst from 30 renders to 1; doing the render
    before anyone asks cuts it to 0.

    Best effort by design: this only warms a cache, so nothing it does is
    required for a download to work. A failure is logged and dropped
    rather than retried forever, with one exception - if the renderer is
    shedding load, the work is genuinely worth deferring, so back off and
    try again later. Pre-rendering must never compete with real users for
    render capacity.
    """
    from assignments.pdf_cache import get_cached_pdf, get_or_render
    from assignments.pdf_document import render_assignment_pdf
    from assignments.pdf_renderer import PDFRendererBusy, PDFRendererUnavailable

    try:
        assignment = Assignment.objects.select_related("course__teacher").get(
            id=assignment_id
        )
    except Assignment.DoesNotExist:
        return "Assignment no longer exists."

    if assignment.status != AssignmentStatus.PUBLISHED:
        return "Assignment is not published."

    if not assignment.questions:
        return "Assignment has no questions to render."

    warmed = []
    for view_type, include_rubric in (("student", False), ("teacher", True)):
        if get_cached_pdf(assignment, view_type) is not None:
            continue
        try:
            get_or_render(
                assignment,
                view_type,
                lambda inc=include_rubric: render_assignment_pdf(assignment, inc),
            )
            warmed.append(view_type)
        except PDFRendererUnavailable as exc:
            # This process can never render (gevent-patched threading -
            # see pdf_renderer._gevent_patched). Retrying would just hit
            # the same wall forever, so stop, and stop for both views.
            logger.warning(
                "[PDF] pre-render unavailable in this process, skipping "
                "assignment %s: %s",
                assignment_id,
                exc,
            )
            return "Pre-render unavailable in this process (skipped)."
        except PDFRendererBusy as exc:
            logger.info(
                "[PDF] pre-render deferred for assignment %s (%s view): %s",
                assignment_id,
                view_type,
                exc,
            )
            raise self.retry(exc=exc) from Exception
        except Exception as exc:
            # A broken document should not keep a Celery worker busy
            # retrying; the download path will surface the real error to
            # the teacher who can act on it. H-219: logged by class and
            # frames, never the text or the traceback.
            logger.error(
                "[PDF] pre-render failed for assignment %s (%s view): %s",
                assignment_id,
                view_type,
                describe_error_for_log(exc),
            )

    return f"Pre-rendered: {', '.join(warmed) or 'nothing (already cached)'}"


@shared_task(bind=True, max_retries=0)
@single_instance(max_hold=beat_locks.EVERY_5_MIN, ttl=beat_locks.EVERY_5_MIN_TTL)
def sweep_pending_assignments(self):
    """Every 15 minutes (owner, 2026-12-13): end the assignments still shown
    as processing whose task stopped (assignments.pending.sweep)."""
    return pending.sweep()


# -- Epic I-2 push 2: a request's strictness level on a tracked task --------

#: The key of a tracked task's meta that holds the level a request chose.
STRICTNESS_META_KEY = "strictness"


def strictness_meta(level):
    """What a tracked task's meta holds for a request's level: nothing when
    the request chose none, so the other callers' meta is unchanged."""
    return {STRICTNESS_META_KEY: level} if level else {}


def requested_strictness(processing_task_id):
    """The level a request chose, from its tracked task's meta, or None.
    Meta is merged on every update, so the level survives a retry and a
    queued launch."""
    from ai_processor.strictness import is_level

    if not processing_task_id:
        return None
    meta = (
        BackgroundProcessingTask.objects.filter(pk=processing_task_id)
        .values_list("meta", flat=True)
        .first()
    )
    level = (meta or {}).get(STRICTNESS_META_KEY) if isinstance(meta, dict) else None
    return level if is_level(level) else None
