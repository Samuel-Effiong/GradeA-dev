import contextlib
import hashlib
import json
import logging
import re
import uuid
from io import BytesIO
from urllib.parse import quote

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_celery_beat.models import ClockedSchedule, PeriodicTask
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    NotFound,
    ParseError,
    PermissionDenied,
    ValidationError,
)
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ai_processor.exceptions import AssignmentGenerationFailedError
from ai_processor.serializers import AssignmentGeneratorSerializer
from ai_processor.services import ai_processor  # pdf_service
from assignments.exceptions import FileUnreadableError
from assignments.upload_door import (
    ITEM_ACCEPTED,
    ITEM_PARKED,
    ITEM_REFUSED,
    DoorHold,
    batch_entry,
    batch_refusal_response,
    launch_at_door,
    parked_files,
)
from assignments.upload_prompts import BATCH_UPLOAD_PROMPT
from audit import history
from audit.emitter import emit
from audit.enums import AuditAction, AuditOutcome, ReasonCode
from AutoGrader.error_messages import describe_user_error
from AutoGrader.pagination import StandardPageNumberPagination
from AutoGrader.reason_codes import (
    REQUEST_TOO_LARGE_REMEDIATION,
    CodedError,
    coded_entry,
    coded_response,
)
from AutoGrader.uploads import (
    PayloadEmpty,
    PayloadTooLarge,
    UploadRequestCapMixin,
    validate_upload_size,
)
from billing.access_control import AIFeatureNotAvailableError
from billing.errors import (
    EmptyWalletError,
    InsufficientCreditsError,
    is_individual_teacher,
)
from billing.holds import metered_unit
from billing.job_ref import ai_job_schema, settled_job_id, tracking, with_ai_job_id
from billing.refunds import unreturned_charges
from billing.refusals import log_refusal, refusal_response
from classrooms.models import (
    COURSE_ACCESS_ENROLLMENT_STATUSES,
    Topic,
    reachable_courses,
    teacher_can_reach_course,
    teacher_course_access_q,
)
from classrooms.permissions import IsTeacher, IsTeacherOrReadOnly
from classrooms.serializers import TopicSerializer
from lessons import access as lesson_access
from lessons import retrieval as lesson_retrieval
from students.grading_gates import ensure_gradable
from students.kept_uploads import DoorFile
from students.models import BackgroundTaskType, BatchUploadSession, BatchUploadType
from students.task_tracking import (
    create_processing_task,
    launch_processing_task,
    mark_processing_task_failure,
    record_parked_item,
    record_refused_item,
)
from tags import services as tag_services
from tags.assignment_field import filter_by_tags, prefetch_tags, tags_enabled
from tags.services import MAX_TAGS_PER_ASSIGNMENT
from users.mixins import UserCacheMixin
from users.models import UserTypes
from users.permissions import HasCreditBalance

from . import category_fields, pending
from .duplicates import save_new_assignment
from .file_uploads import sha256_of_uploaded_file, upload_assignment_file
from .models import AssignmentGenerationMessage  # Rubric
from .models import (
    Assignment,
    AssignmentGenerationRole,
    AssignmentGenerationSession,
    AssignmentStatus,
)
from .pdf_cache import get_or_render
from .pdf_document import render_assignment_pdf
from .pdf_renderer import PDFRendererBusy
from .publishing import set_status
from .serializers import (  # RubricSerializer,; AssignmentGradeAllSubmissionsSerializer,
    AssignmentCreateResponseSerializer,
    AssignmentDetailSerializer,
    AssignmentDetailStudentSerializer,
    AssignmentGenerationSessionDetailSerializer,
    AssignmentGenerationSessionSerializer,
    AssignmentListSerializer,
    AssignmentListStudentSerializer,
    AssignmentSerializer,
    AssignmentTextSerializer,
    BatchUploadResponseSerializer,
    DoorBatchUploadResponseSerializer,
    GeneratedAssignmentSerializer,
    PublishAllGradesResponseSerializer,
    SaveGeneratedAssignmentDraftSerializer,
    ScheduledGradingResponseSerializer,
    ScheduleGradingSerializer,
)
from .services import (
    QUESTION_NUMBERS_PUT_IN_ORDER,
    AssignmentProcessingService,
    ai_assignment_content_only,
    number_questions_in_order,
)
from .tasks import _dispatch_tracked_grading  # grade_all_submissions,
from .tasks import grade_engine_async  # noqa: F401 (tests patch it here)
from .tasks import (
    extract_assignment_background_task,
    update_assignment_background_task,
    upload_assignment_async,
)

logger = logging.getLogger(__name__)


def _lessons_on():
    return bool(getattr(settings, "LESSONS_ENABLED", False))


class _ReferenceUnreadable(Exception):
    """E4: the session's reference lesson is no longer readable (the house
    404, not the "session no longer exists" reply)."""


@contextlib.contextmanager
def _reading_the_reply():
    """A reply that parsed but is no assignment (not an object, or a draft
    the serializer refuses) is a failed generation, like one that didn't
    parse. A fault of our own, such as the database's, is left as it is."""
    try:
        yield
    except (
        ValidationError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
    ) as e:
        # The type only: a validation error can quote the reply.
        raise AssignmentGenerationFailedError(
            detail=f"unusable reply: {type(e).__name__}"
        ) from e


def _generation_error(error=None):
    """The answer to a generation that failed for any other reason."""
    return Response(
        {
            "error": describe_user_error(
                error,
                fallback_message=(
                    "We couldn't generate an assignment right now. "
                    "Please try again in a moment."
                ),
            )
        },
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


def _not_graded_entries(submissions):
    """publish-all's skipped list (catalogue F, Epic A S7d): one coded entry
    per submission not yet graded (no graded_at, or no score), ids only."""
    return [
        coded_entry(
            CodedError(ReasonCode.SUBMISSION_NOT_GRADED),
            submission_id=str(submission_id),
            student_id=str(student_id),
            status="skipped",
        )
        for submission_id, student_id in submissions.order_by(
            "submission_date", "pk"
        ).values_list("pk", "student_id")
    ]


def typed_extraction_content(raw_input):
    """What the AI is handed for a teacher's typed text: the same short
    instruction on all four typed paths (create, create-async, PATCH,
    update-async), and the text itself under "raw_input" so a long document
    is split into chunks on an edit as on create (owner 2026-12-02, G3)."""
    text = f"""
        Analyze the text of an educational assignment and return a valid JSON

        ### Assignment Details
        {raw_input}

        ### End of Assignment Details

        IMPORTANT: Return only valid JSON matching the required structure.
        Do not include any explanatory text before or after the JSON
        """
    return [{"type": "text", "text": text, "raw_input": raw_input}]


@extend_schema_view(
    list=extend_schema(
        tags=["Assignments"],
        summary="List all assignments",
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
                location=OpenApiParameter.QUERY,
                description="Number of results per page (max 100)",
            ),
            OpenApiParameter(
                name="tags",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                many=True,
                description=(
                    "Teachers only, while tags are switched on (TAGS_ENABLED); "
                    "ignored otherwise. Tag ids, comma separated "
                    "(?tags=<id>,<id>) or repeated (?tags=<id>&tags=<id>). "
                    "Keeps the assignments that carry all of the given tags. "
                    "Only the teacher's own tags count: an id that is not "
                    "theirs, or does not exist, matches nothing (200 with an "
                    "empty list, never 403). More than "
                    f"{MAX_TAGS_PER_ASSIGNMENT} distinct ids also gives an "
                    "empty list, since an assignment carries at most "
                    f"{MAX_TAGS_PER_ASSIGNMENT} tags. A malformed id is a 400."
                ),
            ),
        ],
        responses={
            200: AssignmentListSerializer(many=True),  # Use the standard serializer
        },
        examples=[
            OpenApiExample(
                "Teacher List View",
                value=[
                    {
                        "id": f"{uuid.uuid4()}",
                        "course": "Dummy Course",
                        "topic": "Dummy Topic",
                        "title": "Dummy Assignment",
                        "instructions": "Dummy Instructions",
                        "total_points": 100,
                        "question_count": 1,
                        "assignment_type": "ESSAY",
                        "status": "PENDING",
                        "created_at": timezone.now(),
                        "due_date": timezone.now(),
                        "auto_grade_on_due_date": False,
                        "extraction_confidence": 100,
                        "submission_count": 4,
                        "scheduled_grading_at": None,
                        "grading_task_name": None,
                        "is_grading_scheduled": False,
                    }
                ],
                response_only=True,
                status_codes=[200],
            ),
            OpenApiExample(
                "Student List View",
                value=[
                    {
                        "id": f"{uuid.uuid4()}",
                        "title": "Dummy Assignment",
                        "course": None,
                        "course_title": "Dummy Assignment Title",
                        "topic": None,
                        "status": "PENDING",
                        "due_date": timezone.now(),
                        "score": 95,
                        "total_points": 100,
                        "grade_letter": "A+",
                        "remaining_attempts": 2,
                    }
                ],
                response_only=True,
                status_codes=[200],
            ),
        ],
    ),
    create=extend_schema(
        tags=["Assignments"],
        summary="Create a new assignment synchronously",
        description="""Create a new assignment by providing the assignment details in text format.
        The system will analyze the text and extract structured assignment data.

        `content`: This will contain the json content from TipTap
        """,
        request=AssignmentTextSerializer,
        responses={
            202: OpenApiResponse(
                response=ai_job_schema(AssignmentListSerializer),
                description="Assignment created successfully",
            ),
            400: OpenApiResponse(
                description="Invalid input. Missing required fields or invalid data format"
            ),
            409: OpenApiResponse(
                description=(
                    "ASSIGNMENT_ALREADY_EXISTS: the course already has an "
                    "assignment with this title and text. "
                    "ASSIGNMENT_STILL_PROCESSING: one with this title and "
                    "text is still being processed; `params.task_id` is its "
                    "task. Nothing was processed or charged."
                )
            ),
            502: OpenApiResponse(
                description=(
                    "ASSIGNMENT_EXTRACTION_FAILED: the AI could not turn the "
                    "text into an assignment. Retryable."
                )
            ),
        },
    ),
    retrieve=extend_schema(
        tags=["Assignments"],
        summary="Retrieve an assignment",
        responses={
            200: AssignmentDetailSerializer,  # Use the standard serializer
        },
        examples=[
            OpenApiExample(
                "Teacher Detail View",
                value={
                    "id": f"{uuid.uuid4()}",
                    "title": "Dummy Assignment",
                    "course": None,
                    "topic": None,
                    "status": "PENDING",
                    "raw_input": "Dummy Content",
                    "created_at": timezone.now(),
                    "due_date": timezone.now(),
                    "auto_grade_on_due_date": True,
                    "extraction_confidence": 90,
                    "assignment_type": "ESSAY",
                    "total_points": 100,
                    "question_count": 1,
                    "student_submissions": [],
                    "scheduled_grading_at": None,
                    "grading_task_name": None,
                    "is_grading_scheduled": False,
                },
                response_only=True,
                status_codes=[200],
            ),
            OpenApiExample(
                "Student Detail View",
                value={
                    "id": f"{uuid.uuid4()}",
                    "title": "Dummy Assignment",
                    "course": None,
                    "course_title": "Dummy Assignment Title",
                    "topic": None,
                    "status": "PENDING",
                    "due_date": timezone.now(),
                    "score": 95,
                    "total_points": 100,
                    "grade_letter": "A+",
                    "remaining_attempts": 2,
                    "student_submission_id": f"{uuid.uuid4()}",
                    "performance_summary": "Great job on this assignment!",
                    "assignment_raw_input": {},
                    "student_submission_raw_input": {},
                },
                response_only=True,
                status_codes=[200],
            ),
        ],
    ),
    partial_update=extend_schema(
        tags=["Assignments"],
        summary="Update an assignment",
        description="Update an existing assignment.",
        request=AssignmentTextSerializer,
        responses={
            200: ai_job_schema(AssignmentListSerializer),
            400: OpenApiResponse(description="Invalid input"),
            # 401: OpenApiResponse(description="Authentication credentials were not provided"),
            # 403: OpenApiResponse(description="You do not have permission to perform this action"),
            404: OpenApiResponse(description="Assignment not found"),
            502: OpenApiResponse(
                description=(
                    "ASSIGNMENT_EXTRACTION_FAILED: the AI could not turn the "
                    "text into an assignment. Retryable."
                )
            ),
        },
    ),
    destroy=extend_schema(
        tags=["Assignments"],
        summary="Delete an assignment",
        description="Delete an assignment by ID. This action cannot be undone.",
        responses={
            204: OpenApiResponse(description="Assignment deleted successfully"),
            # 401: OpenApiResponse(description="Authentication credentials were not provided"),
            # 403: OpenApiResponse(description="You do not have permission to perform this action"),
            404: OpenApiResponse(description="Assignment not found"),
        },
    ),
)
class AssignmentViewSet(UploadRequestCapMixin, UserCacheMixin, viewsets.ModelViewSet):
    """
    API endpoint for managing assignments.

    Provides CRUD operations for assignments including:
    - List all assignments
    - Create new assignments
    - Retrieve specific assignments
    - Update assignments
    - Delete assignments

    Assignments can contain multiple questions with various types (objective, essay, etc.)
    and are used to assess student knowledge.
    """

    def finalize_response(self, request, response, *args, **kwargs):
        # H-296: owner-approved success message (was "Request Successful").
        if (
            self.action in ("update", "partial_update")
            and 200 <= response.status_code < 300
        ):
            response.message = "Assignment saved."
        return super().finalize_response(request, response, *args, **kwargs)

    # Owner Q5 A (2026-11-19): at most UPLOAD_REQUEST_MAX_MB a request,
    # refused before the body is read (AutoGrader.uploads).
    capped_upload_actions = {
        "upload_assignment_async": REQUEST_TOO_LARGE_REMEDIATION,
    }
    queryset = Assignment.objects.all()
    serializer_class = AssignmentSerializer
    permission_classes = (IsAuthenticated, IsTeacherOrReadOnly)
    pagination_class = StandardPageNumberPagination
    http_method_names = ["get", "head", "post", "delete", "patch", "options"]
    generation_history_message_limit = 12

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]

    filterset_fields = ["course", "status", "assignment_type", "course__session"]
    search_fields = ["title", "instructions"]
    ordering_fields = ["title", "created_at", "due_date"]

    def get_queryset(self):
        user = self.request.user

        # select_related("course__teacher"): every action that renders a
        # document walks both relations - render_assignment_pdf reads
        # course.name and course.teacher.get_full_name(), and the student
        # list serializer reads course.name per row. Without it those are
        # separate queries per assignment (assignments.tasks
        # .prerender_assignment_pdfs already fetches it this way, so the
        # download path was the odd one out).
        if user.user_type == UserTypes.TEACHER:
            # annotate: AssignmentListSerializer reports submission_count
            # per row, which was one COUNT query each - 20 extra round
            # trips on a default page. distinct=True because the filter
            # backend can join (?course__session=...), and a join would
            # otherwise multiply the count.
            # prefetch_tags: Epic C1's `tags` field, only while the flag is
            # on (one query for the page, none per row).
            queryset = prefetch_tags(
                Assignment.objects.select_related("course__teacher")
                .annotate(
                    annotated_submission_count=Count("submissions", distinct=True)
                )
                .filter(teacher_course_access_q(user, prefix="course__"))
                # order_by is REQUIRED here, not decoration. annotate()
                # puts a GROUP BY on the query, and Django's compiler
                # drops Meta.ordering entirely once that happens
                # (QuerySet.ordered is False for exactly this reason) - so
                # without this the list comes back in whatever order
                # Postgres finds convenient, and paging through it can
                # repeat one assignment while skipping another.
                #
                # "id" is a tiebreaker, not cosmetic: Assignment.title is
                # nullable and not unique, so ordering on title alone
                # leaves same-titled rows in an undefined order and page
                # boundaries can shuffle between requests.
                .order_by("title", "id")
            )
            if self.action == "list":
                # S13: ?tags= (ignored while the tag flag is off).
                queryset = filter_by_tags(queryset, self.request)
            return queryset
        elif user.user_type == UserTypes.STUDENT:
            # The enrollment_status filter is the access boundary, not a
            # tidy-up. Matching on "an enrollment row exists" alone let a
            # WITHDRAWN student - one a teacher had deliberately removed
            # from the course - keep listing and downloading every
            # published assignment and its PDF indefinitely, and let a
            # PENDING student (invited, registration unfinished) read a
            # course they were never notified about and had not yet
            # joined. See COURSE_ACCESS_ENROLLMENT_STATUSES for why these
            # two states and not StudentCourseQuerySet.active().
            return Assignment.objects.select_related("course__teacher").filter(
                course__enrollments__student=user,
                course__enrollments__enrollment_status__in=(
                    COURSE_ACCESS_ENROLLMENT_STATUSES
                ),
                status=AssignmentStatus.PUBLISHED,
            )
        else:
            return Assignment.objects.none()

    def retrieve(self, request, *args, **kwargs):
        try:
            return super().retrieve(request, *args, **kwargs)
        except Http404:
            # One create-async promised and the AI is still reading: its
            # teacher may open it by its id (never cached). Once it is ready
            # it is an assignment like any other, so look again.
            waiting = pending.readable(request.user, kwargs["pk"])
            if waiting is None:
                return super().retrieve(request, *args, **kwargs)
            return Response(self.get_serializer(waiting).data)

    def get_permissions(self):
        # Q4 A (owner 2026-12-02): a typed create starts a billed AI call,
        # so it checks credits first, as upload does (create-async carries
        # the same list on its action).
        if self.action == "create":
            return [IsAuthenticated(), IsTeacherOrReadOnly(), HasCreditBalance()]
        return super().get_permissions()

    def get_serializer_class(self):
        user = self.request.user
        is_student = hasattr(user, "user_type") and user.user_type == UserTypes.STUDENT

        if self.action == "list":
            if is_student:
                return AssignmentListStudentSerializer
            return AssignmentListSerializer
        if self.action == "retrieve":
            if is_student:
                return AssignmentDetailStudentSerializer
            return AssignmentDetailSerializer
        if self.request.method in ["POST", "PUT", "PATCH"]:
            return AssignmentTextSerializer
        return super().get_serializer_class()

    @transaction.atomic
    @with_ai_job_id
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        raw_input = serializer.validated_data.get("raw_input")
        course = serializer.validated_data.get("course")
        topic = serializer.validated_data.get("topic")
        title = serializer.validated_data.get("title")
        due_date = serializer.validated_data.get("due_date")
        auto_grade_on_due_date = serializer.validated_data.get("auto_grade_on_due_date")
        assignment_status = serializer.validated_data.get("status")

        raw_input_hash = hashlib.sha256(raw_input.encode("utf-8")).hexdigest()

        assignment = Assignment(
            topic=topic,
            course=course,
            raw_input=raw_input,
            title=title,
            raw_input_hash=raw_input_hash,
            due_date=due_date,
            auto_grade_on_due_date=auto_grade_on_due_date,
            **category_fields.picked(serializer.validated_data),
        )
        # Q3 = A2: PUBLISHED waits for the processing that follows.
        set_status(assignment, assignment_status, processing_follows=True)
        # Bug 2 (owner 2026-12-03): a duplicate is a coded 409, not a 500.
        save_new_assignment(assignment)
        pending.refuse_if_processing(assignment, request.user)

        emit(
            AuditAction.ASSIGNMENT_CREATE,
            actor=request.user,
            request=request,
            target_type="Assignment",
            target_id=assignment.id,
            outcome=AuditOutcome.SUCCESS,
            metadata={"course_id": str(course.id)},
        )

        content = typed_extraction_content(raw_input)

        assignment = AssignmentProcessingService.update_assignment_from_extraction(
            request.user,
            assignment,
            content,
            raw_input=raw_input,
            keep_existing_title=True,
            generate_raw_input=True,
        )

        serializer = AssignmentListSerializer(assignment)
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        tags=["Assignments"],
        summary="Create an assignment asynchronously",
        description=(
            "Create an assignment in the background. It appears in lists only "
            "once it is ready. Until then GET /assignments/{assignment_id} "
            "answers its teacher, and every other action on that id is a 404. "
            "If processing fails or is cancelled it never appears, and the "
            "same title and text can be sent again."
        ),
        responses={
            202: OpenApiResponse(
                response=AssignmentCreateResponseSerializer,
                description="Assignment creation and extraction task successfully started",
            ),
            400: OpenApiResponse(
                description="Invalid input. Missing required fields or invalid data format"
            ),
            409: OpenApiResponse(
                description=(
                    "ASSIGNMENT_ALREADY_EXISTS: the course already has an "
                    "assignment with this title and text. "
                    "ASSIGNMENT_STILL_PROCESSING: one with this title and "
                    "text is still being processed; `params.task_id` is its "
                    "task. Nothing was processed or charged."
                )
            ),
            500: OpenApiResponse(description="Internal server error"),
        },
    )
    # @require_ai_access
    @action(
        detail=False,
        methods=["post"],
        url_path="create-async",
        url_name="create-async",
        # Q4 A (owner 2026-12-02): credits checked first, as upload does;
        # the viewset's own role check is kept.
        permission_classes=[IsAuthenticated, IsTeacherOrReadOnly, HasCreditBalance],
    )
    def create_async(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        raw_input = serializer.validated_data.get("raw_input")
        course = serializer.validated_data.get("course")
        topic = serializer.validated_data.get("topic")
        title = serializer.validated_data.get("title")
        due_date = serializer.validated_data.get("due_date")
        auto_grade_on_due_date = serializer.validated_data.get("auto_grade_on_due_date")
        assignment_status = serializer.validated_data.get("status")

        raw_input_hash = hashlib.sha256(raw_input.encode("utf-8")).hexdigest()

        assignment = Assignment(
            topic=topic,
            course=course,
            raw_input=raw_input,
            title=title,
            raw_input_hash=raw_input_hash,
            due_date=due_date,
            auto_grade_on_due_date=auto_grade_on_due_date,
            **category_fields.picked(serializer.validated_data),
        )
        # Q3 = A2: PUBLISHED waits for the processing that follows.
        set_status(assignment, assignment_status, processing_follows=True)
        # Owner 2026-12-13: not an Assignment until the AI has read it, so
        # nothing shows it. Committed before the dispatch: the worker reads
        # these rows.
        processing_task = pending.claim(assignment, requested_by=request.user)
        task = launch_processing_task(
            extract_assignment_background_task,
            processing_task,
            str(request.user.id),
            str(assignment.id),
            typed_extraction_content(raw_input),
            raw_input=raw_input,
            keep_existing_title=True,
        )

        data = {
            "assignment_id": assignment.id,
            "task_id": task.id,
            "message": "Assignment extraction started",
            "requested_status": assignment.requested_status,
        }

        serializer = AssignmentCreateResponseSerializer(data)

        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    def perform_destroy(self, instance):
        """DRF's default destroy() calls this - no override existed before,
        so ASSIGNMENT_DELETE was never audited (Epic A §6)."""
        assignment_id = instance.id
        course_id = instance.course_id
        instance.delete()
        emit(
            AuditAction.ASSIGNMENT_DELETE,
            actor=self.request.user,
            request=self.request,
            target_type="Assignment",
            target_id=assignment_id,
            outcome=AuditOutcome.SUCCESS,
            metadata={"course_id": str(course_id)} if course_id else {},
        )

    def normalize(self, data):
        return json.loads(json.dumps(data, sort_keys=True))

    def detect_ai_assignment_override(self, assignment, updated_data):
        if not assignment.ai_generated:
            return

        ai_snapshot = self.normalize(assignment.ai_raw_payload)

        teacher_version = self.normalizer(
            {
                "title": updated_data.get("title"),
                "instructions": updated_data.get("instructions"),
                "questions": updated_data["questions"],
            }
        )

        if ai_snapshot != teacher_version:
            assignment.was_overridden = True
            assignment.overridden_at = timezone.now()

    @with_ai_job_id
    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(
            instance=instance, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        raw_input = serializer.validated_data.get("raw_input")
        picked = category_fields.picked(serializer.validated_data)

        if raw_input:
            # The permission raises the coded refusal itself; a False (no
            # signed-in user) is answered with the same refusal (owner
            # 2026-12-03, "proper format").
            if not HasCreditBalance().has_permission(request, self):
                raise EmptyWalletError(
                    "Credit wallet is empty",
                    individual=is_individual_teacher(request.user),
                )

            content = typed_extraction_content(raw_input)

            # G4: a title sent with the text is the teacher's and is kept,
            # as is the stored one. Q3 = A2: PUBLISHED waits for processing.
            instance.title = serializer.validated_data.get("title", instance.title)
            # Checked together above; the extraction's save below stores them
            # with the new questions, so a failed one changes nothing.
            instance.course = serializer.validated_data.get("course", instance.course)
            instance.topic = serializer.validated_data.get("topic", instance.topic)
            instance.due_date = serializer.validated_data.get(
                "due_date", instance.due_date
            )
            instance.auto_grade_on_due_date = serializer.validated_data.get(
                "auto_grade_on_due_date", instance.auto_grade_on_due_date
            )
            category_fields.apply(instance, picked)
            set_status(
                instance,
                serializer.validated_data.get("status"),
                processing_follows=True,
            )
            instance = AssignmentProcessingService.update_assignment_from_extraction(
                request.user,
                instance,
                content,
                topic=instance.topic,
                raw_input=raw_input,
                keep_existing_title=True,
                generate_raw_input=True,
            )
        else:
            # Q3 = A2: refused before anything changes.
            set_status(
                instance,
                serializer.validated_data.get("status"),
                processing_follows=False,
            )
            instance.title = serializer.validated_data.get("title", instance.title)
            instance.course = serializer.validated_data.get("course", instance.course)
            instance.topic = serializer.validated_data.get("topic", instance.topic)
            instance.due_date = serializer.validated_data.get(
                "due_date", instance.due_date
            )
            instance.auto_grade_on_due_date = serializer.validated_data.get(
                "auto_grade_on_due_date", instance.auto_grade_on_due_date
            )
            category_fields.apply(instance, picked)

            instance.save()

        emit(
            AuditAction.ASSIGNMENT_UPDATE,
            actor=request.user,
            request=request,
            target_type="Assignment",
            target_id=instance.id,
            outcome=AuditOutcome.SUCCESS,
            metadata={
                "course_id": str(instance.course_id),
                "changed_fields": sorted(serializer.validated_data.keys()),
            },
        )

        serializer = AssignmentListSerializer(instance)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Assignments"],
        summary="Update an assignment asynchronously",
        description="""Update an existing assignment asynchronously.

        If `raw_input` is provided, non-AI fields (title, status, topic, due_date, etc.)
        are saved immediately and a background task is dispatched to re-extract and
        re-structure the assignment using AI. The response returns a `task_id` that
        can be polled for completion.\n\n
        If `raw_input` is NOT provided, all fields are updated synchronously and
        the response contains the updated assignment immediately.
        """,
        request=AssignmentTextSerializer,
        responses={
            200: AssignmentListSerializer,
            202: OpenApiResponse(
                response=AssignmentCreateResponseSerializer,
                description="AI re-extraction started — task_id returned for polling",
            ),
            400: OpenApiResponse(description="Invalid input"),
            404: OpenApiResponse(description="Assignment not found"),
        },
    )
    # @require_ai_access
    @action(
        detail=True,
        methods=["patch"],
        url_path="update-async",
        url_name="update-async",
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
    )
    def update_async(self, request, pk=None, *args, **kwargs):
        """Async variant of partial_update. Saves metadata immediately, re-extracts AI content in background."""
        instance = self.get_object()
        # get_serializer, not a bare AssignmentTextSerializer(...): the
        # course-ownership check needs the request in context (H-18).
        serializer = self.get_serializer(
            instance=instance, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)

        raw_input = serializer.validated_data.get("raw_input")
        topic = serializer.validated_data.get("topic", instance.topic)

        # Q3 = A2: PUBLISHED waits for the processing queued below, or is
        # refused when there is none - before anything is saved.
        set_status(
            instance,
            serializer.validated_data.get("status"),
            processing_follows=bool(raw_input),
        )
        # Always commit the non-AI fields synchronously so the teacher
        # sees their metadata changes immediately regardless of AI status.
        instance.title = serializer.validated_data.get("title", instance.title)
        instance.course = serializer.validated_data.get("course", instance.course)
        instance.topic = topic
        instance.due_date = serializer.validated_data.get("due_date", instance.due_date)
        instance.auto_grade_on_due_date = serializer.validated_data.get(
            "auto_grade_on_due_date", instance.auto_grade_on_due_date
        )
        category_fields.apply(
            instance, category_fields.picked(serializer.validated_data)
        )
        instance.save()

        emit(
            AuditAction.ASSIGNMENT_UPDATE,
            actor=request.user,
            request=request,
            target_type="Assignment",
            target_id=instance.id,
            outcome=AuditOutcome.SUCCESS,
            metadata={
                "course_id": str(instance.course_id),
                "changed_fields": sorted(serializer.validated_data.keys()),
            },
        )

        if raw_input:
            content = typed_extraction_content(raw_input)

            processing_task = create_processing_task(
                requested_by=request.user,
                task_type=BackgroundTaskType.ASSIGNMENT_REEXTRACTION,
                assignment=instance,
                meta={"step": "Queued for assignment re-extraction"},
            )
            task = launch_processing_task(
                update_assignment_background_task,
                processing_task,
                str(request.user.id),
                str(instance.id),
                content,
                raw_input=raw_input,
                topic_id=str(topic.id) if topic else None,
            )

            data = {
                "assignment_id": instance.id,
                "task_id": task.id,
                "message": "Assignment update and re-extraction started",
                "requested_status": instance.requested_status,
            }
            return Response(
                AssignmentCreateResponseSerializer(data).data,
                status=status.HTTP_202_ACCEPTED,
            )

        # No raw_input — return updated assignment immediately
        return Response(
            AssignmentListSerializer(instance).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        tags=["Assignments"],
        summary="Associate an assignment with a topic",
        description="Associate an existing assignment with a specific topic.",
        request=None,
        parameters=[
            OpenApiParameter(
                name="topic_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="The UUID of the topic to associate with the assignment",
                required=True,
            ),
        ],
        responses={
            200: TopicSerializer,
            400: OpenApiResponse(description="Invalid input"),
            404: OpenApiResponse(description="Assignment or Topic not found"),
        },
    )
    @action(
        detail=True,
        methods=["PATCH"],
        url_path="associate-topic",
        url_name="associate-topic",
    )
    def associate_topic(self, request, pk=None):
        assignment = self.get_object()
        topic_id = request.query_params.get("topic_id")

        if not topic_id:
            raise ParseError("Choose a topic first.")

        topic = get_object_or_404(Topic, id=topic_id)

        if topic.course != assignment.course:
            raise ParseError("Topic must belong to the same course as the assignment.")

        assignment.topic = topic
        assignment.save()

        serializer = TopicSerializer(topic)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Assignments"],
        exclude=True,
        summary="Upload assignment files (images or PDFs)",
        description="This endpoint allows users to upload one or more files. "
        "The files can be either images (JPEG, PNG, etc.) or PDFs. "
        "The system will process each file based on its type.",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "course": {
                        "type": "string",
                        "format": "uuid",
                        "description": "The UUID of the course this assignment belongs",
                    },
                    "topic": {
                        "type": "string",
                        "format": "uuid",
                        "nullable": True,
                        "description": "(Optional) The UUID of the topic this assignment belongs",
                    },
                    "assignments": {
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                        "description": "A list of files to upload. You can select one or multiple files to upload.",
                    },
                },
            }
        },
        responses={
            201: AssignmentDetailSerializer,
            400: {
                "description": "Bad Request. No files were uploaded or invalid file data.",
                "example": {"error": "No files were uploaded."},
            },
            415: {
                "description": "Unsupported Media Type. The uploaded file format is not allowed.",
                "example": {
                    "error": "File 'unsupported.txt' has an unsupported format. Only images and PDFs are allowed."
                },
            },
        },
    )
    # @require_ai_access
    @action(
        detail=False,
        methods=["POST"],
        url_path="upload",
        url_name="upload",
        permission_classes=[IsAuthenticated, IsTeacher],
    )
    def upload_assignment(self, request, *args, **kwargs):
        course_id = request.data.get("course")
        if not course_id:
            raise ParseError("Choose a course first.")

        # Validate course exists and user has access to it
        try:
            course = get_object_or_404(reachable_courses(request.user), id=course_id)
        except (ValueError, ValidationError):
            raise ParseError(
                "We couldn't find that course. Go back and select it again."
            ) from Exception
        except Http404:
            raise NotFound(
                "Course not found or you don't have access to it."
            ) from Http404

        topic_value = request.data.get("topic", "")
        topic_id = topic_value.strip() if isinstance(topic_value, str) else None

        if topic_id:
            # Scoped to the course that was just confirmed to belong to
            # this teacher. An unscoped Topic lookup here accepted ANY
            # topic id: the assignment was created in the caller's own
            # course but carrying another teacher's - potentially another
            # school's - topic, whose name is then handed back through the
            # serializers' `topic_name` field. The DRF write paths
            # (AssignmentSerializer.validate) and associate_topic already
            # enforce exactly this rule; these upload actions bypass the
            # serializer, so they have to enforce it themselves.
            topic = get_object_or_404(Topic, id=topic_id, course=course)
        else:
            topic = None

        # Epic E2 (Q3): the category, checked before any file is charged.
        category = category_fields.resolve_upload_category(
            course, request.data.get("category")
        )

        # Access files using request.FILES
        files = request.FILES.getlist("assignments")

        if not files:
            raise ParseError("No files were uploaded.")

        prompt_text = """
        Analyze the image of an educational assignment and return a JSON

        IMPORTANT: Return only valid JSON matching the required structure.
        Do not include any explanatory text before or after the JSON
        """

        successful = []
        failed = []

        # Every file gets its own outcome. A file refused by
        # prepare_ai_content used to escape this loop and turn the whole
        # request into a 400 after earlier files had already been extracted,
        # charged and saved - so a teacher retrying the "failed" request paid
        # for those files again. upload_assignment_file also answers a file
        # that was already uploaded with its existing assignment, uncharged.
        for uploaded_file in files:
            file_name = getattr(uploaded_file, "name", "unknown_file")

            if not isinstance(uploaded_file, UploadedFile):
                failed.append(
                    {
                        "file_name": file_name,
                        "error": (
                            "The uploaded file appears to be malformed or corrupted. "
                            "Please ensure it is a valid, readable file and "
                            "try uploading again."
                        ),
                    }
                )
                continue

            try:
                validate_upload_size(uploaded_file)
            except (PayloadTooLarge, PayloadEmpty) as exc:
                failed.append({"file_name": file_name, "error": str(exc.detail)})
                continue

            try:
                # B1b-7 D7-e: one job per file, so each item names its own.
                with tracking() as jobs:
                    outcome = upload_assignment_file(
                        request.user,
                        uploaded_file,
                        prompt_text,
                        course=course,
                        topic=topic,
                        **({"category": category} if category else {}),
                        sha256=sha256_of_uploaded_file(uploaded_file),
                    )

                successful.append(
                    {
                        "file_name": file_name,
                        "assignment": AssignmentListSerializer(outcome.assignment).data,
                        "already_uploaded": outcome.already_uploaded,
                        "ai_job_id": settled_job_id(jobs),
                    }
                )

            except Exception as e:
                logger.error(
                    "Failed to extract assignment from file %s", file_name, exc_info=e
                )
                failed.append(
                    {
                        "file_name": file_name,
                        "error": describe_user_error(
                            e,
                            fallback_message=(
                                "Could not extract an assignment from this "
                                "file. Please check the file format and try "
                                "again."
                            ),
                        ),
                    }
                )

        response_data = {
            "successful": successful,
            "failed": failed,
            "summary": {
                "total": len(files),
                "successful": len(successful),
                "failed": len(failed),
            },
        }

        if successful and failed:
            return Response(response_data, status=status.HTTP_207_MULTI_STATUS)

        if successful:
            return Response(successful, status=status.HTTP_201_CREATED)

        # `files` is never empty here, so every file landed in one of the
        # two lists: no successes means every file failed.
        return Response(failed, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        tags=["Assignments"],
        summary="Upload assignment files (images or PDFs)",
        description="This endpoint allows users to upload one or more files. "
        "The files can be either images (JPEG, PNG, etc.) or PDFs. "
        "The system will process each file based on its type.",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "course": {
                        "type": "string",
                        "format": "uuid",
                        "description": "The UUID of the course this assignment belongs",
                    },
                    "topic": {
                        "type": "string",
                        "format": "uuid",
                        "nullable": True,
                        "description": "(Optional) The UUID of the topic this assignment belongs",
                    },
                    "assignments": {
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                        "description": "A list of files to upload. You can select one or multiple files to upload.",
                    },
                },
            }
        },
        responses={
            201: DoorBatchUploadResponseSerializer,
            400: {
                "description": "Bad Request. No files were uploaded or invalid file data.",
                "example": {"error": "No files were uploaded."},
            },
            415: {
                "description": "Unsupported Media Type. The uploaded file format is not allowed.",
                "example": {
                    "error": "File 'unsupported.txt' has an unsupported format. Only images and PDFs are allowed."
                },
            },
        },
    )
    # @require_ai_access
    @action(
        detail=False,
        methods=["POST"],
        url_path="upload-async",
        url_name="upload-async",
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
    )
    def upload_assignment_async(self, request, *args, **kwargs):
        course_id = request.data.get("course")
        if not course_id:
            raise ParseError("Choose a course first.")

        # Validate course exists and user has access to it
        course = get_object_or_404(reachable_courses(request.user), id=course_id)

        topic_value = request.data.get("topic", "")
        topic_id = topic_value.strip() if isinstance(topic_value, str) else None

        if topic_id:
            # Scoped to the course that was just confirmed to belong to
            # this teacher. An unscoped Topic lookup here accepted ANY
            # topic id: the assignment was created in the caller's own
            # course but carrying another teacher's - potentially another
            # school's - topic, whose name is then handed back through the
            # serializers' `topic_name` field. The DRF write paths
            # (AssignmentSerializer.validate) and associate_topic already
            # enforce exactly this rule; these upload actions bypass the
            # serializer, so they have to enforce it themselves.
            topic = get_object_or_404(Topic, id=topic_id, course=course)
        else:
            topic = None

        # Epic E2 (Q3): the category, checked before any file is charged.
        category = category_fields.resolve_upload_category(
            course, request.data.get("category")
        )

        # Access files using request.FILES
        files = request.FILES.getlist("assignments")

        if not files:
            raise ParseError("No files were uploaded. Please try again")

        # B1b-5 (SM Q2): shared with the retry of a stopped item.
        prompt_text = BATCH_UPLOAD_PROMPT

        # H-180 / H-223: before the session or any task exists, the door
        # walks the files with a running balance. A file that does not fit
        # is parked as its own item below; only when no file fits is the
        # batch refused. A file that is not an upload or is too large is
        # left to the loop below, which refuses it as its own item.
        estimates = {}
        parked = parked_files(
            request.user, None, files, prompt_text, estimates_out=estimates
        )
        door = DoorHold(request.user, None, len(files) - len(parked))
        if parked and len(parked) == len(files):
            # A teacher-only route: the batch is billed to the caller.
            return batch_refusal_response(request.user)

        session = BatchUploadSession.objects.create(
            teacher=request.user,
            course=course,
            task_type=BatchUploadType.ASSIGNMENT,
            total_files=len(files),
        )
        tasks_data = []
        # H-223: every parked file is recorded BEFORE any file is launched.
        # launch_processing_task dispatches at once, so a park recorded after
        # an earlier file's item STARTED would be read as a mid-batch stop
        # (batch_credit_refusal: the session stamped, the rest stopped).
        # Owner 2026-11-18: each parked file is kept with the topic a retry
        # needs, as an accepted one is, so it is retried by hand after a
        # top-up with no re-upload.
        parked_items = {
            index: record_parked_item(
                requested_by=request.user,
                task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
                error=error,
                uploaded_file=files[index],
                relaunch={"topic_id": str(topic.id) if topic else None},
                batch_session=session,
                item_index=index + 1,
            )
            for index, error in parked.items()
        }
        # FR-A-07 (S7a): every file is an item. A malformed or too-large file
        # fails as ITS item, before anything is dispatched for it, and the
        # rest still run: this used to raise mid-loop, after the earlier
        # files' tasks were already queued (a half-queued session).
        for item_index, uploaded_file in enumerate(files, start=1):
            file_name = getattr(uploaded_file, "name", None) or f"file {item_index}"
            refusal = None
            if not isinstance(uploaded_file, UploadedFile):
                refusal = FileUnreadableError(params={"file_name": file_name})
            else:
                try:
                    validate_upload_size(uploaded_file)
                except (PayloadTooLarge, PayloadEmpty) as exc:
                    refusal = exc
            if refusal is None and item_index - 1 in parked_items:
                # H-223: parked (recorded and kept above); retried after a top-up.
                tasks_data.append(
                    batch_entry(
                        file_name,
                        parked_items[item_index - 1].id,
                        ITEM_PARKED,
                        error=parked[item_index - 1],
                    )
                )
                continue
            if refusal is not None:
                refused = record_refused_item(
                    requested_by=request.user,
                    task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
                    error=refusal,
                    batch_session=session,
                    file_name=file_name,
                    item_index=item_index,
                )
                tasks_data.append(
                    batch_entry(file_name, refused.id, ITEM_REFUSED, error=refusal)
                )
                continue

            # Epic B1b-5 (08b §3.2): the file is kept first; its row (with
            # the topic a retry needs, SM Q2) is written with the item.
            door_file = DoorFile(uploaded_file)

            with transaction.atomic():
                processing_task = create_processing_task(
                    requested_by=request.user,
                    task_type=BackgroundTaskType.BATCH_ASSIGNMENT_UPLOAD,
                    batch_session=session,
                    file_name=uploaded_file.name,
                    meta={"step": "Queued for batch assignment extraction"},
                    item_index=item_index,
                )
                door_file.attach(
                    processing_task,
                    relaunch={
                        "topic_id": str(topic.id) if topic else None,
                        **({"category_id": str(category.id)} if category else {}),
                    },
                )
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
                upload_assignment_async,
                processing_task,
                user_id=str(request.user.id),
                course_id=str(course.id),
                topic_id=str(topic.id) if topic else None,
                session_id=str(session.id),
                file_payload=file_payload,
                prompt_text=prompt_text,
                file_name=uploaded_file.name,
                **({"category_id": str(category.id)} if category else {}),
            )
            tasks_data.append(
                batch_entry(
                    uploaded_file.name,
                    processing_task.id,
                    ITEM_ACCEPTED,
                    task_id=task_id,
                )
            )
        # Door-close fix: every file this request will hold is attached.
        door.seal()

        data = {
            "session_id": session.id,
            "message": f"Batch processing started for {len(files)} files",
            "tasks": tasks_data,
        }
        serializer = DoorBatchUploadResponseSerializer(data)
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    def _number_draft_questions_in_order(self, assignment_data, path):
        """H-158: a draft's questions numbered 1..N in the model's order,
        before its document is built and before the serializer. Nothing of
        the model's own numbers is stored: a draft's snapshot is sent to
        the client, and a generated assignment has no paper whose
        numbering they would record. One log line when a number changed."""
        if "questions" not in assignment_data:
            return
        questions, model_numbers, changed = number_questions_in_order(
            assignment_data["questions"]
        )
        if changed:
            logger.warning(
                QUESTION_NUMBERS_PUT_IN_ORDER,
                self.request.user.id,
                path,
                len(model_numbers),
                changed,
            )
        assignment_data["questions"] = questions

    def _build_generated_assignment_draft(self, generated_assignment, course):
        # Content keys only: the strict response schema is not enforced by
        # every provider, and this dict is later saved through
        # AssignmentSerializer, whose writable fields include status and
        # teacher (H-18).
        assignment_data = {
            **ai_assignment_content_only(generated_assignment),
            "course": str(course.id),
            "ai_generated": True,
        }
        self._number_draft_questions_in_order(assignment_data, "generation")
        assignment_html = AssignmentProcessingService.format_assignment_standard_html(
            assignment_data
        )
        assignment_data["raw_input"] = (
            AssignmentProcessingService.html_to_prosemirror_text(assignment_html)
        )
        return assignment_data

    def _compact_assignment_generation_snapshot(self, snapshot):
        if not isinstance(snapshot, dict):
            return None

        top_level_fields = [
            "title",
            "instructions",
            "total_points",
            "question_count",
            "assignment_type",
            "status",
            "due_date",
            "auto_grade_on_due_date",
            "potential_issues",
            "extraction_confidence",
        ]
        question_fields = [
            "question_number",
            "question_text",
            "question_type",
            "points",
            "blooms_level",
            "options",
            "rubric",
            "model_answer",
            "additional_notes",
        ]

        compact_snapshot = {
            field: snapshot[field]
            for field in top_level_fields
            if field in snapshot and snapshot[field] not in [None, ""]
        }

        questions = snapshot.get("questions")
        if isinstance(questions, list):
            compact_snapshot["questions"] = [
                {
                    field: question[field]
                    for field in question_fields
                    if isinstance(question, dict)
                    and field in question
                    and question[field] not in [None, ""]
                }
                for question in questions
                if isinstance(question, dict)
            ]

        return compact_snapshot

    def _build_course_context(self, course):
        """
        Compact plain-text course summary for the AI's system prompt, used
        to ground clarifying questions and topic suggestions. Topic list
        capped to avoid unbounded prompt growth for courses with hundreds
        of topics.
        """
        lines = [f"Course name: {course.name}"]

        if course.description:
            lines.append(f"Course description: {course.description}")

        topic_names = list(
            course.topics.order_by("name").values_list("name", flat=True)[:15]
        )
        if topic_names:
            lines.append(
                "Existing topics already created in this course: "
                + ", ".join(topic_names)
            )

        return "\n".join(lines)

    @staticmethod
    def _attach_reference_lesson_tag(assignment, metadata, teacher):
        """E4 (Q7 A): a draft grounded in a lesson gets the teacher's LESSON
        tag for it, while tags are on and the lesson is still readable
        (zero-credit; the PUT tags service, so ASSIGNMENT_TAGS_SET is
        recorded). Otherwise the save goes ahead without it."""
        lesson_id = metadata.get("reference_lesson_id")
        if not lesson_id or not tags_enabled():
            return
        try:
            tag, _ = tag_services.get_or_create_lesson_tag(teacher, teacher, lesson_id)
            tag_services.set_assignment_tags(assignment, [tag.pk], teacher=teacher)
        except Http404:
            return

    def _build_assignment_generation_chat_history(self, generation_session):
        previous_messages = list(
            generation_session.messages.order_by("-created_at")[
                : self.generation_history_message_limit
            ]
        )
        chat_history = []

        for message in reversed(previous_messages):
            if message.role == AssignmentGenerationRole.USER:
                chat_history.append(
                    {
                        "role": "user",
                        "content": f"Previous teacher message:\n{message.content}",
                    }
                )
                continue

            if message.role != AssignmentGenerationRole.ASSISTANT:
                continue

            metadata = message.metadata or {}
            assistant_context = {
                "assistant_reply": metadata.get("reply", ""),
            }
            compact_snapshot = self._compact_assignment_generation_snapshot(
                message.assignment_snapshot
            )

            if compact_snapshot:
                assistant_context["assignment_draft"] = compact_snapshot

            if not assistant_context["assistant_reply"] and not compact_snapshot:
                continue

            chat_history.append(
                {
                    "role": "assistant",
                    "content": (
                        "Previous assistant response from this session. "
                        "This is compact semantic context, not editor JSON:\n"
                        f"{json.dumps(assistant_context, ensure_ascii=False)}"
                    ),
                }
            )

        return chat_history

    @extend_schema(
        tags=["Assignments"],
        summary="Generate an AI assignment draft based on user prompts",
        description="""Create an AI-generated assignment draft based on user prompts.

        This does not create an Assignment record. The generated content is saved
        as an assignment-generation message draft and can be persisted later with
        the save-generated-draft endpoint.

        Request fields:
        - `prompt` (required): the teacher instruction sent to the AI
        - `session_id` (optional): provide an existing assignment-generation session ID
          to continue that conversation thread for the same course. If omitted, a new
          session is created.
        - `reference_lesson_id` (optional, while lessons are on): a lesson you can
          read (your own, or a published lesson of your department) to ground the
          questions in. The first 6,000 characters of the lesson are sent with the
          prompt. The session keeps the lesson for later turns; send another id to
          replace it. Each turn checks access again.

        A lesson you can't read (or any lesson while lessons are off) is a 404,
        before anything is saved or charged. Only URLs written in this turn's
        `prompt` are ever fetched: never a URL from the lesson, the course or an
        earlier turn.
        """,
        request=AssignmentGeneratorSerializer,
        responses={
            201: ai_job_schema(GeneratedAssignmentSerializer),
            400: OpenApiResponse(
                description="Bad request - invalid data",
            ),
            403: OpenApiResponse(
                description="Not authorized",
                examples=[
                    OpenApiExample(
                        name="Not authorized",
                        value={
                            "detail": "You do not have permission to submit to this assignment"
                        },
                    )
                ],
            ),
            404: OpenApiResponse(
                description=(
                    "The course, the session, or the reference lesson is not "
                    "found (or not yours to read)."
                )
            ),
            502: OpenApiResponse(
                description=(
                    "ASSIGNMENT_GENERATION_FAILED: the AI's reply was empty, "
                    "broken or cut off, so there is no assignment. The teacher "
                    "was not charged. `retryable` is false: the prompt has "
                    "already been tried up to 3 times, so change it first."
                )
            ),
        },
    )
    # @require_ai_access
    @action(
        detail=False,
        methods=["POST"],
        url_path=r"generate/(?P<course_id>[-\w]+)",
        url_name="generate",
    )
    @with_ai_job_id
    def generate_assignment_from_prompt(self, request, course_id, *args, **kwargs):
        """
        Generate a new assignment draft based on text prompts.

        This endpoint accepts a text prompt and generates assignment content with
        questions and answers using AI processing. The generated assignment is kept
        as an AI draft in the generation session until the teacher explicitly saves it.
        """

        course = get_object_or_404(reachable_courses(request.user), id=course_id)
        serializer = AssignmentGeneratorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        prompt = serializer.validated_data["prompt"]
        session_id = request.data.get("session_id")
        course_context = self._build_course_context(course)
        # E4 (§3.5): a named reference lesson is checked before any row or
        # AI call; one the teacher can't read (or any, while lessons are
        # off) is the house 404.
        reference_lesson_id = serializer.validated_data.get("reference_lesson_id")
        reference = None
        if reference_lesson_id:
            if not _lessons_on():
                raise Http404(lesson_access.NOT_FOUND)
            reference = lesson_retrieval.reference_excerpt(
                request.user, reference_lesson_id
            )
            reference_lesson_id = uuid.UUID(str(reference_lesson_id))

        spent = None
        try:
            # Only the DB writes are transactional. The AI call below is an
            # external network round trip (up to 3 retries, each up to 2
            # sequential LLM calls, plus any tool-fetch requests) - it must
            # not run inside a DB transaction, or a slow/hanging call holds
            # a connection open and locks the session/message rows for the
            # full duration.
            with transaction.atomic():
                if session_id:
                    generation_session = get_object_or_404(
                        AssignmentGenerationSession,
                        id=session_id,
                        user=request.user,
                        course=course,
                    )
                else:
                    generation_session = AssignmentGenerationSession.objects.create(
                        user=request.user,
                        course=course,
                        title=prompt[:80],
                    )

                if reference is not None:
                    if generation_session.reference_lesson_id != reference_lesson_id:
                        generation_session.reference_lesson_id = reference_lesson_id
                        generation_session.save(
                            update_fields=["reference_lesson", "updated_at"]
                        )
                elif generation_session.reference_lesson_id and _lessons_on():
                    # Q6 A: later turns stay grounded; access re-checked.
                    reference_lesson_id = generation_session.reference_lesson_id
                    try:
                        reference = lesson_retrieval.reference_excerpt(
                            request.user, reference_lesson_id
                        )
                    except Http404:
                        raise _ReferenceUnreadable from None

                chat_history = self._build_assignment_generation_chat_history(
                    generation_session
                )

                user_message = AssignmentGenerationMessage.objects.create(
                    session=generation_session,
                    role=AssignmentGenerationRole.USER,
                    content=prompt,
                )

            # One metered unit for the whole reply: a teacher who gets no
            # assignment isn't charged (owner, 2026-12-12; NFR-CRD-04), here
            # or in a failed try inside it (the retry wrapper).
            with metered_unit(
                processing_task_id=None,  # in-request: no task row
                reason="assignment generation failed",
            ) as spent:
                generated_assignment = (
                    ai_processor.generate_assignment_from_prompt_with_retry(
                        request.user,
                        prompt,
                        max_retries=3,
                        chat_history=chat_history,
                        course_context=course_context,
                        reference=reference,
                        grade_level=course.grade_level,
                    )
                )
                # An id only, never lesson text (§3.5 Records).
                grounded = (
                    {"reference_lesson_id": str(reference_lesson_id)}
                    if reference is not None
                    else {}
                )

                with _reading_the_reply():
                    # self_assessment now carries much richer, teacher-facing HTML
                    # (clarifying questions / topic suggestions) than the original
                    # reflection-only field this was designed for. Sanitize once
                    # here so every downstream read (both branches below, message
                    # storage, and the API response) is already safe - same
                    # AssignmentProcessingService sanitizer boundary already
                    # applied to title/instructions/question_text.
                    generated_assignment["self_assessment"] = (
                        AssignmentProcessingService.sanitize_ai_html(
                            generated_assignment.get("self_assessment", "")
                        )
                    )

                    # Trust the flag when the model sets it - but a real assignment
                    # can never have zero questions (AssignmentSerializer requires
                    # min_length=1 below), so an empty "questions" list is always a
                    # clarification-shaped response even if the model forgot to
                    # also set needs_clarification. Without this OR, that mismatch
                    # used to fall through to draft-building and 500 on
                    # AssignmentSerializer validation instead of returning the
                    # clarification turn it clearly intended.
                    needs_clarification = bool(
                        generated_assignment.get("needs_clarification")
                    ) or not generated_assignment.get("questions")

                if needs_clarification:
                    if not generated_assignment.get("needs_clarification"):
                        logger.warning(
                            "Assignment generation returned an empty-questions "
                            "payload without needs_clarification set - "
                            "treating as a clarification turn anyway."
                        )

                    reply = generated_assignment.get("self_assessment") or (
                        "<p>Could you share a bit more about what you'd like "
                        "this assignment to cover?</p>"
                    )

                    with transaction.atomic():
                        assistant_message = AssignmentGenerationMessage.objects.create(
                            session=generation_session,
                            role=AssignmentGenerationRole.ASSISTANT,
                            content=reply,
                            assignment_snapshot=None,
                            metadata={
                                "source": "generate_assignment_from_prompt",
                                "user_message_id": str(user_message.id),
                                "reply": reply,
                                "draft_status": "NEEDS_CLARIFICATION",
                                **grounded,
                            },
                        )

                    data = {
                        "content": "",
                        "reply": reply,
                        "assignment_id": None,
                        "session_id": str(generation_session.id),
                        "message_id": str(assistant_message.id),
                        "is_draft": False,
                        "needs_clarification": True,
                    }

                    return Response(data, status=status.HTTP_201_CREATED)

                with _reading_the_reply():
                    assignment_data = self._build_generated_assignment_draft(
                        generated_assignment, course
                    )

                    draft_serializer = AssignmentSerializer(data=assignment_data)
                    draft_serializer.is_valid(raise_exception=True)

                with transaction.atomic():
                    assistant_message = AssignmentGenerationMessage.objects.create(
                        session=generation_session,
                        role=AssignmentGenerationRole.ASSISTANT,
                        content=assignment_data.get("raw_input", ""),
                        assignment_snapshot=assignment_data,
                        metadata={
                            "source": "generate_assignment_from_prompt",
                            "user_message_id": str(user_message.id),
                            "reply": generated_assignment.get("self_assessment", ""),
                            "draft_status": "AI_DRAFT",
                            **grounded,
                        },
                    )

                data = {
                    "content": assignment_data.get("raw_input", ""),
                    "reply": generated_assignment.get("self_assessment", ""),
                    "assignment_id": None,
                    "session_id": str(generation_session.id),
                    "message_id": str(assistant_message.id),
                    "is_draft": True,
                    "needs_clarification": False,
                }

                return Response(data, status=status.HTTP_201_CREATED)
        except (InsufficientCreditsError, AIFeatureNotAvailableError) as e:
            # The coded envelope every other refusal sends (FR-A-06): 402 for
            # credits, 403 for the plan, the same sentence as before.
            log_refusal(logger, "Assignment generation", e, user_id=request.user.id)
            return refusal_response(e)
        except _ReferenceUnreadable:
            raise Http404(lesson_access.NOT_FOUND) from None
        except Http404:
            return Response(
                {
                    "error": (
                        "That generation session no longer exists. Start a "
                        "new session."
                    )
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        except AssignmentGenerationFailedError as e:
            logger.warning("Assignment generation gave no assignment: %s", e.detail)
            if not unreturned_charges(spent):
                return coded_response(e)
            # "You weren't charged" would be false: a refund failed. The
            # plain answer instead, which says nothing about credits.
            logger.error("A failed assignment generation is still charged")
            return _generation_error()
        except Exception as e:
            logger.error("Failed to generate assignment from prompt", exc_info=e)
            return _generation_error(e)

    @extend_schema(
        tags=["Assignments"],
        summary="Save an AI-generated assignment draft",
        description="""Persist an AI-generated draft as a real Assignment.

        Use the `message_id` returned from the generate endpoint. This endpoint is
        idempotent: if the draft was already saved, it returns the existing
        Assignment instead of creating a duplicate.

        The fields in the body are all optional, if omitted, the AI will use the
        values from the generated assignment or you can change them here

        A draft generated from a reference lesson is saved with your Lesson tag
        for that lesson, while tags are on and you can still read the lesson.
        """,
        request=SaveGeneratedAssignmentDraftSerializer,
        responses={
            201: AssignmentListSerializer,
            200: AssignmentListSerializer,
            400: OpenApiResponse(description="Invalid or non-assignment draft"),
            404: OpenApiResponse(description="Draft not found"),
        },
    )
    # @require_ai_access
    @action(
        detail=False,
        methods=["POST"],
        url_path=r"generated-drafts/(?P<message_id>[-\w]+)/save",
        url_name="save-generated-draft",
    )
    def save_generated_assignment_draft(self, request, message_id, *args, **kwargs):
        """
        Save a generated assistant message draft as a real Assignment.
        """

        with transaction.atomic():
            # H-38 note: `teacher_course_access_q` OR's across `Course.session`
            # (nullable), which forces Postgres to plan a LEFT OUTER JOIN for
            # this lookup. `SELECT ... FOR UPDATE` cannot be applied to the
            # nullable side of an outer join, so the access check must run as
            # its own unlocked query first; the row we actually lock is then
            # fetched by primary key alone (a plain lookup, never an outer
            # join) so `select_for_update()` stays valid. See
            # docs/evidence/h38_part2/select_for_update_outer_join_regression.md.
            access_check = get_object_or_404(
                AssignmentGenerationMessage.objects.filter(
                    teacher_course_access_q(request.user, prefix="session__course__"),
                    id=message_id,
                    session__user=request.user,
                    role=AssignmentGenerationRole.ASSISTANT,
                )
            )
            draft_message = get_object_or_404(
                AssignmentGenerationMessage.objects.select_for_update().select_related(
                    "session__course", "session__user"
                ),
                pk=access_check.pk,
            )

            if draft_message.assignment_id:
                serializer = AssignmentListSerializer(draft_message.assignment)
                return Response(serializer.data, status=status.HTTP_200_OK)

            metadata = draft_message.metadata or {}
            if metadata.get("draft_status") != "AI_DRAFT":
                raise ParseError("This message is not an unsaved AI assignment draft.")

            if not draft_message.assignment_snapshot:
                raise ParseError("Draft assignment content is missing.")

            course = draft_message.session.course
            save_serializer = SaveGeneratedAssignmentDraftSerializer(
                data=request.data,
                context={"course": course},
            )
            save_serializer.is_valid(raise_exception=True)

            # Filter again on save (H-18): drafts generated before the
            # allow-list existed keep the AI's raw keys in their stored
            # snapshot, so the generate-time filter alone would not cover
            # them. Server-set values are re-applied below.
            assignment_data = {
                **ai_assignment_content_only(draft_message.assignment_snapshot),
                "ai_generated": True,
            }
            # H-158: a draft stored before that row may hold a repeat.
            self._number_draft_questions_in_order(assignment_data, "draft save")
            assignment_data["course"] = str(course.id)
            # Epic E2: kept out of the JSON snapshot; set on the saved row.
            picked = category_fields.pop(save_serializer.validated_data)

            for field, value in save_serializer.validated_data.items():
                if field == "topic":
                    assignment_data[field] = str(value.id) if value else None
                elif field == "due_date":
                    assignment_data[field] = value.isoformat() if value else None
                else:
                    assignment_data[field] = value

            assignment_html = (
                AssignmentProcessingService.format_assignment_standard_html(
                    assignment_data
                )
            )
            assignment_data["raw_input"] = (
                AssignmentProcessingService.html_to_prosemirror_text(assignment_html)
            )

            assignment_serializer = AssignmentSerializer(data=assignment_data)
            assignment_serializer.is_valid(raise_exception=True)
            assignment = assignment_serializer.save()
            if picked:
                category_fields.apply(assignment, picked)
                assignment.save(update_fields=[*picked, "updated_at"])

            draft_message.assignment = assignment
            draft_message.assignment_snapshot = assignment_data
            draft_message.metadata = {
                **metadata,
                "draft_status": "SAVED",
                "assignment_id": str(assignment.id),
                "saved_at": timezone.now().isoformat(),
            }
            draft_message.save(
                update_fields=["assignment", "assignment_snapshot", "metadata"]
            )
            self._attach_reference_lesson_tag(assignment, metadata, request.user)

        serializer = AssignmentListSerializer(assignment)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        tags=["Assignments"],
        request=None,
        responses={
            200: OpenApiResponse(
                response=BatchUploadResponseSerializer,
                description="Grading of submissions started",
            )
        },
    )
    # @require_ai_access
    @action(
        detail=True,
        methods=["POST"],
        url_path=r"grade-all",
        url_name="grade-all",
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
    )
    def grade_all_submission(self, request, pk=None):

        assignment = self.get_object()
        # 409 RUBRIC_MISSING before any item is queued (S6d).
        ensure_gradable(assignment)

        # Get only ungraded submissions (skip already graded ones)
        ungraded_submissions = assignment.submissions.filter(Q(graded_at__isnull=True))

        if not ungraded_submissions.exists():
            # H-292: a coded refusal, not a ParseError (PARSE_ERROR in the log).
            raise CodedError(ReasonCode.NOTHING_TO_GRADE)

        session = BatchUploadSession.objects.create(
            teacher=request.user,
            course=assignment.course,
            task_type=BatchUploadType.GRADE,
            total_files=ungraded_submissions.count(),
        )
        # Epic B1b-6 (08b §1.4): the one dispatch path. With the flag on, a
        # paper waiting for credits has no message yet: task_id null (D6-d).
        pairs = _dispatch_tracked_grading(
            request.user,
            assignment,
            ungraded_submissions,
            session,
            request=request,
            batch_id=session.id,
        )
        tasks_data = [
            {
                "file_name": processing_task.file_name,
                "task_id": task.id if task is not None else None,
            }
            for processing_task, task in pairs
        ]

        data = {
            "session_id": session.id,
            "message": f"Batch processing started for {ungraded_submissions.count()} submissions",
            "tasks": tasks_data,
        }

        serializer = BatchUploadResponseSerializer(data)

        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        tags=["Assignments"],
        request=ScheduleGradingSerializer,
        responses={200: ScheduledGradingResponseSerializer},
    )
    # @require_ai_access
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher, HasCreditBalance],
    )
    def schedule_grade_all_submission(self, request, pk=None):
        assignment = self.get_object()
        # 409 RUBRIC_MISSING before anything is scheduled (S6d); the run
        # re-checks, since the rubric can be removed meanwhile.
        ensure_gradable(assignment)

        serializer = ScheduleGradingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        scheduled_time = serializer.validated_data["schedule_time"]

        if scheduled_time <= timezone.now():
            raise ParseError("Scheduled time cannot be in the past")

        # Cleanup existing task if it exists
        if assignment.grading_task_name:
            PeriodicTask.objects.filter(name=assignment.grading_task_name).delete()

        clocked_schedule, _ = ClockedSchedule.objects.get_or_create(
            clocked_time=scheduled_time,
        )

        task_name = f"grade-batch-{assignment.id}.{uuid.uuid4()}"

        periodic_task = PeriodicTask.objects.create(
            name=task_name,
            task="assignments.tasks.grade_batch_async",
            clocked=clocked_schedule,
            one_off=True,
            enabled=True,
            args=json.dumps([str(request.user.id), str(assignment.id)]),
            kwargs=json.dumps({}),
        )

        assignment.scheduled_grading_at = scheduled_time
        assignment.grading_task_name = task_name
        assignment.save(update_fields=["scheduled_grading_at", "grading_task_name"])

        data = {
            "period_task_id": periodic_task.id,
            "task_name": periodic_task.name,
            "scheduled_time": scheduled_time,
            "message": "Batch grading scheduled successfully",
        }

        serializer = ScheduledGradingResponseSerializer(data)

        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        tags=["Assignments"],
        summary="Publish all graded submissions for an assignment",
        description="Release grades and feedback for all submissions that have been graded. "
        "Ungraded submissions are ignored.",
        request=None,
        responses={200: PublishAllGradesResponseSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated, IsTeacher],
        url_path="publish-all-grades",
    )
    def publish_all_grades(self, request, pk=None):
        # Local import: students.services reaches back into assignments
        # (models/tasks), so importing it at module level here would create
        # an import cycle.
        from students.services import (
            notify_student_of_graded_submission,
            promote_all_pending,
        )
        from students.signals import invalidate_submission_caches_bulk

        assignment = self.get_object()

        # Publishable = grading actually finished: BOTH graded_at AND a
        # score, matching the single-submission publish endpoint. The old
        # OR let half-graded rows (a failed run that set one but not the
        # other) be published to students.
        graded_submissions = assignment.submissions.filter(
            graded_at__isnull=False, score__isnull=False
        )
        # Catalogue F (Epic A S7d): every submission this can't publish is
        # listed as skipped with its code, not only counted.
        skipped = _not_graded_entries(
            assignment.submissions.exclude(pk__in=graded_submissions.values("pk"))
        )

        total_graded = graded_submissions.count()
        if total_graded == 0:
            # "Nothing to publish" stays a normal answer, as before.
            # H-296 (owner 2026-11-05): still 200, reworded, and the same
            # counts as a real publish so a client can tell "nothing
            # published" apart from a success.
            return Response(
                {
                    "message": (
                        "No graded submissions to publish yet. "
                        "Grade them first, then publish."
                    ),
                    "total_graded": 0,
                    "ungraded_count": assignment.submissions.count(),
                    "skipped": skipped,
                },
                status=status.HTTP_200_OK,
            )

        # H-279: publishing is the teacher's approval of every held re-grade
        # here. Each is released under its own row lock (one email per
        # release, from promote_pending), before the snapshot below, so a
        # row this call also releases for the first time is told once, by
        # that release, with the released result. The count is unchanged: a
        # held row is a graded row, counted as before.
        promote_all_pending(graded_submissions, actor=request.user)

        # Snapshot who is being published for the FIRST time before the
        # bulk write, so we can notify exactly those students. .update()
        # bypasses post_save, so unlike the single-publish endpoint nothing
        # else would notify them or invalidate caches.
        newly_published = list(graded_submissions.filter(is_published=False))
        # Epic A S4 (D3): one GRADE_CHANGE per submission this actually
        # publishes; already-published rows are updated but unchanged.
        updated_count = history.record_bulk(graded_submissions, is_published=True)

        for submission in newly_published:
            # The snapshot was taken before the bulk write, so the in-memory
            # instances still say is_published=False — and the notifier
            # (correctly) refuses to email about an unpublished grade.
            submission.is_published = True
            try:
                notify_student_of_graded_submission(submission)
            except Exception:
                logger.exception(
                    "Failed to notify student of published grade",
                    extra={"submission_id": str(submission.id)},
                )

        # .update() skips post_save, so fire the submission cache
        # invalidation once for the whole batch - every newly-published
        # student, not just the first (H-1 Stage 3, gap G3).
        invalidate_submission_caches_bulk(newly_published)

        total_submissions = assignment.submissions.count()
        ungraded_count = total_submissions - total_graded

        data = {
            "message": f"Successfully published {updated_count} submissions.",
            "total_graded": total_graded,
            "ungraded_count": ungraded_count,
            "skipped": skipped,
        }

        serializer = PublishAllGradesResponseSerializer(data)

        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Assignments"],
        summary="Download assignment as PDF",
        description=(
            "Generates a formatted PDF of the assignment. "
            "By default (no query param), the student version is returned (rubrics and model answers omitted). "
            "Add `?view=teacher` to get the teacher version (includes all content). "
            "Teacher version is restricted to the course teacher only."
        ),
        parameters=[
            OpenApiParameter(
                name="view",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    'Set to "teacher" to get the teacher-facing version. '
                    "Omit or use any other value for student version."
                ),
                required=False,
                default="student",
                enum=["teacher", "student"],
            )
        ],
        responses={
            200: OpenApiResponse(
                description="PDF file",
                response=OpenApiTypes.BINARY,
            ),
            400: OpenApiResponse(description="Assignment has no questions"),
            403: OpenApiResponse(description="Forbidden (teacher version only)"),
            404: OpenApiResponse(description="Assignment not found"),
            500: OpenApiResponse(description="PDF generation failed"),
        },
    )
    @action(detail=True, methods=["get"], url_path="download-pdf")
    def download_pdf(self, request, pk=None):
        assignment = self.get_object()

        if not assignment.questions:
            return Response(
                {"error": "This assignment has no questions to display."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Determine which view to render
        view_param = request.query_params.get("view", "student").lower().strip()
        include_rubric = view_param == "teacher"

        # Permission enforcement for teacher view
        if include_rubric:
            # Only the teacher who owns the course can see the teacher viersion
            if not teacher_can_reach_course(request.user, assignment.course):
                raise PermissionDenied(
                    "Only the course teacher can download the teacher version."
                )
        else:
            # Student-facing version: Student can only download published assignments
            if request.user.user_type == UserTypes.STUDENT:
                if assignment.status != AssignmentStatus.PUBLISHED:
                    raise PermissionDenied(
                        "You can only download published assignments."
                    )

        # One render per (assignment, view) even when a whole class
        # opens the same new assignment at once - see pdf_cache.get_or_render.
        view_type = "teacher" if include_rubric else "student"
        try:
            pdf_bytes = get_or_render(
                assignment,
                view_type,
                lambda: render_assignment_pdf(assignment, include_rubric),
            )
        except PDFRendererBusy as e:
            # At capacity, and nothing was attempted - so this is a
            # "come back shortly", not a failure. 503 + Retry-After lets
            # clients and proxies treat it as such instead of surfacing a
            # generic error, and frees the worker thread immediately
            # rather than parking it for the render timeout.
            logger.warning("PDF generation shed under load: %s", e)
            response = Response(
                {
                    "error": (
                        "The server is busy generating PDFs right now. "
                        "Please try again in a moment."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
            response["Retry-After"] = "5"
            return response
        except Exception as e:
            logger.error("PDF generation failed", exc_info=e)
            return Response(
                {
                    "error": describe_user_error(
                        e,
                        fallback_message=(
                            "We couldn't generate the PDF for this "
                            "assignment. Please try again or contact "
                            "support if this continues."
                        ),
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Epic A S4 (FR-A-01 "data export"): what left the system, how big.
        # This renders the assignment's questions (and, for its teacher, the
        # rubric) - no student work. No route exports student data yet.
        emit(
            AuditAction.DATA_EXPORT,
            actor=request.user,
            request=request,
            target_type="Assignment",
            target_id=assignment.id,
            metadata={"file_count": 1, "file_size_bytes": len(pdf_bytes)},
        )
        return self._assignment_pdf_response(assignment, pdf_bytes)

    @staticmethod
    def _assignment_pdf_response(assignment, pdf_bytes):
        # Strip anything that isn't a word character, space or hyphen, so
        # the name can never carry a path separator or a quote that would
        # break out of the header value below.
        safe_title = re.sub(r"[^\w\s-]", "", assignment.title or "assignment").strip()
        filename = f"{safe_title or 'assignment'}.pdf"

        response = FileResponse(BytesIO(pdf_bytes), content_type="application/pdf")

        # RFC 6266: the filename is a quoted-string, i.e. DOUBLE quotes.
        # This used to interpolate Python's repr ({filename!r}), which
        # emits SINGLE quotes - browsers treat those as part of the name
        # and save the file as "'Quiz.pdf'", apostrophes and all.
        #
        # `\w` is Unicode-aware, so a title in any non-Latin script
        # survives the sanitiser above and then cannot be encoded into a
        # latin-1 header. Django MIME-encodes rather than raising, which
        # produces an unreadable "=?utf-8?b?...?=" filename, so the
        # RFC 5987 `filename*` form is sent alongside an ASCII-only
        # fallback: every current browser prefers `filename*`, and
        # anything that doesn't still gets a usable name.
        ascii_fallback = (
            safe_title.encode("ascii", "ignore").decode("ascii").strip() or "assignment"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="{ascii_fallback}.pdf"; '
            f"filename*=UTF-8''{quote(filename)}"
        )
        return response


@extend_schema_view(
    list=extend_schema(
        tags=["Assignment Generation Sessions"],
        summary="List assignment generation sessions",
        description="Retrieve a paginated list of assignment-generation chat sessions for the current user.",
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
                location=OpenApiParameter.QUERY,
                description="Number of results per page (max 100)",
            ),
        ],
        responses={
            200: AssignmentGenerationSessionSerializer(many=True),
            401: OpenApiResponse(
                description="Authentication credentials were not provided"
            ),
        },
    ),
    retrieve=extend_schema(
        tags=["Assignment Generation Sessions"],
        summary="Get a specific generation session",
        description="Retrieve a generation session with its ordered chat messages.",
        responses={
            200: AssignmentGenerationSessionDetailSerializer,
            404: OpenApiResponse(description="Session not found"),
        },
    ),
    destroy=extend_schema(
        tags=["Assignment Generation Sessions"],
        summary="Delete a generation session",
        description="Delete a generation session and all its related messages.",
        responses={
            200: OpenApiResponse(description="Session deleted successfully"),
            404: OpenApiResponse(description="Session not found"),
        },
    ),
)
class AssignmentGenerationSessionViewSet(UserCacheMixin, viewsets.ModelViewSet):
    """
    API endpoint for browsing assignment-generation chat sessions.

    Provides read-only access to:
    - List all sessions for the current teacher
    - Retrieve a specific session with its full prompt/response history
    """

    queryset = AssignmentGenerationSession.objects.all()
    serializer_class = AssignmentGenerationSessionSerializer
    permission_classes = (IsAuthenticated,)
    pagination_class = StandardPageNumberPagination
    http_method_names = ["get", "head", "delete", "options"]

    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ["course"]
    ordering_fields = ["created_at", "updated_at", "title"]
    ordering = ["-updated_at", "-created_at"]

    def get_queryset(self):
        return (
            AssignmentGenerationSession.objects.filter(user=self.request.user)
            .select_related("course", "user")
            .prefetch_related("messages", "messages__assignment")
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return AssignmentGenerationSessionDetailSerializer
        return AssignmentGenerationSessionSerializer
