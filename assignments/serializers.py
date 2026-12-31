import json
import logging

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import ParseError

from classrooms.models import (
    Course,
    EnrollmentStatusType,
    StudentCourse,
    teacher_can_reach_course,
)
from students.feedback_edits import shown_feedback
from students.feedback_projection import (
    flagged_for_review,
    student_safe_feedback,
    upload_mismatch,
)
from students.flag_serializers import UPLOAD_MISMATCH_HELP, ReviewFlagSerializer
from students.models import StudentSubmission
from students.strictness import StrictnessField
from tags.assignment_field import AssignmentTagsFieldMixin
from users.models import UserTypes

from . import category_fields
from .models import (  # Rubric
    Assignment,
    AssignmentGenerationMessage,
    AssignmentGenerationRole,
    AssignmentGenerationSession,
    AssignmentStatus,
    AssignmentTypes,
)

logger = logging.getLogger(__name__)

#: What the client reads when an assignment's save fails (H-260).
ASSIGNMENT_SAVE_FAILED = (
    "We couldn't save this assignment. Please try again, and contact support "
    "if the problem continues."
)


class AssignmentRubricSerializer(serializers.Serializer):
    level = serializers.CharField()
    points = serializers.FloatField()
    description = serializers.CharField()


class StudentSubmissionStatusSerializer(serializers.Serializer):
    """Serializer for the student submission items in the assignment details"""

    submission_id = serializers.UUIDField(read_only=True, allow_null=True)
    name = serializers.CharField(read_only=True)
    email = serializers.EmailField(read_only=True, allow_null=True)
    is_system_generated_email = serializers.BooleanField(read_only=True)
    submission_status = serializers.CharField(read_only=True)
    grade = serializers.FloatField(read_only=True, allow_null=True)
    grade_percentage = serializers.FloatField(read_only=True, allow_null=True)
    max_points = serializers.IntegerField(read_only=True, allow_null=True)
    grade_status = serializers.CharField(read_only=True)
    is_published = serializers.BooleanField(read_only=True)
    has_pending_regrade = serializers.BooleanField(
        read_only=True,
        help_text=(
            "True while a new AI grade is waiting for the teacher to publish "
            "it. False once it's published."
        ),
    )
    # H-242: what the answer reader noticed about this student's upload.
    flagged_for_review = serializers.BooleanField(read_only=True)
    upload_mismatch = ReviewFlagSerializer(
        read_only=True, allow_null=True, help_text=UPLOAD_MISMATCH_HELP
    )


class QuestionSerializer(serializers.Serializer):
    ALLOWED_QUESTION_TYPES = {"OBJECTIVE", "ESSAY", "SHORT-ANSWER"}
    BLOOMS_LEVEL = {"Remember", "Understand", "Apply", "Analyze", "Evaluate", "Create"}

    question_number = serializers.IntegerField(required=True)
    question_text = serializers.CharField(required=True)
    question_type = serializers.CharField(required=True)
    question_image = serializers.CharField(required=False, allow_blank=True)
    points = serializers.FloatField(required=True)
    blooms_level = serializers.CharField(required=False, allow_blank=True)
    options = serializers.ListField(
        child=serializers.CharField(),
        required=True,
        allow_empty=True,
    )
    rubric = AssignmentRubricSerializer(many=True, required=True)
    model_answer = serializers.CharField(required=False, allow_blank=True)

    def validate_question_type(self, value):
        if value not in self.ALLOWED_QUESTION_TYPES:
            raise serializers.ValidationError(
                f"Invalid question_type `{value}`. Allowed types: {', '.join(self.ALLOWED_QUESTION_TYPES)}"
            )
        return value

    def validate_blooms_level(self, value):
        # An unset level is allowed (the field is optional and allow_blank),
        # and must pass through untouched -- rejecting "" here would have
        # contradicted allow_blank=True on the field itself.
        if not value:
            return value

        if value not in self.BLOOMS_LEVEL:
            raise serializers.ValidationError(
                f"Invalid blooms_level `{value}`. Allow types: {', '.join(self.BLOOMS_LEVEL)}"
            )
        # Without this return DRF stores None for every *valid* level, which
        # silently strips the cognitive-demand signal that rigor scoring
        # (assignments/rigor.py) is built on.
        return value


def question_list_field():
    """An assignment's questions: each one a QuestionSerializer, at least
    one."""
    return serializers.ListField(
        child=QuestionSerializer(),
        min_length=1,
        required=True,
    )


class QuestionChecksMixin:
    """The question checks of an assignment save, in one place: total points
    and question count above 0, no two questions with one number (H-158),
    and every question of the assignment's type unless HYBRID. The course
    save (AssignmentSerializer) and the shared library
    (AssignmentQuestionChecks) both use these."""

    def validate_total_points(self, value: int | float) -> int | float:
        if value <= 0:
            raise serializers.ValidationError("Total points must be greater than 0")
        return value

    def validate_question_count(self, value: int) -> int:
        if value <= 0:
            raise serializers.ValidationError("Question count must be greater than 0")
        return value

    def validate(self, data):
        questions = data.get("questions", [])

        # H-158, the last defence: grading pairs a question with an answer
        # by its number. Every AI path numbers the questions 1..N before
        # this serializer, so nothing of ours reaches this refusal.
        seen = set()
        for question in questions:
            question_number = question.get("question_number")
            if question_number in seen:
                raise serializers.ValidationError(
                    {
                        "questions": (
                            "Two questions have the same number "
                            f"({question_number}). Each question needs its "
                            "own number."
                        )
                    }
                )
            seen.add(question_number)

        assignment_type = data.get("assignment_type")
        if assignment_type and assignment_type != "HYBRID":
            # Only OBJECTIVE, ESSAY, SHORT-ANSWER require uniform question types
            for i, question in enumerate(questions):
                q_type = question.get("question_type")
                if q_type != assignment_type:
                    raise serializers.ValidationError(
                        f"assignment_type `{assignment_type}` requires all questions to have question_type "
                        f"`{assignment_type}`. Question {i} has question_type `{q_type}`."
                    )
        return data


class AssignmentQuestionChecks(QuestionChecksMixin, serializers.Serializer):
    """The checks alone, on an assignment's question fields (the shared
    library's add and save, owner 2026-12-18). Leave out a field that has no
    value, as a course save that does not send it."""

    questions = question_list_field()
    total_points = serializers.IntegerField(required=False)
    question_count = serializers.IntegerField(required=False)
    assignment_type = serializers.ChoiceField(
        choices=AssignmentTypes.choices, required=False
    )


class AssignmentSerializer(QuestionChecksMixin, serializers.ModelSerializer):
    questions = question_list_field()
    submission_count = serializers.SerializerMethodField()

    class Meta:
        model = Assignment
        fields = [
            "id",
            "course",
            "title",
            "instructions",
            "total_points",
            "question_count",
            "assignment_type",
            "status",
            "created_at",
            "due_date",
            "auto_grade_on_due_date",
            "teacher",
            "submission_count",
            "questions",
            "raw_input",
            "potential_issues",
            "self_assessment",
            "extraction_confidence",
            "ai_generated",
            "ai_raw_payload",
            "ai_generated_at",
            "extraction_started_at",
            "extraction_completed_at",
        ]
        # teacher: no production path writes it, and this serializer is fed
        # AI output, so a writable user FK was a way to point an assignment
        # at any account (H-18).
        read_only_fields = ["created_at", "id", "submission_count", "teacher"]

        extra_kwargs = {
            "title": {"required": False},
            "ai_generated": {"write_only": True},
            "ai_raw_payload": {"write_only": True},
            "ai_generated_at": {"write_only": True},
            "extraction_started_at": {"write_only": True},
            "extraction_completed_at": {"write_only": True},
            "raw_input": {"required": False},
        }

    def create(self, validated_data):
        request = self.context.get("request")
        if request and hasattr(request, "user"):
            pass
            # TODO: validated_data['created_by'] = request.user

        try:
            with transaction.atomic():
                # Create the assignment instance with remaining validated data
                assignment = super().create(validated_data)

                questions = validated_data.get("questions", [])

                criteria = []
                for question in questions:
                    criterion = {
                        "question_number": question.get("question_number"),
                        "question_text": question.get("question_text"),
                        "points": question.get("points"),
                        "model_answer": question.get("model_answer", ""),
                        "rubric": question.get("rubric", []),
                    }
                    criteria.append(criterion)

                return assignment
        except Exception as e:
            # H-260: a database error's text names tables, constraints and
            # the row's values. The client reads a fixed sentence; the log
            # gets the class, with no text and no traceback.
            logger.warning("Assignment save failed: %s", type(e).__name__)
            raise serializers.ValidationError(ASSIGNMENT_SAVE_FAILED) from e

    def normalize(self, obj):
        return json.loads(json.dumps(obj, sort_keys=True))

    def update(self, instance, validated_data):
        if instance.ai_generated and instance.ai_raw_payload:
            ai_snapshot = self.normalize(
                {
                    "title": instance.ai_raw_payload.get("title"),
                    "instructions": instance.ai_raw_payload.get("instructions"),
                    "questions": instance.ai_raw_payload.get("questions"),
                }
            )

            teacher_version = self.normalize(
                {
                    "title": validated_data.get("title", instance.title),
                    "instructions": validated_data.get(
                        "instructions", instance.instructions
                    ),
                    "questions": validated_data.get("questions", instance.questions),
                }
            )

            if ai_snapshot != teacher_version:
                instance.was_overridden = True
                instance.overridden_at = timezone.now()
        return super().update(instance, validated_data)

    def get_submission_count(self, obj) -> int:
        """
        Prefer the annotation the viewset attaches, falling back to a
        per-row COUNT for callers that build this serializer by hand.

        Without the annotation this was one COUNT query per row - 20 extra
        round trips on a default page, and the single largest cost of a
        teacher's assignment list.

        The old guard read `obj.status == PUBLISHED or obj.submissions`,
        which looks like "only count when there are submissions" but is
        always true: a related manager is truthy whether or not it has
        rows. Counting unconditionally is therefore what this endpoint has
        always actually done - this stops pretending otherwise rather than
        changing the number anyone sees.
        """
        annotated = getattr(obj, "annotated_submission_count", None)
        if annotated is not None:
            return annotated
        return obj.submissions.count()


REQUESTED_STATUS_HELP = (
    "The status the teacher asked for while processing was still running; "
    "applied when processing finishes."
)


def requested_status_field():
    """Teacher replies only (owner ruling A, 2026-12-02); null when nothing
    is waiting. Never on a student serializer."""
    return serializers.ChoiceField(
        choices=AssignmentStatus.choices,
        read_only=True,
        allow_null=True,
        help_text=REQUESTED_STATUS_HELP,
    )


class AssignmentListSerializer(AssignmentTagsFieldMixin, serializers.ModelSerializer):
    submission_count = serializers.SerializerMethodField()
    requested_status = requested_status_field()
    is_grading_scheduled = serializers.SerializerMethodField()

    class Meta:
        model = Assignment
        fields = [
            "id",
            "course",
            "title",
            "instructions",
            "total_points",
            "question_count",
            "assignment_type",
            "status",
            "requested_status",
            "created_at",
            "due_date",
            "auto_grade_on_due_date",
            "extraction_confidence",
            "submission_count",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
            # Epic I-2 push 2 (BE-I-03): the assignment's own level, or null.
            "strictness",
        ]
        read_only_fields = [
            "created_at",
            "id",
            "submission_count",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
        ]

    def get_submission_count(self, obj) -> int:
        """
        Prefer the annotation the viewset attaches, falling back to a
        per-row COUNT for callers that build this serializer by hand.

        Without the annotation this was one COUNT query per row - 20 extra
        round trips on a default page, and the single largest cost of a
        teacher's assignment list.

        The old guard read `obj.status == PUBLISHED or obj.submissions`,
        which looks like "only count when there are submissions" but is
        always true: a related manager is truthy whether or not it has
        rows. Counting unconditionally is therefore what this endpoint has
        always actually done - this stops pretending otherwise rather than
        changing the number anyone sees.
        """
        annotated = getattr(obj, "annotated_submission_count", None)
        if annotated is not None:
            return annotated
        return obj.submissions.count()

    def get_is_grading_scheduled(self, obj) -> bool:
        return bool(
            obj.scheduled_grading_at and obj.scheduled_grading_at > timezone.now()
        )


class AssignmentListStudentSerializer(serializers.ModelSerializer):
    status = serializers.SerializerMethodField()
    score = serializers.SerializerMethodField()
    grade_letter = serializers.SerializerMethodField()
    course_title = serializers.CharField(source="course.name", read_only=True)
    remaining_attempts = serializers.SerializerMethodField()

    class Meta:
        model = Assignment
        fields = [
            "id",
            "title",
            "course",
            "course_title",
            "due_date",
            "status",
            "score",
            "total_points",
            "grade_letter",
            "remaining_attempts",
        ]

    def _get_submission(self, obj):
        request = self.context.get("request")
        if (
            request
            and hasattr(request.user, "user_type")
            and request.user.user_type == UserTypes.STUDENT
        ):
            # H-147: a caller that serialises many assignments at once (the
            # course answer) loads the viewer's own submissions beforehand,
            # as `viewer_submissions`; without that this is a query per
            # field per assignment. Whatever was loaded, only the
            # requester's own row is ever read.
            loaded = getattr(obj, "viewer_submissions", None)
            if loaded is not None:
                for submission in loaded:
                    if submission.student_id == request.user.id:
                        return submission
                return None
            return obj.submissions.filter(student=request.user).first()
        return None

    def get_status(self, obj):
        "To check if student submitted for this assignment"
        from .services import get_student_assignment_status

        submission = self._get_submission(obj)
        return get_student_assignment_status(obj, submission)

    def get_score(self, obj):
        submission = self._get_submission(obj)
        if submission and submission.is_published:
            if submission.score is not None:
                return float(submission.score)
        return None

    def get_grade_letter(self, obj):
        submission = self._get_submission(obj)
        if (
            submission
            and submission.is_published
            and submission.score_percentage is not None
        ):
            from students.services import get_grade_details

            grade_details = get_grade_details(submission.score_percentage)
            return grade_details.get("letter_grade")
        return None

    def get_remaining_attempts(self, obj):
        submission = self._get_submission(obj)
        if submission:
            return max(0, 3 - (submission.attempt_count or 0))
        return 3


class AssignmentDetailSerializer(AssignmentTagsFieldMixin, serializers.ModelSerializer):
    student_submissions = serializers.SerializerMethodField()
    requested_status = requested_status_field()
    raw_input = serializers.SerializerMethodField()
    is_grading_scheduled = serializers.SerializerMethodField()

    class Meta:
        model = Assignment
        fields = [
            "id",
            "title",
            "course",
            "status",
            "requested_status",
            "raw_input",
            "created_at",
            "due_date",
            "auto_grade_on_due_date",
            "extraction_confidence",
            "assignment_type",
            "total_points",
            "question_count",
            "student_submissions",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
            # Epic I-2 push 2 (BE-I-03): the assignment's own level, or null.
            "strictness",
        ]
        read_only_fields = [
            "created_at",
            "due_date",
            "auto_grade_on_due_date",
            "extraction_confidence",
            "assignment_type",
            "status",
            "total_points",
            "question_count",
            "student_submissions",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
        ]

    def get_raw_input(self, obj):
        """
        Return the full raw_input for teachers.
        For students, regenerate the ProseMirror JSON from the structured
        questions data with rubric and model answer excluded — so the hidden
        content is determined at generation time rather than by fragile
        post-processing of the stored JSON.
        """
        request = self.context.get("request")
        if request and getattr(request.user, "user_type", None) == UserTypes.STUDENT:
            # Import here to avoid circular imports at module level
            from .services import AssignmentProcessingService

            if not obj.questions:
                return obj.raw_input

            data = {
                "title": obj.title,
                "instructions": obj.instructions,
                "total_points": obj.total_points,
                "due_date": obj.due_date.isoformat() if obj.due_date else None,
                "questions": obj.questions,
            }
            student_html = AssignmentProcessingService.format_assignment_standard_html(
                data, include_rubric=False
            )
            return AssignmentProcessingService.html_to_prosemirror_text(student_html)

        return obj.raw_input

    @extend_schema_field(StudentSubmissionStatusSerializer(many=True))
    def get_student_submissions(self, obj):

        # Fetch the course's enrolments in the one defined order of enrolment
        # lists (H-213). A WITHDRAWN student is listed only if they submitted
        # for THIS assignment (H-220, the founder's decision); every other
        # status is listed as before.
        enrollments = (
            StudentCourse.objects.filter(course=obj.course)
            .select_related("student")
            .in_list_order()
        )

        # Build a lookup map: student_id → submission
        submission_map = {
            sub.student_id: sub
            for sub in StudentSubmission.objects.filter(assignment=obj).select_related(
                "student"
            )
        }

        result = []
        for enrollment in enrollments:
            student = enrollment.student
            submission = submission_map.get(student.id)
            if (
                enrollment.enrollment_status == EnrollmentStatusType.WITHDRAWN
                and submission is None
            ):
                continue

            # Submission status
            submission_status = "SUBMITTED" if submission else "NOT SUBMITTED"
            submission_id = submission.id if submission else None

            # Grade — prefer human score, fall back to AI score
            grade = None
            grade_percentage = None
            if submission:
                if submission.score_percentage is not None:
                    grade_percentage = float(submission.score_percentage)

                if submission.score is not None:
                    grade = float(submission.score)
                elif submission.ai_score is not None:
                    grade = float(submission.ai_score)

            # Grade status
            grade_status = "N/A"
            if submission:
                if submission.graded_at is None:
                    grade_status = "NOT GRADED"
                else:
                    grade_status = "GRADED"

            is_system_generated_email = bool(
                student.email and student.email.endswith("@student.local")
            )

            result.append(
                {
                    "submission_id": submission_id,
                    "name": student.get_full_name(),
                    "email": None if is_system_generated_email else student.email,
                    "is_system_generated_email": is_system_generated_email,
                    "submission_status": submission_status,
                    "grade": grade,
                    "grade_percentage": grade_percentage,
                    "max_points": (
                        submission.max_points if submission else obj.total_points
                    ),
                    "grade_status": grade_status,
                    "was_regraded": submission.was_regraded if submission else None,
                    "is_published": submission.is_published if submission else False,
                    "has_pending_regrade": (
                        submission.pending_result is not None if submission else False
                    ),
                    # R1: the teacher's page; an unreadable paper counts.
                    "flagged_for_review": (
                        flagged_for_review(submission, for_teacher=True)
                        if submission
                        else False
                    ),
                    "upload_mismatch": (
                        upload_mismatch(submission) if submission else None
                    ),
                    # "teacher_feedback": (
                    #     submission.formatted_grade if submission else None
                    # ),
                }
            )

        return result

    def get_is_grading_scheduled(self, obj) -> bool:
        return bool(
            obj.scheduled_grading_at and obj.scheduled_grading_at > timezone.now()
        )


class AssignmentDetailStudentSerializer(AssignmentListStudentSerializer):
    performance_summary = serializers.SerializerMethodField()
    student_submission_id = serializers.SerializerMethodField()
    student_submission_raw_input = serializers.SerializerMethodField()
    assignment_raw_input = serializers.SerializerMethodField()
    remaining_attempts = serializers.SerializerMethodField()
    # H-242: what the answer reader noticed about the student's own upload.
    student_upload_mismatch = serializers.SerializerMethodField(
        help_text=UPLOAD_MISMATCH_HELP
    )
    student_flagged_for_review = serializers.SerializerMethodField()

    class Meta(AssignmentListStudentSerializer.Meta):
        fields = AssignmentListStudentSerializer.Meta.fields + [
            # "remaining_attempts",
            "performance_summary",
            "student_submission_id",
            "student_submission_raw_input",
            "assignment_raw_input",
            "student_upload_mismatch",
            "student_flagged_for_review",
        ]

    def get_performance_summary(self, obj):
        submission = self._get_submission(obj)
        if submission and submission.is_published:
            # H-127: the student projection, never the saved column. The
            # saved result also holds what is written for the teacher.
            # Epic E3: with the teacher's edits laid over it.
            return student_safe_feedback(
                shown_feedback(
                    submission, submission.feedback or submission.ai_feedback
                )
            )
        return None

    def get_student_submission_id(self, obj):
        submission = self._get_submission(obj)
        return str(submission.id) if submission else None

    @extend_schema_field(ReviewFlagSerializer(allow_null=True))
    def get_student_upload_mismatch(self, obj):
        submission = self._get_submission(obj)
        return upload_mismatch(submission) if submission else None

    def get_student_flagged_for_review(self, obj) -> bool:
        submission = self._get_submission(obj)
        return flagged_for_review(submission) if submission else False

    def get_student_submission_raw_input(self, obj) -> str | None:
        # Not the stored column: before release it carries the grade
        # (H-130). Imported here because students.services imports this
        # app's services.
        from students.services import answer_document_for_student

        submission = self._get_submission(obj)
        if submission:
            return answer_document_for_student(submission)
        return None

    def get_assignment_raw_input(self, obj) -> str | None:
        """
        Return the full raw_input for teachers.
        For students, regenerate the ProseMirror JSON from the structured
        questions data with rubric and model answer excluded — so the hidden
        content is determined at generation time rather than by fragile
        post-processing of the stored JSON.
        """

        # Import here to avoid circular imports at module level
        from .services import AssignmentProcessingService

        if not obj.questions:
            return obj.raw_input

        data = {
            "title": obj.title,
            "instructions": obj.instructions,
            "total_points": obj.total_points,
            "due_date": obj.due_date.isoformat() if obj.due_date else None,
            "questions": obj.questions,
        }
        student_html = AssignmentProcessingService.format_assignment_standard_html(
            data, include_rubric=False
        )
        return AssignmentProcessingService.html_to_prosemirror_text(student_html)

    def get_remaining_attempts(self, obj):
        submission = self._get_submission(obj)
        if submission:
            return max(0, 3 - (submission.attempt_count or 0))
        return 3


class GeneratedAssignmentSerializer(serializers.Serializer):
    content = serializers.CharField()
    reply = serializers.CharField()
    assignment_id = serializers.UUIDField(required=False, allow_null=True)
    session_id = serializers.UUIDField(required=False, allow_null=True)
    message_id = serializers.UUIDField(required=False, allow_null=True)
    is_draft = serializers.BooleanField(required=False)
    needs_clarification = serializers.BooleanField(required=False, default=False)


class SaveGeneratedAssignmentDraftSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    status = serializers.ChoiceField(
        choices=AssignmentStatus.choices,
        required=False,
        default=AssignmentStatus.DRAFT,
    )
    due_date = serializers.DateTimeField(required=False, allow_null=True)
    auto_grade_on_due_date = serializers.BooleanField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        category_fields.add_fields(self)  # Epic E2, while the flag is on

    def validate_due_date(self, value):
        if value and value < timezone.now():
            raise serializers.ValidationError("Due date cannot be in the past.")
        return value

    def validate(self, data):
        course = self.context.get("course")
        return category_fields.validate(data, course)


class ScoringLevelSerializer(serializers.Serializer):
    level = serializers.CharField()
    points = serializers.FloatField()
    description = serializers.CharField()


class CriterionSerializer(serializers.Serializer):
    question_number = serializers.IntegerField()
    question_text = serializers.CharField()
    points = serializers.FloatField()
    model_answer = serializers.CharField(allow_blank=True)
    rubric = serializers.ListField(
        child=ScoringLevelSerializer(),
        min_length=1,
        required=True,
    )


class AssignmentTextSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_null=True)
    course = serializers.PrimaryKeyRelatedField(
        queryset=Course.objects.all(), required=True
    )
    status = serializers.CharField(default="DRAFT", required=False)
    raw_input = serializers.CharField(
        required=True, allow_blank=False, allow_null=False
    )
    due_date = serializers.DateTimeField(required=False, allow_null=True)
    auto_grade_on_due_date = serializers.BooleanField(required=False, default=False)
    # Epic I-2 push 2 (BE-I-03): how strictly this assignment is marked.
    strictness = StrictnessField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        category_fields.add_fields(self)  # Epic E2, while the flag is on

    def validate_due_date(self, value):
        if value and value < timezone.now():
            raise serializers.ValidationError("Due date cannot be in the past.")
        return value

    def validate_course(self, value):
        """Reject a course the requesting teacher doesn't own (H-18).

        `course` is a plain writable PK field, and the viewset's
        get_queryset() only scopes which EXISTING assignment a teacher can
        reach - never the course a new or edited one points at. Without
        this, a teacher could create an assignment in another teacher's
        course, or PATCH their own assignment into it, just by knowing the
        course UUID. This serializer backs three doors (create/create-async,
        PATCH, update-async), so the check lives here rather than in each.

        With no authenticated request in context this refuses instead of
        passing. update_async once built this serializer without
        context, so a pass-through would have left that door open; failing
        closed makes a caller that forgets the context break loudly.
        """
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else None
        if user is None or not user.is_authenticated:
            raise serializers.ValidationError("You do not have access to this course.")

        if user.is_superuser and user.user_type == UserTypes.SUPER_ADMIN:
            return value

        # teacher_can_reach_course, not `value.teacher_id != user.id`: owning
        # the course is permanent, so the bare comparison kept accepting a
        # course in a school the teacher has been removed from (H-38). The
        # helper still requires ownership, so H-18 is unchanged.
        if not teacher_can_reach_course(user, value):
            raise serializers.ValidationError("You do not have access to this course.")
        return value

    def validate_raw_input(self, value):
        if not value.strip():
            raise ParseError("Assignment content cannot be empty")
        return value.strip()

    def validate_status(self, value):
        valid_statuses = [choice[0] for choice in AssignmentStatus.choices]
        if value not in valid_statuses:
            raise serializers.ValidationError(
                f"Invalid status `{value}`. Allowed statuses: {', '.join(valid_statuses)}"
            )
        return value

    def validate(self, data):
        if self.partial:
            course = data.get("course", self.instance.course)
        else:
            course = data.get("course")
        return category_fields.validate(
            data, course, instance=self.instance if self.partial else None
        )

    def update(self, instance, validated_data):
        category_fields.apply(instance, category_fields.picked(validated_data))
        instance.title = validated_data.get("title", instance.title)
        instance.course = validated_data.get("course", instance.course)
        instance.status = validated_data.get("status", instance.status)
        instance.due_date = validated_data.get("due_date", instance.due_date)
        instance.auto_grade_on_due_date = validated_data.get(
            "auto_grade_on_due_date", instance.auto_grade_on_due_date
        )
        instance.strictness = validated_data.get("strictness", instance.strictness)
        instance.save()
        return instance


class StatusMessageSerializer(serializers.Serializer):
    """
    A generic serializer for simple API feedback.
    Example: {'status': 'success', 'message': 'Operation completed'}
    Example: {'status': 'error', 'message': 'Invalid credentials'}
    """

    status = serializers.BooleanField(default=True)
    message = serializers.CharField(max_length=255)


class AssignmentCreateResponseSerializer(serializers.Serializer):
    """
    Serializer for the response returned after starting assignment extraction.
    """

    assignment_id = serializers.UUIDField()
    task_id = serializers.UUIDField()
    message = serializers.CharField(max_length=255)
    requested_status = requested_status_field()


class AssignmentGradeAllSubmissionsSerializer(serializers.Serializer):
    """
    Serializer for the response return after starting the grading of
    all submissions for an assignment
    """

    assignment_id = serializers.UUIDField()
    task_id = serializers.UUIDField()
    message = serializers.CharField(max_length=255)
    submission_count = serializers.IntegerField()
    status = serializers.CharField(max_length=255)


#: Epic I-2 push 2 (BE-I-03, BE-I-05): the optional level of one grading
#: request. Checked by students.strictness.requested_level, which refuses
#: anything else with a coded 400 INVALID_STRICTNESS.
STRICTNESS_REQUEST_HELP = (
    "Optional: lenient, standard or strict, for this run only. It wins over "
    "the assignment's, the course's and the teacher's default level; "
    "without it the most specific of those is used, else standard. "
    "Anything else is refused with 400 INVALID_STRICTNESS."
)


class GradeRequestSerializer(serializers.Serializer):
    """The body of a grade request: optional."""

    strictness = serializers.CharField(
        required=False, allow_null=True, help_text=STRICTNESS_REQUEST_HELP
    )


class ScheduleGradingSerializer(serializers.Serializer):
    schedule_time = serializers.DateTimeField()
    strictness = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=STRICTNESS_REQUEST_HELP
        + " Kept with the schedule; any other level is decided when the run "
        "starts.",
    )


class ScheduledGradingResponseSerializer(serializers.Serializer):
    session_id = serializers.UUIDField(required=False)
    period_task_id = serializers.UUIDField()
    task_name = serializers.CharField()
    scheduled_time = serializers.DateTimeField()
    message = serializers.CharField()


class PublishAllGradesResponseSerializer(serializers.Serializer):
    message = serializers.CharField(help_text="Success message detailing the action")
    total_graded = serializers.IntegerField(
        min_value=0, help_text="Total number of submissions that were graded"
    )
    ungraded_count = serializers.IntegerField(
        min_value=0, help_text="Total number of submissions that were not graded"
    )
    skipped = serializers.ListField(
        child=serializers.DictField(),
        help_text=(
            "Epic A S7d (catalogue F): each submission not published, with "
            "its reason: submission_id, student_id, status 'skipped' and the "
            "coded fields (reason_code SUBMISSION_NOT_GRADED, message, "
            "remediation, ...)."
        ),
    )


class TaskInfoSerializer(serializers.Serializer):
    """
    Serializer for individual task information within a batch.
    """

    file_name = serializers.CharField()
    # FR-A-07 (S7a): null for an item refused before dispatch (a file too
    # large for the batch); its result is in session-results under item_id.
    task_id = serializers.UUIDField(allow_null=True)
    item_id = serializers.UUIDField(required=False)


class BatchUploadResponseSerializer(serializers.Serializer):
    """
    Serializer for the response returned after starting a batch upload.
    Includes a mapping of filenames to their respective task IDs.
    """

    session_id = serializers.UUIDField()
    message = serializers.CharField()
    tasks = TaskInfoSerializer(many=True)


class DoorTaskInfoSerializer(TaskInfoSerializer):
    """E2E F4: an entry of a batch upload through the door (answers,
    assignments): what the door did with the file."""

    # ACCEPTED (launched), PARKED (kept for credits) or REFUSED (by the
    # door), with the item's reason_code (null when accepted).
    status = serializers.ChoiceField(choices=["ACCEPTED", "PARKED", "REFUSED"])
    reason_code = serializers.CharField(allow_null=True)


class DoorBatchUploadResponseSerializer(BatchUploadResponseSerializer):
    tasks = DoorTaskInfoSerializer(many=True)


class AssignmentGenerationMessageSerializer(serializers.ModelSerializer):
    assignment_title = serializers.CharField(
        source="assignment.title",
        read_only=True,
    )

    class Meta:
        model = AssignmentGenerationMessage
        fields = [
            "id",
            "session",
            "role",
            "content",
            "assignment",
            "assignment_title",
            "assignment_snapshot",
            "metadata",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "assignment_title",
        ]


class AssignmentGenerationMessageCreateSerializer(serializers.Serializer):
    content = serializers.CharField(allow_blank=False, trim_whitespace=True)
    role = serializers.ChoiceField(
        choices=AssignmentGenerationRole.choices,
        default=AssignmentGenerationRole.USER,
    )


class AssignmentGenerationSessionSerializer(serializers.ModelSerializer):
    course_name = serializers.CharField(source="course.name", read_only=True)
    user_name = serializers.CharField(source="user.get_full_name", read_only=True)
    message_count = serializers.SerializerMethodField()
    latest_message_preview = serializers.SerializerMethodField()

    class Meta:
        model = AssignmentGenerationSession
        fields = [
            "id",
            "user",
            "user_name",
            "course",
            "course_name",
            "title",
            "message_count",
            "latest_message_preview",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user_name",
            "course_name",
            "message_count",
            "latest_message_preview",
            "created_at",
            "updated_at",
        ]

    def get_message_count(self, obj):
        return getattr(obj, "message_count", None) or obj.messages.count()

    def get_latest_message_preview(self, obj):
        latest_message = getattr(obj, "latest_message", None)

        if latest_message is None:
            latest_message = obj.messages.order_by("-created_at").first()

        if not latest_message:
            return None

        # metadata is a nullable JSONField - a USER-role message (or an
        # ASSISTANT message from before this field existed) never sets it,
        # so it's None rather than a missing attribute; getattr's default
        # only covers the latter.
        metadata = latest_message.metadata or {}
        reply = metadata.get("reply", "")

        if reply:
            return reply[:140]
        else:
            return ""


class AssignmentGenerationSessionCreateSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True, max_length=255)


class AssignmentGenerationSessionDetailSerializer(serializers.ModelSerializer):
    course_name = serializers.CharField(source="course.name", read_only=True)
    user_name = serializers.CharField(source="user.get_full_name", read_only=True)
    messages = AssignmentGenerationMessageSerializer(many=True, read_only=True)

    class Meta:
        model = AssignmentGenerationSession
        fields = [
            "id",
            "user",
            "user_name",
            "course",
            "course_name",
            "title",
            "messages",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user_name",
            "course_name",
            "messages",
            "created_at",
            "updated_at",
        ]
