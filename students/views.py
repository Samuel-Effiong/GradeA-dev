import copy
import json
import logging
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_celery_beat.models import (  # , PeriodicTask, PeriodicTasks
    ClockedSchedule,
    PeriodicTask,
)
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotAcceptable, ParseError, PermissionDenied
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_202_ACCEPTED,
    HTTP_400_BAD_REQUEST,
    HTTP_409_CONFLICT,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from assignments.exceptions import SubmissionEmptyError
from assignments.models import Assignment, AssignmentStatus
from assignments.serializers import (
    DoorBatchUploadResponseSerializer,
    GradeRequestSerializer,
    ScheduledGradingResponseSerializer,
    ScheduleGradingSerializer,
)
from assignments.services import AssignmentProcessingService
from assignments.tasks import (
    _reconcile_formatted_grade_numbers,
    extract_answer_background_task,
    formatted_grade_async,
    grade_engine_async,
    strictness_meta,
    upload_answers_engine_async,
)
from assignments.upload_door import (
    ITEM_ACCEPTED,
    ITEM_PARKED,
    ITEM_REFUSED,
    DoorHold,
    DoorHoldRefused,
    batch_entry,
    batch_refusal_response,
    launch_at_door,
    parked_files,
    upload_refusal_if_unaffordable,
)
from assignments.upload_prompts import BATCH_UPLOAD_PROMPT
from audit import history
from audit.emitter import emit
from audit.enums import AuditAction, AuditOutcome, ReasonCode
from AutoGrader.cache_generation import SCOPE_USER, versioned_key
from AutoGrader.dispatch import ProcessingTemporarilyUnavailable
from AutoGrader.error_messages import describe_user_error, is_user_facing_error
from AutoGrader.pagination import StandardPageNumberPagination
from AutoGrader.reason_codes import (
    NO_REMEDIATION,
    REQUEST_TOO_LARGE_REMEDIATION,
    CodedError,
    coded_response,
)
from AutoGrader.uploads import (
    PayloadTooLarge,
    UploadRequestCapMixin,
    validate_upload_size,
)
from billing.errors import InsufficientCreditsError
from billing.job_ref import ai_job_schema, with_ai_job_id
from classrooms.models import EnrollmentStatusType, teacher_course_access_q
from classrooms.permissions import IsStudent, IsTeacher
from tags.assignment_field import assignments_carrying_tags, tags_enabled
from users.mixins import UserCacheMixin
from users.models import CustomUser, UserTypes
from users.permissions import HasCreditBalance

from . import grade_history, held_hand_edits, score_mismatch
from .exceptions import (
    STUDENT_UPLOAD_NOT_PROCESSED,
    SubmissionAlreadyGradedError,
    SubmissionBeingGradedError,
    SubmissionGradingInProgressError,
    SubmissionLimitReachedError,
    SubmissionProcessingInProgressError,
)
from .excused_flag import with_excused
from .feedback_edit_views import FeedbackEditsMixin, RefreshFeedbackRequestSerializer
from .feedback_edits import (
    CAUSE_DISCARDED,
    copy_released_edits_to_held,
    drop_feedback_edits,
    hand_over_held_edits,
    has_released_edits,
)
from .feedback_projection import (
    formatter_adjustment_line,
    grading_result_for_formatter,
    read_formatted_grade,
)
from .grade_history_views import GradeHistoryMixin
from .grading_gates import ensure_gradable
from .kept_uploads import DoorFile
from .models import (
    BackgroundTaskType,
    BatchUploadSession,
    BatchUploadType,
    FeedbackWording,
    GradeSource,
    HeldOutcome,
    ReplacedBy,
    StudentSubmission,
)
from .question_scores import QuestionScoreError, number
from .question_scores import percentage as percentage_of
from .question_scores import plan_question_scores, refused
from .question_scores_docs import (
    REFRESH_FEEDBACK_DESCRIPTION,
    REFRESH_FEEDBACK_NOT_GRADED_NEXT,
    REFRESH_FEEDBACK_STARTED,
    REFRESH_FEEDBACK_SUMMARY,
    REQUEST_EXAMPLES,
    RETRIEVE_DESCRIPTION,
    UPDATE_GRADE_DESCRIPTION,
    UPDATE_GRADE_SUMMARY,
    refresh_feedback_responses,
    update_grade_responses,
)
from .review_state import open_reasons, review_state
from .serializers import (
    StudentSubmissionDetailSerializer,
    StudentSubmissionDetailStudentVersionSerializer,
    StudentSubmissionFormattedGradeAsyncSerializer,
    StudentSubmissionGradeAsyncSerializer,
    StudentSubmissionGradeUpdateSerializer,
    StudentSubmissionListSerializer,
    StudentSubmissionSerializer,
    StudentSubmissionTeacherFeedbackSerializer,
    StudentSubmissionUpdateAsyncSerializer,
    StudentSubmissionUpdateSerializer,
    StudentSubmissionUploadAsyncSerializer,
    StudentUploadAnswerSerializer,
)
from .services import (
    PROMOTION_FIELDS,
    SUBMITTED_TEXT,
    emit_grading_completed,
    ensure_no_active_extraction,
    ensure_student_may_submit,
    ensure_submission_open,
    grade_engine,
    grading_result_stamp,
    held_view,
    holds_a_released_grade,
    notify_student_of_graded_submission,
    printable_answers,
    promote_pending,
    student_submission_to_html,
    take_held_result,
    unreadable_answers_log_line,
    update_submission_from_raw_text,
    upload_answers_engine,
)
from .signals import invalidate_submission_caches
from .strictness import requested_level
from .task_tracking import (
    create_processing_task,
    launch_processing_task,
    mark_processing_task_failure,
    record_parked_item,
    record_refused_item,
)

logger = logging.getLogger(__name__)

# The server-side rules that close a submission (graded, being graded, or
# out of attempts) are refusals of a well-formed request, not server
# faults: 409, with the rule's own message.
SUBMISSION_CLOSED_ERRORS = (
    SubmissionAlreadyGradedError,
    SubmissionBeingGradedError,
    SubmissionLimitReachedError,
    SubmissionProcessingInProgressError,
)


def _submission_closed_response(exc):
    """409 with the refusal's sentence and its stable code (H-133). The
    sentence was chosen where the refusal was raised, by who is told."""
    return Response(
        {"error": str(exc), "code": getattr(exc, "code", None)},
        status=HTTP_409_CONFLICT,
    )


def _failure_response(exc, fallback_message, requester=None):
    """A coded failure (FR-A-06, including the AI refusals: plan or credits)
    gets its own status and the coded body; any other refusal the user can
    act on is a 400 with its own text; anything else is a 500 with the
    operation's fallback text (never the raw exception).

    H-216: a credit refusal seen by a STUDENT (the wallet is their
    teacher's) keeps its code but reads the one fixed student sentence, as
    on the asynchronous routes, with no remediation (the sentence already
    says what to do). A teacher keeps the generic text and remediation."""
    coded = coded_response(exc)
    if coded is not None:
        if (
            requester is not None
            and requester.user_type == UserTypes.STUDENT
            and isinstance(exc, InsufficientCreditsError)
        ):
            coded.data["error"] = STUDENT_UPLOAD_NOT_PROCESSED
            coded.data["remediation"] = None
        return coded
    return Response(
        {"error": describe_user_error(exc, fallback_message=fallback_message)},
        status=(
            HTTP_400_BAD_REQUEST
            if is_user_facing_error(exc)
            else HTTP_500_INTERNAL_SERVER_ERROR
        ),
    )


def _assignment_open_to_student(assignment_id, student):
    """
    The assignment a student may submit to: one on a course they are
    ENROLLED in. Looked up through that scope rather than by bare id -
    the bare lookup let any student holding an assignment id (they are
    UUIDs, but "nobody will guess it" is not a tenant boundary) create a
    submission inside another course, another teacher, another school.
    404, not 403, so the endpoint does not confirm the id exists.
    """
    return get_object_or_404(
        Assignment.objects.filter(
            course__enrollments__student=student,
            course__enrollments__enrollment_status=EnrollmentStatusType.ENROLLED,
        ).distinct(),
        id=assignment_id,
    )


def _assignment_taught_by(assignment_id, teacher):
    """The assignment a teacher may act on: one on a course they teach."""
    return get_object_or_404(
        Assignment.objects.filter(teacher_course_access_q(teacher, prefix="course__")),
        id=assignment_id,
    )


@extend_schema_view(
    list=extend_schema(
        tags=["07 Student Submissions"],
        summary="List all student submissions",
        description="Retrieve a paginated list of all student submissions in the system.",
        parameters=[
            OpenApiParameter(
                name="page",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Page number for pagination",
            ),
            OpenApiParameter(
                name="page_size",
                type=OpenApiTypes.INT,
            ),
        ],
        responses={
            200: StudentSubmissionListSerializer(many=True),
            500: OpenApiResponse(description="Internal Server Error"),
        },
    ),
    create=extend_schema(
        tags=["07 Student Submissions"],
        summary="Create a new student submission",
        description="Create a new student submission with the provided details.",
        request=StudentSubmissionSerializer,
        responses={
            201: OpenApiResponse(
                response=StudentSubmissionSerializer,
                description="Assignment successfully submitted",
            ),
            400: OpenApiResponse(
                description="Invalid input. Missing required fields or invalid data format"
            ),
        },
    ),
    retrieve=extend_schema(
        tags=["07 Student Submissions"],
        summary="Retrieve a student submission",
        description=RETRIEVE_DESCRIPTION,
        responses={
            200: StudentSubmissionDetailSerializer,
            404: OpenApiResponse(description="Student submission not found"),
            500: OpenApiResponse(description="Internal Server Error"),
        },
    ),
    partial_update=extend_schema(
        tags=["07 Student Submissions"],
        summary="Update a student submission",
        description="Update a student submission.",
        request=StudentSubmissionUpdateSerializer,
        responses={
            200: ai_job_schema(StudentSubmissionListSerializer, staff_only=True),
            400: OpenApiResponse(description="Invalid input"),
            404: OpenApiResponse(description="Student submission not found"),
        },
    ),
    destroy=extend_schema(
        tags=["07 Student Submissions"],
        summary="Delete a student submission",
        description="Delete a student submission by ID. This action cannot be undone.",
        responses={
            204: OpenApiResponse(description="Student submission deleted successfully"),
            404: OpenApiResponse(description="Student submission not found"),
        },
    ),
)
class StudentSubmissionViewSet(
    FeedbackEditsMixin,
    GradeHistoryMixin,
    UploadRequestCapMixin,
    UserCacheMixin,
    viewsets.ModelViewSet,
):
    queryset = StudentSubmission.objects.all()
    # Owner Q5 A (2026-11-19): at most UPLOAD_REQUEST_MAX_MB a request,
    # refused before the body is read (AutoGrader.uploads).
    capped_upload_actions = {
        "batch_upload": REQUEST_TOO_LARGE_REMEDIATION,
        "upload_answers_async": None,
    }
    serializer_class = StudentSubmissionSerializer
    permission_classes = (IsAuthenticated,)
    pagination_class = StandardPageNumberPagination
    http_method_names = ["get", "head", "post", "delete", "patch", "options"]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]

    # grading_state lets a teacher query "what's still RUNNING / FAILED"
    # (the field is indexed for exactly this filter).
    filterset_fields = [
        "assignment",
        "grading_state",
        "is_published",
        # The teacher's review queue: ?needs_review=true lists submissions
        # where the two AI graders disagreed (indexed for this filter).
        "needs_review",
        # ...and ?review_tier=critical narrows that to the ones worth
        # opening first. Denormalised onto its own indexed column because
        # the tier lives inside review_reasons, a JSONField, which
        # django-filter cannot filter on.
        "review_tier",
    ]
    search_fields = ["student__first_name", "student__last_name"]
    # review_severity: the queue triage order —
    # ?needs_review=true&ordering=-review_severity puts critical
    # disagreements ahead of moderate ones, and orders by point gap within
    # a tier (the stored value is tier-weighted; see
    # students/services.py::_review_sort_key).
    ordering_fields = ["student__first_name", "student__last_name", "review_severity"]
    ordering = ["student__first_name"]

    #: H-127: the review queue is the teacher's. A student who could filter
    #: or order their own list by it would learn, from which rows come
    #: back, that the two graders disagreed and how badly - the very thing
    #: the list serializer hides from them.
    # H-133: `grading_state` too. Before release a student is shown IDLE
    # whatever the state is, and a filter on the real value would tell.
    TEACHER_ONLY_FILTERS = ("needs_review", "review_tier", "grading_state")
    # H-279: not a filterset field (it is applied in filter_queryset), and
    # teacher-only as well: a student who could filter on it would learn
    # that a re-grade of a released grade is waiting.
    # Tag reports (slice 2): ?tags= too. Tags are the teacher's own words.
    TEACHER_ONLY_QUERY_PARAMS = ("has_pending_result", "tags")
    TEACHER_ONLY_ORDERINGS = ("review_severity",)

    def _refuse_review_queue_query_from_a_student(self):
        if self.request.user.user_type != UserTypes.STUDENT:
            return
        params = self.request.query_params
        ordering = params.get(api_settings.ORDERING_PARAM) or ""
        ordered_by = {term.strip().lstrip("-") for term in ordering.split(",")}
        if any(
            name in params
            for name in (*self.TEACHER_ONLY_FILTERS, *self.TEACHER_ONLY_QUERY_PARAMS)
        ) or (ordered_by & set(self.TEACHER_ONLY_ORDERINGS)):
            raise PermissionDenied(
                "This filter or ordering is not available for your account."
            )

    def filter_queryset(self, queryset):
        self._refuse_review_queue_query_from_a_student()
        queryset = super().filter_queryset(queryset)
        # H-279: ?has_pending_result=true lists the re-grades held for the
        # teacher (pending_graded_at is indexed for it).
        held = self.request.query_params.get("has_pending_result")
        if held is not None:
            queryset = queryset.filter(
                pending_graded_at__isnull=held.strip().lower() not in ("true", "1")
            )
        # Tag reports (slice 2): ?tags= keeps the papers for work carrying
        # every one of the teacher's tags named; a subquery, no extra query.
        if tags_enabled():
            tagged = assignments_carrying_tags(self.request)
            if tagged is not None:
                queryset = queryset.filter(assignment_id__in=tagged)
        # Postgres sorts NULLs FIRST on a DESC ordering, so an unqualified
        # ?ordering=-review_severity returned every un-flagged submission
        # (severity NULL) ahead of the actual review queue. Force NULLs
        # last so the ordering is useful with or without needs_review=true.
        raw = self.request.query_params.get(api_settings.ORDERING_PARAM)
        if not raw:
            return queryset
        terms = [term.strip() for term in raw.split(",") if term.strip()]
        if not any(term.lstrip("-") == "review_severity" for term in terms):
            return queryset

        # Re-validate against ordering_fields: this bypasses OrderingFilter,
        # so an unvetted field name here would be an ORM injection point.
        allowed = set(self.ordering_fields)
        expressions = []
        for term in terms:
            name = term.lstrip("-")
            if name not in allowed:
                continue
            field = F(name)
            expressions.append(
                field.desc(nulls_last=True)
                if term.startswith("-")
                else field.asc(nulls_last=True)
            )
        return queryset.order_by(*expressions) if expressions else queryset

    def retrieve(self, request, *args, **kwargs):
        submission = self.get_object()
        # `usr` ALONE, and this was corrected by a test rather than
        # reasoned: `global` was added here first, on the assumption that
        # the payload renders the teacher-owned assignment live. For staff
        # it does not: `assignment` is serialised as a bare UUID and
        # `raw_input` is a snapshot materialised ONCE and persisted on the
        # submission row, so a teacher retitling the assignment does not
        # change a staff response. Everything that payload reflects -
        # score, feedback, grade status, raw_input - belongs to the
        # submission, whose save bumps its student's generation.
        #
        # Since H-130 a STUDENT's response before release does follow the
        # assignment: the document is rebuilt from the row at read time
        # (students.services.answer_document_for_student), with the
        # assignment's current title and due date. `usr` is still enough,
        # because an assignment's save bumps every enrolled student's
        # generation (assignments/signals.py); the test
        # test_a_rename_the_teacher_saves_refreshes_the_students_cached_document
        # holds that link.
        cache_key = versioned_key(
            f"studentsubmissions:user_id__{request.user.id}"
            f":instance_id__{submission.id}",
            [(SCOPE_USER, request.user.id)],
        )

        data = cache.get(cache_key)
        if data:
            return Response(data)

        if not submission.raw_input:
            answer_html = student_submission_to_html(submission)
            submission.raw_input = AssignmentProcessingService.html_to_prosemirror_text(
                answer_html
            )
            # Queryset .update(), NOT instance.save(): this is a lazy
            # backfill of derived display data on a GET. A save() here
            # fires post_save, which recalculates the course final grade
            # and invalidates the student's, teacher's, course's and school's
            # caches (before H-1 it pattern-deleted every dashboard cache
            # deployment-wide) — a teacher merely paging through submissions
            # would keep throwing that work away. Nothing grade-bearing changes, so skipping signals is
            # correct, not just cheaper.
            StudentSubmission.objects.filter(pk=submission.pk).update(
                raw_input=submission.raw_input
            )
            # H-165: a document was just stored for a row whose answers
            # were not all readable. Ids and the kind of value only.
            left_out = printable_answers(submission.answers)[1]
            if left_out:
                logger.warning(*unreadable_answers_log_line(submission, left_out))

        if request.user.user_type == UserTypes.STUDENT:
            serializer = StudentSubmissionDetailStudentVersionSerializer(
                submission, context=self.get_serializer_context()
            )
        else:
            serializer = StudentSubmissionDetailSerializer(
                submission, context=self.get_serializer_context()
            )

        data = serializer.data
        cache.set(cache_key, data, getattr(settings, "CACHE_TTL", 60 * 5))

        return Response(data)

    @extend_schema(exclude=True)
    def create(self, request, *args, **kwargs):
        raise NotImplementedError("Student can only upload answers to answers")

    def get_queryset(self):
        user = self.request.user

        if user.user_type == UserTypes.STUDENT:
            queryset = StudentSubmission.objects.filter(student=user).exclude(
                assignment__status__in=[
                    AssignmentStatus.DRAFT,
                    AssignmentStatus.UNPUBLISHED,
                ]
            )
        elif user.user_type == UserTypes.TEACHER:
            queryset = StudentSubmission.objects.filter(
                teacher_course_access_q(user, prefix="assignment__course__")
            )
        else:
            return StudentSubmission.objects.none()

        if self.action == "list":
            # StudentSubmissionListSerializer reads each row's student
            # (student_name), assignment (assignment_title, max_points
            # fallback) and assignment.course (course). Loaded lazily that
            # was three queries per row - 64 at the default page size, 304
            # at the maximum (H-16). All three FKs are non-null, so these
            # are inner joins and cannot widen the tenant filter above.
            queryset = queryset.select_related("student", "assignment__course")
        if user.user_type == UserTypes.TEACHER and self.action in ("list", "retrieve"):
            # Excused flag (owner, 2026-12-23): one subquery on the same
            # query, so the teacher's rows carry it with no query per row.
            queryset = with_excused(queryset)
        return queryset

    def get_serializer_class(self):
        if self.action == "list":
            return StudentSubmissionListSerializer
        elif self.action == "retrieve":
            if self.request.user.user_type == UserTypes.STUDENT:
                return StudentSubmissionDetailStudentVersionSerializer
            return StudentSubmissionDetailSerializer
        return StudentSubmissionSerializer

    def get_permissions(self):
        """
        Custom permissions for StudentSubmissionViewSet:
        - List and Retrieve: Both Student and Teacher (Authenticated only).
        - Create, Uploads, Partial Update: Student only (Requires Credits for AI extraction).
        - Batch Upload, Grading, Feedback, Regrading: Teacher only (Requires Credits for AI tasks).
        - Destroy: Teacher only (No credits required).
        """
        if self.action in ["list", "retrieve"]:
            permission_classes = [IsAuthenticated]
        elif self.action in [
            "create",
            "upload_answers",
            "upload_answers_async",
            "update",
        ]:
            # These are student actions that (mostly) consume AI credits
            permission_classes = [IsAuthenticated, IsStudent, HasCreditBalance]
        elif self.action in ["partial_update", "update_async"]:
            # The raw-text edit re-extracts (billed). Open to the
            # submission's own student and to the course's teacher - both
            # already scoped by get_queryset - as the docstring above always
            # said; the mapping used to route PATCH to teacher-only by
            # falling through to the default branch (R-6 finding V-3).
            permission_classes = [IsAuthenticated, HasCreditBalance]
        elif self.action in [
            "batch_upload",
            "grade",
            "grade_async",
            "schedule_grade_async",
            "teacher_feedback",
            "refresh_feedback",
        ]:
            # These are teacher actions that consume AI credits
            permission_classes = [IsAuthenticated, IsTeacher, HasCreditBalance]
        elif self.action in [
            "grade_history",
            "restore_grade",
            "discard_held_result",
        ]:
            # Epic I-2 (owner Q6 A; Fixer M1): the view decides - the
            # course's teacher, and for reading the super admin; anyone
            # else a 404 with no denial recorded (grade_history_views).
            permission_classes = [IsAuthenticated]
        else:
            # Everything else (e.g., destroy) is teacher-only. update_grade
            # too: a hand edit spends nothing, so it needs no credit balance
            # (owner ruling 5A, 2026-12-03).
            permission_classes = [IsAuthenticated, IsTeacher]

        return [permission() for permission in permission_classes]

    @extend_schema(
        tags=["07 Student Submissions"],
        summary="Upload answers for a student submission",
        description="Upload answers for a student submission.",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "answer": {
                        "type": "string",
                        "format": "binary",
                        "description": "Answer file (PDF, Word .docx, JPEG, PNG, GIF or WebP)",
                    }
                },
                "required": ["answer"],
            }
        },
        responses={
            201: OpenApiResponse(
                response=StudentUploadAnswerSerializer,
                description="Answer processed successfully",
            ),
            400: OpenApiResponse(
                description="Invalid input. Missing required fields or invalid data format",
                examples=[
                    OpenApiExample(
                        name="No File",
                        value={"error": "Invalid file upload"},
                        response_only=True,
                    )
                ],
            ),
            415: OpenApiResponse(
                description="Unsupported Media Type",
                examples=[
                    OpenApiExample(
                        name="Unsupported Media Type",
                        value={
                            "error": "File 'example.txt' has an invalid format. "
                            "Only images (JPEG, PNG, GIF, WebP) and PDFs are allowed."
                        },
                        response_only=True,
                    )
                ],
            ),
            500: OpenApiResponse(
                description="Internal Server Error",
                examples=[
                    OpenApiExample(
                        name="Internal Server Error",
                        value={"error": "Internal Server Error"},
                        response_only=True,
                    )
                ],
            ),
        },
    )
    @action(
        detail=False,
        methods=["POST"],
        url_path=r"(?P<assignment_id>[-\w]+)/upload",
        url_name="upload-answers",
        permission_classes=[IsAuthenticated, IsStudent, HasCreditBalance],
    )
    def upload_answers(self, request, assignment_id=None, *args, **kwargs):
        assignment = _assignment_open_to_student(assignment_id, request.user)

        if assignment.status != AssignmentStatus.PUBLISHED:
            raise ParseError("This assignment is not currently open for submissions.")

        files = request.FILES.getlist("answer")
        if not files:
            raise ParseError("No files uploaded. Please try again.")

        if len(files) > 1:
            raise NotAcceptable(detail="Only one file can be uploaded at a time")

        uploaded_file = files[0]
        if not isinstance(uploaded_file, UploadedFile):
            raise ParseError(
                "This file can't be uploaded. Use a PDF or an image (JPEG, PNG, GIF or WebP)."
            )

        # S6: an unsupported type is refused first (415), then an empty
        # answer (422 SUBMISSION_EMPTY), so the 0-byte check is left to them.
        validate_upload_size(uploaded_file, allow_empty=True)

        # Refuse before any file processing or AI spend when the student is
        # already locked out of this assignment (graded, or out of
        # attempts). The service re-checks under a row lock; this is the
        # cheap, early answer for the common case.
        try:
            ensure_student_may_submit(assignment, request.user)
        except SUBMISSION_CLOSED_ERRORS as exc:
            return _submission_closed_response(exc)

        prompt = """
        Analyze the image of an educational assignment and return a JSON

        IMPORTANT: Return only valid JSON matching the required structure.
        Do not include any explanatory text before or after the JSON
        """

        content = AssignmentProcessingService.prepare_ai_content(uploaded_file, prompt)

        try:

            submission = upload_answers_engine(assignment, content, request.user)

            emit(
                AuditAction.SUBMISSION_UPLOAD,
                actor=request.user,
                request=request,
                target_type="StudentSubmission",
                target_id=submission.id,
                outcome=AuditOutcome.SUCCESS,
                metadata={
                    "assignment_id": str(assignment.id),
                    "file_type": uploaded_file.content_type or "",
                    "file_size_bytes": uploaded_file.size,
                },
            )

            # H-141: the student's own serializer, not the teacher's. With
            # the context, as every serializer a student's route builds;
            # this one does not need the request to be safe.
            serializer = StudentUploadAnswerSerializer(
                submission, context=self.get_serializer_context()
            )

            return Response(serializer.data, status=HTTP_201_CREATED)
        except SUBMISSION_CLOSED_ERRORS as exc:
            # The authoritative (row-locked) check inside the service fired:
            # a grade or a concurrent upload landed between the pre-check
            # above and the save.
            return _submission_closed_response(exc)
        except Exception as e:
            logger.error("Failed to process submission upload", exc_info=e)
            return _failure_response(
                e,
                "We couldn't process your submission. Please check the file "
                "and try again.",
                request.user,
            )

    @extend_schema(
        tags=["07 Student Submissions"],
        summary="Upload answers to an assignment asynchronously",
        description="Upload answers to an assignment asynchronously",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "answer": {
                        "type": "string",
                        "format": "binary",
                        "description": "Answer file (PDF, Word .docx, JPEG, PNG, GIF or WebP)",
                    }
                },
                "required": ["answer"],
            }
        },
    )
    @action(
        detail=False,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsStudent, HasCreditBalance],
        url_path=r"(?P<assignment_id>[-\w]+)/upload-async",
        url_name="upload-async",
    )
    def upload_answers_async(self, request, assignment_id=None, *args, **kwargs):
        assignment = _assignment_open_to_student(assignment_id, request.user)

        if assignment.status != AssignmentStatus.PUBLISHED:
            raise ParseError("This assignment is not currently open for submissions.")

        files = request.FILES.getlist("answer")
        if not files:
            raise ParseError("No files uploaded. Please try again.")

        if len(files) > 1:
            raise NotAcceptable(detail="Only one file can be uploaded at a time")

        uploaded_file = files[0]
        if not isinstance(uploaded_file, UploadedFile):
            raise ParseError(
                "This file can't be uploaded. Use a PDF or an image (JPEG, PNG, GIF or WebP)."
            )

        # S6, as the synchronous upload: the type check, then
        # SUBMISSION_EMPTY, answer a 0-byte file (in the task).
        validate_upload_size(uploaded_file, allow_empty=True)

        # Same early refusal as the synchronous upload. The Celery task
        # re-checks under a row lock, so a replay that slips past this
        # (a grade landing after dispatch) is still refused before it can
        # write - see students.services.upload_answers_engine.
        try:
            ensure_student_may_submit(assignment, request.user)
        except SUBMISSION_CLOSED_ERRORS as exc:
            return _submission_closed_response(exc)

        prompt = """
        Analyze the image of an educational assignment and return a JSON

        IMPORTANT: Return only valid JSON matching the required structure.
        Do not include any explanatory text before or after the JSON
        """

        # H-180: refuse here, before anything is queued, an upload the
        # teacher's wallet cannot pay for (the gate in the task would refuse
        # it and the student's file would be lost).
        estimates = {}
        refusal = upload_refusal_if_unaffordable(
            request.user, assignment, [uploaded_file], prompt, estimates_out=estimates
        )
        if refusal is not None:
            return refusal

        # Epic B1b-5 (08b §3.2): the file is kept before its item exists, and
        # the task gets its id (with storage down, the bytes, as before).
        door_file = DoorFile(uploaded_file)

        # One queued extraction per (student, assignment) at a time. The
        # student's own user row is the lock, so two simultaneous requests
        # (a double click, or a client retrying after a proxy timeout)
        # serialise here and exactly one of them queues the billed task.
        try:
            with transaction.atomic():
                CustomUser.objects.select_for_update().get(pk=request.user.pk)
                ensure_no_active_extraction(
                    assignment=assignment, student=request.user, told_to_student=True
                )
                processing_task = create_processing_task(
                    requested_by=request.user,
                    task_type=BackgroundTaskType.ANSWER_EXTRACTION,
                    assignment=assignment,
                    file_name=uploaded_file.name,
                    meta={"step": "Queued for answer extraction"},
                )
                door_file.attach(processing_task)
                # Epic B1a: the file's hold, in this transaction. A refused
                # hold rolls the row back; nothing is launched.
                door = DoorHold(request.user, assignment, 1)
                if not door.hold(processing_task, estimates.get(0)):
                    raise DoorHoldRefused(door.refusal_response(estimates.get(0)))
        except SUBMISSION_CLOSED_ERRORS as exc:
            door_file.discard()
            return _submission_closed_response(exc)
        except DoorHoldRefused as refused:
            door_file.discard()
            return refused.response
        except BaseException:
            # B1b-5: the item never committed, so its kept file goes now.
            door_file.discard()
            raise
        file_payload = door_file.payload()

        task_id = launch_at_door(
            launch_processing_task,
            upload_answers_engine_async,
            processing_task,
            str(assignment.id),
            file_payload,
            prompt,
            str(request.user.id),
        )

        emit(
            AuditAction.SUBMISSION_UPLOAD,
            actor=request.user,
            request=request,
            target_type="Assignment",
            target_id=assignment.id,
            outcome=AuditOutcome.SUCCESS,
            metadata={
                "assignment_id": str(assignment.id),
                "file_type": uploaded_file.content_type or "",
                "file_size_bytes": uploaded_file.size,
            },
        )

        data = {"task_id": task_id, "message": "Answer Extraction Started"}

        serializer = StudentSubmissionUploadAsyncSerializer(data)

        return Response(serializer.data, status=HTTP_200_OK)

    @with_ai_job_id(staff_only=True)
    def partial_update(self, request, *args, **kwargs):
        """
        Synchronous raw-text edit: re-extracts answers inside the request.
        Kept for client compatibility until H-11 retires it; the
        asynchronous twin is `update-async` below. Both call the same
        service, so the rules (open assignment, not graded, not being
        graded, refund on failure, column-scoped save) cannot diverge.
        """
        raw_input = request.data.get("raw_input")
        if raw_input is None:
            raise ParseError("raw_input is required.")
        if not str(raw_input).strip():
            # S6d: present but empty is SUBMISSION_EMPTY (422), not a
            # malformed request; nothing is extracted or charged.
            raise SubmissionEmptyError(params={"file_name": SUBMITTED_TEXT})

        submission = self.get_object()
        if submission.assignment.status != AssignmentStatus.PUBLISHED:
            raise ParseError("Cannot update submission for a non-published assignment.")

        try:
            submission = update_submission_from_raw_text(
                request.user, submission, raw_input
            )
        except SUBMISSION_CLOSED_ERRORS as exc:
            return _submission_closed_response(exc)
        except Exception as e:
            logger.error("Failed to save submission update", exc_info=e)
            return _failure_response(
                e, "We couldn't save your update. Please try again.", request.user
            )

        # With the request, so the serializer knows a student is asking
        # (H-127: it hides the unreleased score and the review fields).
        serializer = StudentSubmissionListSerializer(
            submission, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=HTTP_201_CREATED)

    @extend_schema(
        tags=["07 Student Submissions"],
        summary="Re-extract a submission's answers from edited text, asynchronously",
        description=(
            "Queues the re-extraction as a tracked background task and returns "
            "202 with a task id to poll. Refuses (409) if the submission is "
            "graded, being graded, or already being processed by an earlier "
            "request."
        ),
        request=StudentSubmissionUpdateSerializer,
        responses={202: StudentSubmissionUpdateAsyncSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path="update-async",
        url_name="update-async",
    )
    def update_async(self, request, pk=None):
        raw_input = request.data.get("raw_input")
        if raw_input is None:
            raise ParseError("raw_input is required.")
        if not str(raw_input).strip():
            # S6d: present but empty is SUBMISSION_EMPTY (422), not a
            # malformed request; nothing is extracted or charged.
            raise SubmissionEmptyError(params={"file_name": SUBMITTED_TEXT})

        submission = self.get_object()
        if submission.assignment.status != AssignmentStatus.PUBLISHED:
            raise ParseError("Cannot update submission for a non-published assignment.")

        # The submission row is the lock: two simultaneous requests (double
        # click, or a retry after a proxy timeout) serialise here, the
        # closure rules are re-read under the lock, and exactly one of
        # them queues the billed task.
        try:
            with transaction.atomic():
                locked = StudentSubmission.objects.select_for_update().get(
                    pk=submission.pk
                )
                told_to_student = request.user.user_type == UserTypes.STUDENT
                ensure_submission_open(locked, told_to_student=told_to_student)
                ensure_no_active_extraction(
                    submission=locked, told_to_student=told_to_student
                )
                processing_task = create_processing_task(
                    requested_by=request.user,
                    task_type=BackgroundTaskType.ANSWER_EXTRACTION,
                    assignment=submission.assignment,
                    submission=submission,
                    meta={"step": "Queued for answer re-extraction"},
                )
        except SUBMISSION_CLOSED_ERRORS as exc:
            return _submission_closed_response(exc)

        task = launch_processing_task(
            extract_answer_background_task,
            processing_task,
            str(submission.id),
            raw_input,
            str(request.user.id),
        )

        serializer = StudentSubmissionUpdateAsyncSerializer(
            {
                "submission_id": submission.id,
                "task_id": task.id,
                "message": "Answer re-extraction started",
            }
        )
        return Response(serializer.data, status=HTTP_202_ACCEPTED)

    @extend_schema(
        tags=["07 Student Submissions"],
        request=GradeRequestSerializer,
        responses={
            HTTP_200_OK: ai_job_schema(StudentSubmissionDetailSerializer),
        },
    )
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
        url_path="grade",
    )
    @with_ai_job_id
    def grade(self, request, pk=None):
        # get_object() runs get_queryset() (which scopes teachers to their
        # own courses) plus check_object_permissions — using the manager
        # directly here would let any teacher grade any submission by pk.
        submission = self.get_object()
        # Epic I-2 push 2: an optional level for this run (coded 400).
        strictness = requested_level(request.data)

        try:
            # Epic A S4 (SM R2): the synchronous route records the same one
            # GRADING_COMPLETED as the Celery path, with the grade's
            # before/after. It names the requester, so it replaces S1's
            # generic event for this request.
            grade_before = history.snapshot(submission)
            submission = grade_engine(
                request.user,
                submission,
                **({"strictness": strictness} if strictness else {}),
            )
            emit_grading_completed(submission, actor=request.user, before=grade_before)
            serializer = StudentSubmissionDetailSerializer(submission)

            return Response(serializer.data, status=HTTP_200_OK)

        except SubmissionGradingInProgressError:
            # Not a failure — another request or a redelivered Celery task
            # is already grading this submission. Surface as a distinct,
            # non-alarming status rather than a 500.
            return Response(
                {
                    "error": (
                        "This submission is already being graded. Please "
                        "wait for it to finish before trying again."
                    )
                },
                status=HTTP_409_CONFLICT,
            )

        except Exception as e:
            logger.error("Grading failed", exc_info=e)
            return _failure_response(
                e,
                "Grading failed. Please try again — if the problem continues, "
                "contact support.",
            )

    @extend_schema(
        tags=["07 Student Submissions"],
        request=GradeRequestSerializer,
        responses={
            HTTP_200_OK: StudentSubmissionDetailSerializer,
        },
    )
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
        url_path="grade-async",
    )
    def grade_async(self, request, pk=None):
        submission = self.get_object()
        # Epic I-2 push 2: an optional level, kept on the tracked task.
        strictness = requested_level(request.data)
        # 409 RUBRIC_MISSING before anything is queued (S6d).
        ensure_gradable(submission.assignment)

        processing_task = create_processing_task(
            requested_by=request.user,
            task_type=BackgroundTaskType.SUBMISSION_GRADING,
            assignment=submission.assignment,
            submission=submission,
            file_name=f"Submission for {submission.student.get_full_name()}",
            meta={"step": "Queued for grading", **strictness_meta(strictness)},
        )
        task = launch_processing_task(
            grade_engine_async,
            processing_task,
            str(request.user.id),
            str(submission.id),
        )
        task_id = task.id

        emit(
            AuditAction.GRADING_REQUESTED,
            actor=request.user,
            request=request,
            target_type="StudentSubmission",
            target_id=submission.id,
            outcome=AuditOutcome.SUCCESS,
            metadata={
                "assignment_id": str(submission.assignment_id),
                "submission_id": str(submission.id),
                "task_id": str(processing_task.id),
                "task_type": BackgroundTaskType.SUBMISSION_GRADING,
            },
        )

        data = {
            "submission_id": submission.id,
            "task_id": task_id,
            "message": "Grade engine started successfully",
        }

        serializer = StudentSubmissionGradeAsyncSerializer(data)

        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        tags=["07 Student Submissions"],
        request=ScheduleGradingSerializer,
        responses={200: ScheduledGradingResponseSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
        url_path="schedule-grade-async",
    )
    def schedule_grade_async(self, request, pk=None):
        submission = self.get_object()
        # 409 RUBRIC_MISSING before anything is scheduled (S6d); the run
        # re-checks, since the rubric can be removed meanwhile.
        ensure_gradable(submission.assignment)

        serializer = ScheduleGradingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Epic I-2 push 2: a level chosen now is kept with the schedule.
        strictness = requested_level(request.data)

        scheduled_time = serializer.validated_data["schedule_time"]

        if scheduled_time <= timezone.now():
            raise ParseError({"schedule_time": "Scheduled time must be in the future"})

        # If Due date, scheduled time must not be less than due date
        due_date = submission.assignment.due_date

        if due_date and scheduled_time <= due_date:
            raise ParseError("Scheduled time must be after the due date")

        # Cleanup existing task if it exists
        if submission.grading_task_name:
            PeriodicTask.objects.filter(name=submission.grading_task_name).delete()

        clocked_schedule, _ = ClockedSchedule.objects.get_or_create(
            clocked_time=scheduled_time
        )

        task_name = f"grade-submission-{submission.id}-{uuid.uuid4()}"

        periodic_task = PeriodicTask.objects.create(
            name=task_name,
            task="assignments.tasks.grade_engine_async",
            clocked=clocked_schedule,
            one_off=True,
            enabled=True,
            args=json.dumps([str(request.user.id), str(submission.id)]),
            # A second delivery of this message must not grade twice.
            kwargs=json.dumps(
                {
                    "scheduled_for": scheduled_time.isoformat(),
                    **({"strictness": strictness} if strictness else {}),
                }
            ),
        )

        submission.scheduled_grading_at = scheduled_time
        submission.grading_task_name = task_name
        submission.save(update_fields=["scheduled_grading_at", "grading_task_name"])

        data = {
            "period_task_id": periodic_task.id,
            "task_name": periodic_task.name,
            "scheduled_time": scheduled_time,
            "message": "Grading scheduled successfully",
        }

        serializer = ScheduledGradingResponseSerializer(data)
        return Response(serializer.data, status=HTTP_202_ACCEPTED)

    def _queue_formatter(self, submission):
        """Queue the formatter (tracked, so it can be followed and cancelled)
        to word `submission`'s grade as it is now. Returns the Celery task."""
        # After a teacher's overall-only adjustment, one plain line (owner,
        # 2026-12-28); otherwise the prompt is exactly as before.
        line = formatter_adjustment_line(submission.feedback)
        adjustment = f"        {line}\n\n" if line else "\n"
        user_prompt = f"""
        Student Name: {submission.student.get_full_name()}
        Course: {submission.assignment.course}


        Grading Result:

        {grading_result_for_formatter(submission.feedback)}
{adjustment}
        Return a formatted response
        """
        processing_task = create_processing_task(
            requested_by=self.request.user,
            task_type=BackgroundTaskType.FORMATTED_GRADE,
            assignment=submission.assignment,
            submission=submission,
            meta={"step": "Queued for formatted grade generation"},
        )
        return launch_processing_task(
            formatted_grade_async,
            processing_task,
            str(submission.id),
            user_prompt,
            result_stamp=grading_result_stamp(submission),
        )

    @extend_schema(
        tags=["07 Student Submissions"],
        responses={
            HTTP_200_OK: StudentSubmissionTeacherFeedbackSerializer,
        },
    )
    @action(
        detail=True,
        methods=["GET"],
        # Permissions come from get_permissions(): teacher + credits. The
        # per-action kwarg that used to sit here was never consulted.
        url_path="teacher_feedback",
    )
    def teacher_feedback(self, request, pk=None):
        # get_object() runs get_queryset() (which scopes teachers to their
        # own courses) plus check_object_permissions — using the manager
        # directly here would let any teacher read any submission by pk.
        submission = self.get_object()

        formatted_grade = submission.formatted_grade

        if not formatted_grade:

            grading = submission.feedback

            if grading:
                task_id = self._queue_formatter(submission).id

                data = {
                    "submission_id": submission.id,
                    "task_id": task_id,
                    "message": "Retrieving teacher feedback",
                }

                serializer = StudentSubmissionFormattedGradeAsyncSerializer(data)

                return Response(serializer.data, status=HTTP_200_OK)

            else:
                return Response("Submission has not been graded yet.")

        serializer = StudentSubmissionTeacherFeedbackSerializer(submission)

        return Response(serializer.data)

    @extend_schema(
        tags=["07 Student Submissions"],
        summary=UPDATE_GRADE_SUMMARY,
        description=UPDATE_GRADE_DESCRIPTION,
        request=StudentSubmissionGradeUpdateSerializer,
        examples=REQUEST_EXAMPLES,
        responses=update_grade_responses(StudentSubmissionDetailSerializer),
    )
    @action(
        detail=True,
        methods=["PATCH"],
        permission_classes=[IsAuthenticated, IsTeacher],
        url_path="update-grade",
        url_name="update-grade",
    )
    def update_grade(self, request, pk=None):
        submission = self.get_object()
        # Owner, 2026-12-23: a hand edit of a PUBLISHED paper waits for
        # Publish, as an AI re-grade does (H-279; students/held_hand_edits.py).
        # The edit is made on a copy of the result it changes (the held one
        # if one waits, else the released one) and saved as the held result;
        # the released columns do not move and the student is not told until
        # Publish. An unpublished paper's edit is its grade at once; one
        # holding a re-grade (not reachable through the routes) approves it,
        # as before. All under the row lock, in one transaction; what follows
        # the save (the student's notice) runs after the commit.
        with transaction.atomic():
            row = StudentSubmission.objects.select_for_update().get(pk=submission.pk)
            # Epic I-2: copies of what this edit replaces, taken before the
            # row changes in memory; written to the history only after the
            # last refusal below, so a refused edit records nothing.
            replaced = grade_history.snapshot(row)
            replaced_held = grade_history.snapshot(row, held=True)
            earlier_hold = row.pending_result
            waits = holds_a_released_grade(row)
            if waits:
                submission = (
                    held_view(row) if earlier_hold is not None else copy.copy(row)
                )
                submission.feedback = copy.deepcopy(submission.feedback)
                held = False
            else:
                submission = row
                held = take_held_result(submission)
            serializer = StudentSubmissionGradeUpdateSerializer(
                submission, data=request.data, partial=True
            )
            serializer.is_valid(raise_exception=True)

            feedback = submission.feedback

            # Owner 4B (2026-12-03): every refusal below is a coded 400 with
            # its existing sentence (students/grade_edit_wording.py).
            if not feedback:
                return coded_response(
                    CodedError(
                        ReasonCode.SUBMISSION_NOT_GRADED,
                        variant="update_grade",
                        remediation=NO_REMEDIATION,
                    )
                )

            # partial=True makes every serializer field optional, so a PATCH
            # with neither field passes validation with empty validated_data
            # - guard explicitly instead of KeyError-500ing.
            validated = serializer.validated_data
            has_score = "score" in validated
            has_question_scores = "question_scores" in validated
            if not has_score and not has_question_scores:
                return coded_response(refused())

            score = None
            if has_score:
                try:
                    score = float(validated["score"])
                except (TypeError, ValueError):
                    return coded_response(refused("score_not_a_number"))

            try:
                max_total_points = float(
                    feedback["grading_summary"]["max_total_points"]
                )
            except (KeyError, TypeError, ValueError):
                max_total_points = float(submission.max_points or 0)

            if max_total_points <= 0:
                return coded_response(
                    QuestionScoreError(
                        ReasonCode.GRADE_EDIT_NEEDS_REGRADE, variant="no_maximum"
                    )
                )

            # Whether this save changes a score (owner, 2026-12-15): only
            # then does a mismatch a teacher marked reviewed come back.
            numbers_before = score_mismatch.numbers(submission)
            now = timezone.now()
            if has_question_scores:
                # Per-question scores (owner, 2026-12-02): checked as a whole
                # first, then written; the total comes from ALL the
                # questions (students/question_scores.py).
                try:
                    plan = plan_question_scores(
                        feedback,
                        validated["question_scores"],
                        max_total=Decimal(str(max_total_points)),
                    )
                    if has_score and abs(
                        Decimal(str(validated["score"])) - plan.total
                    ) > Decimal("0.01"):
                        raise refused(
                            "total_disagrees",
                            sent=number(validated["score"]),
                            total=number(plan.total),
                        )
                except QuestionScoreError as refusal:
                    return coded_response(refusal)
                # The changed questions ride on this save's one GRADE_CHANGE
                # (owner 2026-12-02, Q4 = B): numbers only, never text.
                question_before, question_after = plan.changed_scores(feedback)
                if question_after:
                    history.add_change(
                        submission,
                        before={"question_scores": question_before},
                        after={"question_scores": question_after},
                    )
                plan.apply(feedback, by=request.user.id, at=now.isoformat())
                total = plan.total
                score = float(total)
                percentage = float(percentage_of(total, Decimal(str(max_total_points))))
                reconciled = True
            else:
                # A manual override must stay within the assignment's bounds -
                # an unclamped PATCH could store 500/10 (and a percentage >=
                # 1000 crashes at save time on the 5-digit decimal column).
                if score < 0 or score > max_total_points:
                    return coded_response(
                        refused("score_out_of_range", max=number(max_total_points))
                    )
                percentage = round((score / max_total_points) * 100, 2)
                total = None
                reconciled = False

            feedback.setdefault("grading_summary", {})
            shown_total = number(total) if total is not None else score
            feedback["grading_summary"]["total_score"] = shown_total
            feedback["grading_summary"]["percentage"] = percentage
            feedback["grading_summary"].setdefault("max_total_points", max_total_points)
            # Who changed the grade, when, and whether the total still equals
            # its questions (no text: the screens word it).
            feedback["manual_override"] = {
                "total_score": shown_total,
                "by": str(request.user.id),
                "at": now.isoformat(),
                "reconciled": reconciled,
            }

            submission.score = total if total is not None else float(score)
            submission.score_percentage = percentage
            submission.max_points = int(max_total_points)

            submission.feedback = feedback
            submission.was_regraded = True
            submission.regraded_at = timezone.now()

            # A manual override IS the teacher's resolution of any pending
            # review — clear the queue flag and record
            # how it was resolved (labeled data for the eval loop).
            # Owner, 2026-12-15: except a total that still doesn't match its
            # questions, which stays in the queue, on its own, until the
            # numbers match or the teacher marks it reviewed. Saving the
            # same numbers again doesn't bring back one already reviewed.
            mismatch = score_mismatch.reason_for(submission)
            stays = mismatch is not None and (
                submission.needs_review
                or score_mismatch.numbers(submission) != numbers_before
            )
            if submission.needs_review:
                submission.review_reasons = (submission.review_reasons or []) + [
                    {
                        "resolved": "overridden",
                        "by": str(request.user.id),
                        "at": timezone.now().isoformat(),
                    }
                ]
            if stays:
                submission.review_reasons = [
                    *(submission.review_reasons or []),
                    mismatch,
                ]
                submission.review_severity, submission.review_tier = review_state(
                    open_reasons(submission.review_reasons)
                )
            submission.needs_review = stays

            # The stored answer document prints the score in its header, and a
            # released student reads the stored document: rebuild it from the
            # row as it now is, as grading does, or the paper keeps the old
            # score beside the new one.
            #
            # A second line behind H-165's builder (which never raises on a shape
            # of `answers`): the teacher's grade must never fail to save because
            # a document builder raised. Around the BUILD only, never around the
            # save. On a fault the stored document is left as it was (it is the
            # paper the student reads; a stale printed score is a lesser harm
            # than a paper that vanishes), the answer carries that old document
            # (it claims no refresh), and the fault is logged by submission id and
            # exception type only: no answer text, no names.
            try:
                submission.raw_input = (
                    AssignmentProcessingService.html_to_prosemirror_text(
                        student_submission_to_html(submission)
                    )
                )
            except Exception as exc:  # noqa: BLE001 - see the comment above
                logger.error(
                    "Manual grade: the answer document could not be rebuilt: "
                    "submission=%s error=%s",
                    submission.pk,
                    type(exc).__name__,
                )

            # A hand edit runs no AI (owner, 2026-12-02): the AI's words are
            # kept, and the numbers beside them (the score sentence, each
            # question's score) are restated from the row in this same save,
            # so a student never reads the old score (H-144). The teacher is
            # told the words may be old (feedback_out_of_date) and asks for
            # new ones with refresh-feedback. No formatted grade, or one that
            # cannot be read, is left as it is.
            formatted = read_formatted_grade(submission.formatted_grade)
            if formatted is not None:
                submission.formatted_grade = str(
                    _reconcile_formatted_grade_numbers(formatted, submission)
                )

            fields = [
                "score",
                "score_percentage",
                "max_points",
                "feedback",
                "was_regraded",
                "regraded_at",
                "needs_review",
                "review_reasons",
                "review_severity",
                "review_tier",
                "raw_input",
                "formatted_grade",
                "result_source",
            ]
            if waits:
                # Owner, 2026-12-23: the edit is saved as the held result.
                on_ai = held_hand_edits.on_ai_regrade(earlier_hold)
                if not on_ai and held_hand_edits.numbers(
                    submission
                ) == held_hand_edits.numbers(row):
                    # Ruling 6 (SM Q2): a hand-only hold brought back to the
                    # released numbers is cleared; no email, no history.
                    if earlier_hold is not None:
                        drop_feedback_edits(
                            row, FeedbackWording.HELD, cause=CAUSE_DISCARDED
                        )
                        # As if the edit never was, its time included.
                        row.regraded_at = held_hand_edits.released_regraded_at(row)
                        row.pending_result = None
                        row.pending_graded_at = None
                        row.save(
                            update_fields=[
                                "pending_result",
                                "pending_graded_at",
                                "regraded_at",
                            ]
                        )
                        held_hand_edits.emit(
                            row, request.user, held_hand_edits.HELD_CLEARED
                        )
                else:
                    if earlier_hold is None:
                        # Its words are the released ones: so are its edits
                        # (ruling 8).
                        copy_released_edits_to_held(row)
                        row.pending_graded_at = row.graded_at
                    elif not held_hand_edits.by_hand(earlier_hold):
                        # Epic I-2: the AI re-grade this edit changes goes
                        # to the history; a later edit of the teacher's own
                        # held edit records nothing.
                        grade_history.write(
                            replaced_held,
                            replaced_by=ReplacedBy.TEACHER_EDIT,
                            held_outcome=HeldOutcome.REPLACED_WHILE_HELD,
                            actor=request.user,
                        )
                    row.pending_result = held_hand_edits.payload(
                        submission,
                        on_ai=on_ai,
                        regraded_at=held_hand_edits.released_regraded_at(row),
                    )
                    # As a hand edit always has: a formatting task queued for
                    # the result before this edit no longer writes.
                    row.regraded_at = submission.regraded_at
                    row.save(
                        update_fields=[
                            "pending_result",
                            "pending_graded_at",
                            "regraded_at",
                        ]
                    )
                    held_hand_edits.emit(row, request.user, held_hand_edits.HELD_EDITED)
                submission = row
            else:
                # Epic I-2: the released result, and a held re-grade this edit
                # approves and edits at once (today the unedited AI re-grade
                # would be lost), go to the history. No refusal follows.
                grade_history.write(
                    replaced, replaced_by=ReplacedBy.TEACHER_EDIT, actor=request.user
                )
                if held:
                    grade_history.write(
                        replaced_held,
                        replaced_by=ReplacedBy.TEACHER_EDIT,
                        held_outcome=HeldOutcome.APPROVED,
                        actor=request.user,
                    )
                submission.result_source = GradeSource.TEACHER_EDIT
                if held:
                    # The released result's other columns (its grading time, label,
                    # review tier...) and the emptied hold.
                    fields += [name for name in PROMOTION_FIELDS if name not in fields]
                    # Epic E3 (owner Q6, Q7): an approval. Here, after every
                    # refusal above, so a refused edit changes no feedback edit.
                    hand_over_held_edits(submission)
                submission.save(update_fields=fields)
            # The teacher's AI summary is not refreshed either: it is shown
            # as out of date (classrooms/summary_freshness.py).

        if submission.is_published and not waits:
            notify_student_of_graded_submission(submission, is_update=True)

        response_serializer = StudentSubmissionDetailSerializer(submission)
        return Response(response_serializer.data, status=HTTP_200_OK)

    @extend_schema(
        tags=["07 Student Submissions"],
        summary=REFRESH_FEEDBACK_SUMMARY,
        description=REFRESH_FEEDBACK_DESCRIPTION,
        request=RefreshFeedbackRequestSerializer,
        responses=refresh_feedback_responses(
            StudentSubmissionFormattedGradeAsyncSerializer
        ),
    )
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
        url_path="refresh-feedback",
        url_name="refresh-feedback",
    )
    def refresh_feedback(self, request, pk=None):
        """The teacher asks for the feedback to be worded again (owner,
        2026-12-02). The current feedback stays until the task has written
        the new one."""
        submission = self.get_object()
        # Both refusals in the house coded envelope (SM review 2026-12-03).
        if not submission.feedback:
            return coded_response(
                CodedError(
                    ReasonCode.SUBMISSION_NOT_GRADED,
                    variant="refresh_feedback",
                    remediation=REFRESH_FEEDBACK_NOT_GRADED_NEXT,
                )
            )
        if submission.pending_result is not None:
            return coded_response(CodedError(ReasonCode.REGRADE_AWAITING_APPROVAL))
        # Epic E3 (owner, 2026-12-22): new feedback replaces the teacher's
        # edits, so a refresh of edited feedback needs the teacher's
        # confirmation (W9), whether or not the page asked first.
        if has_released_edits(submission) and request.data.get("replace_edits") not in (
            True,
            "true",
        ):
            return coded_response(CodedError(ReasonCode.FEEDBACK_HAS_EDITS))
        try:
            task = self._queue_formatter(submission)
        except Exception as exc:  # noqa: BLE001 - answered in the house format
            # The task's own record already holds the failure. The current
            # feedback is untouched and stays out of date. Ids and the error's
            # class only: a broker error's text can carry a connection address,
            # and the prompt holds the student's name. Every failure to queue
            # answers as a broker outage does (grade-async's clean 503), never
            # a bare 500.
            logger.error(
                "Feedback refresh not queued: submission=%s error=%s",
                submission.pk,
                # an unreachable broker arrives wrapped; name what it was
                type(exc.__cause__ or exc).__name__,
            )
            raise ProcessingTemporarilyUnavailable() from exc
        serializer = StudentSubmissionFormattedGradeAsyncSerializer(
            {
                "submission_id": submission.id,
                "task_id": task.id,
                "message": REFRESH_FEEDBACK_STARTED,
            }
        )
        return Response(serializer.data, status=HTTP_202_ACCEPTED)

    @extend_schema(
        tags=["07 Student Submissions"],
        operation_id="batch_upload_student_submissions",
        summary="Batch upload student submissions for an assignment",
        description="""
    Allows a **teacher** to upload multiple student submissions for a specific assignment in a single request.

    Each uploaded file represents a student's submission.
    The system will process each submission **asynchronously** using Celery workers.


    ### Background Processing

    Each uploaded file produces a **separate Celery task**.
    The returned `task_ids` can be used to track processing progress.

    ### Example Use Case

    Teacher uploads **30 scanned assignment papers**.

    The system:

    - starts 30 background tasks
    - extracts answers from each submission
    - creates submissions
    - returns 30 task IDs immediately.

    This avoids request timeouts and allows scalable parallel processing.
    """,
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "answers": {
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                        "description": "List of assignment submission files to upload.",
                    }
                },
                "required": ["answers"],
            }
        },
        responses={
            202: OpenApiResponse(
                description="Batch upload accepted and background tasks started.",
                response=DoorBatchUploadResponseSerializer,
            ),
            400: OpenApiResponse(
                description="Bad request. No files were uploaded or invalid request format.",
                examples=[
                    OpenApiExample(
                        "No files uploaded",
                        value={"detail": "No files uploaded. Please try again."},
                    )
                ],
            ),
            403: OpenApiResponse(
                description="Permission denied. User is not a teacher.",
            ),
        },
    )
    @action(
        detail=False,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
        url_path=r"(?P<assignment_id>[-\w]+)/batch-upload",
    )
    def batch_upload(self, request, assignment_id=None):
        assignment = _assignment_taught_by(assignment_id, request.user)
        files = request.FILES.getlist("answers")

        if not files:
            raise ParseError("No files uploaded. Please try again.")

        # B1b-5 (SM Q2): shared with the retry of a stopped item.
        prompt = BATCH_UPLOAD_PROMPT

        # H-180 / H-223: before the session or any task exists, the door
        # walks the files with a running balance. A file that does not fit
        # is parked as its own item below; only when no file fits is the
        # batch refused. A file too large to read counts as "cannot say"
        # (it is that file's own item below, FR-A-07).
        estimates = {}
        parked = parked_files(
            request.user, assignment, files, prompt, estimates_out=estimates
        )
        if parked and len(parked) == len(files):
            # A teacher-only route: the batch is billed to the caller.
            return batch_refusal_response(request.user)

        session = BatchUploadSession.objects.create(
            teacher=request.user,
            assignment=assignment,
            task_type=BatchUploadType.SUBMISSION,
            total_files=len(files),
        )
        door = DoorHold(request.user, assignment, len(files) - len(parked))

        tasks_data = []
        task_ids = []

        # H-223: every parked file is recorded BEFORE any file is launched.
        # launch_processing_task dispatches at once, so a park recorded after
        # an earlier file's item STARTED would be read as a mid-batch stop
        # (batch_credit_refusal: the session stamped, the rest stopped).
        # Owner 2026-11-18: each parked file is kept, as an accepted one is,
        # so it is retried by hand after a top-up with no re-upload.
        parked_items = {
            index: record_parked_item(
                requested_by=request.user,
                task_type=BackgroundTaskType.BATCH_ANSWER_UPLOAD,
                error=error,
                uploaded_file=files[index],
                batch_session=session,
                assignment=assignment,
                item_index=index + 1,
            )
            for index, error in parked.items()
        }

        # FR-A-07 (S7a): every file is an item. One too large for the batch
        # fails as ITS item (413 FILE_TOO_LARGE) and the others still run;
        # the whole batch is never refused, nor left half-queued.
        for item_index, uploaded_file in enumerate(files, start=1):
            try:
                # S6: a 0-byte file fails as its item in the task (type
                # first, then SUBMISSION_EMPTY), like any other file.
                validate_upload_size(uploaded_file, allow_empty=True)
            except PayloadTooLarge as exc:
                refused = record_refused_item(
                    requested_by=request.user,
                    task_type=BackgroundTaskType.BATCH_ANSWER_UPLOAD,
                    error=exc,
                    batch_session=session,
                    assignment=assignment,
                    file_name=uploaded_file.name,
                    item_index=item_index,
                )
                tasks_data.append(
                    batch_entry(uploaded_file.name, refused.id, ITEM_REFUSED, error=exc)
                )
                continue

            if item_index - 1 in parked_items:
                # H-223: parked (recorded and kept above); retried after a top-up.
                tasks_data.append(
                    batch_entry(
                        uploaded_file.name,
                        parked_items[item_index - 1].id,
                        ITEM_PARKED,
                        error=parked[item_index - 1],
                    )
                )
                continue

            # Epic B1b-5 (08b §3.2): the file is kept first (heavy
            # rasterization still happens in the task); its row is written
            # with the item, in one transaction.
            door_file = DoorFile(uploaded_file)

            # Trigger individual async tasks for each paper
            # This allows parallel processing in Celery
            with transaction.atomic():
                processing_task = create_processing_task(
                    requested_by=request.user,
                    task_type=BackgroundTaskType.BATCH_ANSWER_UPLOAD,
                    batch_session=session,
                    assignment=assignment,
                    file_name=uploaded_file.name,
                    meta={"step": "Queued for batch answer extraction"},
                    item_index=item_index,
                )
                door_file.attach(processing_task)
            file_payload = door_file.payload()
            if not door.hold(processing_task, estimates.get(item_index - 1)):
                # Epic B1a: the file's hold lost a race for the free balance.
                # N1 (owner, 2026-11-19): parked, as a file parked at the door is;
                # its siblings keep their holds and run (no mid-batch stop).
                lost_race = door.refusal(estimates.get(item_index - 1))
                mark_processing_task_failure(processing_task.id, lost_race, parked=True)
                tasks_data.append(
                    batch_entry(
                        uploaded_file.name,
                        processing_task.id,
                        ITEM_PARKED,
                        error=lost_race,
                    )
                )
                continue
            task_id = launch_at_door(
                launch_processing_task,
                upload_answers_engine_async,
                processing_task,
                str(assignment.id),
                file_payload,
                prompt,
                str(request.user.id),
                session_id=str(session.id),
                file_name=uploaded_file.name,
            )
            tasks_data.append(
                batch_entry(
                    uploaded_file.name,
                    processing_task.id,
                    ITEM_ACCEPTED,
                    task_id=task_id,
                )
            )
            task_ids.append(task_id)
        # Door-close fix: every file this request will hold is attached.
        door.seal()

        emit(
            AuditAction.SUBMISSION_UPLOAD,
            actor=request.user,
            request=request,
            target_type="Assignment",
            target_id=assignment.id,
            outcome=AuditOutcome.SUCCESS,
            metadata={"assignment_id": str(assignment.id), "file_count": len(files)},
        )

        data = {
            "session_id": session.id,
            "message": f"Batch processing started for {len(files)} files",
            "tasks": tasks_data,
        }

        serializer = DoorBatchUploadResponseSerializer(data)

        return Response(
            serializer.data,
            status=HTTP_202_ACCEPTED,
        )

    @extend_schema(
        tags=["07 Student Submissions"],
        summary="Publish a student's grade",
        description="Release the grade and feedback to the student. Only works if the submission has been graded.",
        responses={
            200: StudentSubmissionDetailSerializer,
            400: OpenApiResponse(description="Submission is not graded yet"),
            404: OpenApiResponse(description="Submission not found"),
        },
    )
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher],
        url_path="publish",
    )
    def publish_grade(self, request, pk=None):
        submission = self.get_object()

        # A submission is publishable only when grading actually finished:
        # BOTH a grading timestamp and a score. Requiring only one let a
        # half-graded row (graded_at set by a run that failed before
        # persisting a score, or vice versa) be published, emailing the
        # student about a grade that doesn't exist.
        if not submission.graded_at or submission.score is None:
            # Catalogue F (Epic A S7d): coded SUBMISSION_NOT_GRADED, still a
            # 400.
            return coded_response(CodedError(ReasonCode.SUBMISSION_NOT_GRADED))

        # H-279: publishing is the teacher's approval of a held re-grade.
        # The newest held result is released (owner, 2026-11-03), under the
        # row lock, so of two clicks one promotes; the student gets the
        # update email from the promotion. A row released by this same
        # request (it cannot hold a result, but if it did) is told once, by
        # the release below.
        promoted = promote_pending(submission.pk, actor=request.user)
        if promoted is not None:
            submission = promoted

        # Conditional UPDATE as an atomic claim: two concurrent publish
        # requests both saw is_published=False above, but only one matches
        # this WHERE clause — so the student gets exactly one notification
        # instead of one per click.
        # Epic A S4: through record_bulk, which writes the GRADE_CHANGE
        # (is_published false -> true) for the row it actually flipped.
        newly_published = history.record_bulk(
            StudentSubmission.objects.filter(pk=submission.pk, is_published=False),
            is_published=True,
        )
        submission.is_published = True

        if newly_published:
            notify_student_of_graded_submission(submission)
            # A queryset update bypasses post_save, so the cache-invalidation
            # receiver never fires; without this a student polling their
            # submission keeps seeing it unpublished (and their grade
            # withheld) for up to CACHE_TTL after the teacher published it.
            invalidate_submission_caches(submission)

        serializer = StudentSubmissionDetailSerializer(
            submission, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=HTTP_200_OK)

    @extend_schema(
        tags=["07 Student Submissions"],
        summary="Resolve a grader-disagreement review as 'AI grade confirmed'",
        request=None,
        responses={HTTP_200_OK: StudentSubmissionDetailSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path="mark-reviewed",
        url_name="mark-reviewed",
    )
    def mark_reviewed(self, request, pk=None):
        """
        The teacher looked at both graders' rationales and confirms the
        stored grade stands. Clears the review-queue flag and records the
        resolution — the "AI was right" label the future eval loop
        consumes. (The other resolution path is update-grade, which
        records "overridden".)
        """
        submission = self.get_object()

        # Conditional UPDATE claim, same pattern as publish: of two racing
        # requests only one matches needs_review=True, so the resolution
        # entry is appended exactly once. Already-resolved submissions are
        # an idempotent no-op, not an error.
        # Epic A S4 (SM R1): record_bulk writes the GRADE_CHANGE
        # (needs_review true -> false); the actor is the "by", the event time
        # the "at". review_reasons (grader text) is never tracked.
        resolved = history.record_bulk(
            StudentSubmission.objects.filter(pk=submission.pk, needs_review=True),
            needs_review=False,
            review_reasons=(submission.review_reasons or [])
            + [
                {
                    "resolved": "confirmed",
                    "by": str(request.user.id),
                    "at": timezone.now().isoformat(),
                }
            ],
        )
        if resolved:
            submission.refresh_from_db(fields=["needs_review", "review_reasons"])
            # A queryset update bypasses post_save, so the cache-invalidation
            # receiver never fires; without this the cached detail payload
            # keeps reporting needs_review=true for up to CACHE_TTL.
            invalidate_submission_caches(submission)

        serializer = StudentSubmissionDetailSerializer(
            submission, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=HTTP_200_OK)
