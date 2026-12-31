import copy
import uuid
from types import SimpleNamespace

from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from ai_processor.extraction_flags import answers_with_flags
from assignments.models import is_expected_by_now, is_published
from classrooms import grade_service
from classrooms.models import enrollment_list_key, grade_basis_enrollments
from dashboard.risk import RiskInputs, StudentRiskEvaluator
from users.models import CustomUser

from . import held_hand_edits
from .excused_flag import EXCUSED_AT_HELP, EXCUSED_FIELDS, EXCUSED_HELP, excused_at_of
from .feedback_edits import has_released_edits, shown_feedback, shown_formatted_grade
from .feedback_projection import (
    flagged_for_review,
    student_safe_feedback,
    student_safe_formatted_grade,
    upload_mismatch,
)
from .flag_serializers import UPLOAD_MISMATCH_HELP, ReviewFlagSerializer
from .formatted_feedback import feedback_out_of_date
from .models import GradingState, StudentSubmission
from .review_state import review_reasons_for_teacher
from .second_opinion_serializers import (
    ManualOverrideSerializer,
    QuestionEvaluationSerializer,
)
from .services import (
    answer_document_for_student,
    get_grade_details,
    remaining_student_attempts,
)

REVIEW_REASONS_HELP = (
    "Why the submission needs a teacher's review, or null when there is no "
    "reason. A list of objects, each with a `type` (extraction_flag, "
    "answer_not_found, answers_unreadable, ai_reply_corrected or "
    "score_mismatch), a `message` "
    "to show the teacher, and a `level`: `assignment` for the whole paper, "
    "`question` for one or more of its answers. The other keys depend on the "
    "type. A score_mismatch (the total is not the sum of the question scores) "
    "has `total_score` and `questions_total`, and keeps `needs_review` true "
    "whoever changed the numbers, until they match again. Always null for a "
    "student."
)


@extend_schema_field(OpenApiTypes.ANY)
class TeacherReviewReasonsField(serializers.Field):
    """R1: `review_reasons` as a teacher is sent it - none of the second
    AI's entries (still on rows graded before R1, kept for the record), and
    each reason with its `message` and its `level`, and the mismatch of the
    row's own scores (students/review_state.py). Null when nothing is left."""

    def __init__(self, **kwargs):
        kwargs["read_only"] = True
        kwargs.setdefault("help_text", REVIEW_REASONS_HELP)
        super().__init__(**kwargs)

    def get_attribute(self, instance):
        return instance

    def to_representation(self, instance):
        return review_reasons_for_teacher(instance)


@extend_schema_field(OpenApiTypes.ANY)
class TeacherPendingResultField(serializers.Field):
    """H-279: the held re-grade as a teacher is sent it: as stored, its own
    `review_reasons` in the shape of the submission's, its scores compared
    with each other and never with the released ones."""

    def __init__(self, **kwargs):
        kwargs["read_only"] = True
        super().__init__(**kwargs)

    def to_representation(self, value):
        if not isinstance(value, dict):
            return value
        value = {
            key: held
            for key, held in value.items()
            if key != held_hand_edits.RELEASED_REGRADED_AT
        }
        if "review_reasons" not in value:
            return value
        return {
            **value,
            "review_reasons": review_reasons_for_teacher(
                SimpleNamespace(
                    review_reasons=value["review_reasons"],
                    score=value.get("score"),
                    feedback=value.get("feedback"),
                    graded_at=value.get("graded_at"),
                )
            ),
        }


class SubmissionFlagsMixin(serializers.Serializer):
    """H-242: the same two keys on every page of a submission, teacher's
    and student's. These are about the reading of the upload, never about
    a grade, so a student is shown them released or not.

    H-253: each question's flag is inside its answer (`review_flag`); the
    paper's own is `upload_mismatch`. There is no list of them any more."""

    upload_mismatch = serializers.SerializerMethodField(help_text=UPLOAD_MISMATCH_HELP)
    flagged_for_review = serializers.SerializerMethodField()

    @extend_schema_field(ReviewFlagSerializer(allow_null=True))
    def get_upload_mismatch(self, obj):
        return upload_mismatch(obj)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if isinstance(data.get("answers"), list):
            data["answers"] = answers_with_flags(
                data["answers"], getattr(instance, "extraction_flags", None)
            )
        return data

    def get_flagged_for_review(self, obj) -> bool:
        return flagged_for_review(obj, for_teacher=self._for_teacher())

    def _for_teacher(self):
        """R1: unreadable stored answers show "Needs review" to the teacher
        only; a student is sent what they were sent before."""
        audience = getattr(self, "audience", "student")
        if audience == "staff":
            return True
        if audience == "both":
            request = self.context.get("request")
            user = getattr(request, "user", None)
            return bool(user) and getattr(user, "user_type", None) != "STUDENT"
        return False


class ExcusedFieldsMixin(serializers.Serializer):
    """Excused flag (owner, 2026-12-23): on the teacher's rows only. A
    serializer that students also receive drops both keys for them."""

    excused = serializers.SerializerMethodField(help_text=EXCUSED_HELP)
    excused_at = serializers.SerializerMethodField(help_text=EXCUSED_AT_HELP)

    def _excused_at(self, obj):
        # A student's reply drops both keys: never spend a query on them.
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if getattr(user, "user_type", None) == "STUDENT":
            return None
        return excused_at_of(obj)

    def get_excused(self, obj) -> bool:
        return self._excused_at(obj) is not None

    @extend_schema_field(OpenApiTypes.DATETIME)
    def get_excused_at(self, obj):
        value = self._excused_at(obj)
        return (
            None
            if value is None
            else serializers.DateTimeField().to_representation(value)
        )


class StudentSerializer(serializers.ModelSerializer):
    enrollment_status = serializers.SerializerMethodField(
        method_name="get_enrollment_status"
    )
    is_system_generated_email = serializers.SerializerMethodField()

    class Meta:
        model = CustomUser
        fields = [
            "id",
            "first_name",
            "last_name",
            "email",
            "is_active",
            "profile_image",
            "enrollment_status",
            "is_system_generated_email",
        ]

    def get_is_system_generated_email(self, obj) -> bool:
        return bool(obj.email and str(obj.email).endswith("@student.local"))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get("is_system_generated_email"):
            data["email"] = None
        return data

    def get_enrollment_status(self, obj) -> str | None:
        """Returns the enrollment status for this student in the course provided via serializer context.
        If no course is provided or a student is not enrolled in that course, returns None.
        """
        course = self.context.get("course")

        if not course:
            return None

        # A caller that already has the enrollments loaded can pass them in
        # rather than making this re-query once per student - see
        # CourseSerializer.get_students. Absent that, fall back to the
        # query so every other caller behaves exactly as before.
        status_by_student = self.context.get("enrollment_status_by_student")
        if status_by_student is not None:
            return status_by_student.get(obj.id)

        enrollment = obj.enrollments.filter(course=course).first()
        return enrollment.enrollment_status if enrollment else None


class StudentSubmissionSerializer(serializers.ModelSerializer):
    #: H-141: who this serializer is for ("staff", "student" or "both").
    #: AutoGrader/tests_submission_audience_guard.py fails on a serializer
    #: of a submission without one, and on a student's route that builds a
    #: "staff" one. This is the view's fallback class; no route builds an
    #: answer from it today.
    audience = "staff"

    student_name = serializers.SerializerMethodField()
    assignment_title = serializers.CharField(source="assignment.title", read_only=True)
    remaining_attempts = serializers.SerializerMethodField()

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "student",
            "student_name",
            "assignment",
            "assignment_title",
            "answers",
            "score",
            "remaining_attempts",
            "max_points",
            "feedback",
            "submission_date",
            "graded_at",
            "grading_confidence",
            "raw_input",
            "formatted_grade",
        ]

        read_only_fields = [
            "score",
            "remaining_attempts",
            "feedback",
            "submission_date",
            "student_name",
            "assignment_title",
            "graded_at",
            "grading_confidence",
            "raw_input",
            "formatted_grade",
        ]

    def get_student_name(self, obj) -> str:
        return f"{obj.student.first_name} {obj.student.last_name}"

    def update(self, instance, validated_data):
        # ONly track regardes AFTER AI has graded
        if instance.ai_graded_at:
            score_changed = (
                "score" in validated_data
                and validated_data["score"] != instance.ai_score
            )

            feedback_changed = (
                "feedback" in validated_data
                and validated_data["feedback"] != instance.ai_feedback
            )

            if score_changed or feedback_changed:
                instance.was_regraded = True
                instance.regraded_at = timezone.now()

        return super().update(instance, validated_data)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "formatted_grade" in data:
            # Epic E3: the teacher's list reads the words as the student is
            # shown them, as the detail does.
            data["formatted_grade"] = shown_formatted_grade(instance)
        return data

    def get_remaining_attempts(self, obj) -> int:
        return remaining_student_attempts(obj)


class StudentSubmissionUpdateSerializer(serializers.ModelSerializer):
    # H-141: names the body of an edit in the API description. No route
    # builds an answer from it; one that did so for a student would have
    # to decide this again.
    audience = "staff"

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "raw_input",
        ]

        read_only_fields = [
            "id",
        ]


def max_points_shown(submission, request):
    """The maximum a reader of a submission is shown.

    The denominator the score was actually graded against, when the row
    has one - serving assignment.total_points against a score computed
    from a different max produces an internally inconsistent display.
    Falls back to the assignment total for ungraded rows.

    H-133: the row's own maximum is written by the grade save, so for a
    student it would appear, or change, the moment a paper is graded.
    Until the grade is released a student is shown what a submitted paper
    shows: the assignment's total, or nothing.
    """
    if request and request.user.user_type == "STUDENT" and not submission.is_published:
        return submission.assignment.total_points
    return submission.max_points or submission.assignment.total_points


class StudentSubmissionListSerializer(
    ExcusedFieldsMixin, SubmissionFlagsMixin, serializers.ModelSerializer
):
    # H-141: teachers and students both receive this one. It needs the
    # request in its context: the methods named here change the answer
    # when a student is asking, and without the request they cannot.
    audience = "both"
    student_answer_in = ("to_representation", "get_score", "get_score_percentage")

    student_name = serializers.SerializerMethodField()
    assignment_title = serializers.CharField(source="assignment.title", read_only=True)
    course = serializers.CharField(source="assignment.course.id", read_only=True)
    score = serializers.SerializerMethodField()
    score_percentage = serializers.SerializerMethodField()
    is_grading_scheduled = serializers.SerializerMethodField()
    max_points = serializers.SerializerMethodField()

    remaining_attempts = serializers.SerializerMethodField()
    review_reasons = TeacherReviewReasonsField()

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "student",
            "student_name",
            "assignment",
            "assignment_title",
            "course",
            "submission_date",
            "score",
            "score_percentage",
            "remaining_attempts",
            "max_points",
            "graded_at",
            "is_published",
            "grading_confidence",
            "grading_state",
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
            "upload_mismatch",
            "flagged_for_review",
            "excused",
            "excused_at",
        ]

        read_only_fields = [
            "submission_date",
            "student_name",
            "assignment_title",
            "course",
            "grading_state",
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
            "score",
            "score_percentage",
            "max_points",
            "graded_at",
            "is_published",
            "grading_confidence",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
        ]

    #: H-127: the teacher's review-queue fields, and what a student is sent
    #: in their place, released or not. `review_reasons` holds both AI
    #: graders' marks for each disputed question; the rest say that the
    #: graders disagreed and how sure the grader was.
    STUDENT_REVIEW_FIELD_VALUES = {
        "needs_review": False,
        "review_reasons": None,
        "review_severity": None,
        "review_tier": None,
        "grading_confidence": None,
    }

    #: H-133: the teacher's scheduling of a grading run, and what a student
    #: is sent in its place. Before release a student is shown nothing that
    #: tells a grade exists or is on its way.
    STUDENT_SCHEDULE_FIELD_VALUES = {
        "scheduled_grading_at": None,
        "grading_task_name": None,
        "is_grading_scheduled": False,
    }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT":
            for key in EXCUSED_FIELDS:
                data.pop(key, None)
            data.update(self.STUDENT_REVIEW_FIELD_VALUES)
            data.update(self.STUDENT_SCHEDULE_FIELD_VALUES)
            # H-133: DONE once the grade is released; until then IDLE, what
            # a submitted paper shows. Never RUNNING or FAILED.
            data["grading_state"] = (
                GradingState.DONE.value
                if instance.is_published
                else GradingState.IDLE.value
            )
            # A student may know when a RELEASED grade was made, not that
            # an unreleased one exists.
            if not instance.is_published:
                data["graded_at"] = None
        return data

    def get_student_name(self, obj) -> str:
        return f"{obj.student.first_name} {obj.student.last_name}"

    def get_score(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT" and not obj.is_published:
            return None
        return obj.score

    def get_score_percentage(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT" and not obj.is_published:
            return None
        return obj.score_percentage

    def get_is_grading_scheduled(self, obj) -> bool:
        return bool(
            obj.scheduled_grading_at and obj.scheduled_grading_at > timezone.now()
        )

    def get_max_points(self, obj) -> int:
        return max_points_shown(obj, self.context.get("request"))

    def get_remaining_attempts(self, obj) -> int:
        return remaining_student_attempts(obj)


class StudentSubmissionDetailSerializer(
    ExcusedFieldsMixin, SubmissionFlagsMixin, serializers.ModelSerializer
):
    # H-141: the teacher's page of a submission. Its student branches are
    # from before the student had a serializer of their own; no student
    # route may build it (the guard holds that).
    audience = "staff"

    score = serializers.SerializerMethodField()
    score_percentage = serializers.SerializerMethodField()
    formatted_grade = serializers.SerializerMethodField()
    full_name = serializers.CharField(source="student.get_full_name", read_only=True)
    first_name = serializers.CharField(source="student.first_name", read_only=True)
    last_name = serializers.CharField(source="student.last_name", read_only=True)
    email = serializers.EmailField(source="student.email", read_only=True)
    is_grading_scheduled = serializers.SerializerMethodField()
    submission_status = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    max_points = serializers.SerializerMethodField()

    grade_status = serializers.SerializerMethodField()
    remaining_attempts = serializers.SerializerMethodField()
    question_breakdown = serializers.SerializerMethodField()
    manual_override = serializers.SerializerMethodField()
    feedback_out_of_date = serializers.SerializerMethodField()
    feedback_edited = serializers.SerializerMethodField()
    review_reasons = TeacherReviewReasonsField()
    pending_result = TeacherPendingResultField()

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "assignment",
            "student",
            "full_name",
            "first_name",
            "last_name",
            "email",
            "submission_status",
            "score",
            "remaining_attempts",
            "max_points",
            "score_percentage",
            "was_regraded",
            "regraded_at",
            # Epic I-2: what produced the current grade (a code).
            "result_source",
            "grade_status",
            "is_published",
            "submission_date",
            "raw_input",
            "formatted_grade",
            "answers",
            "grading_state",
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
            "question_breakdown",
            "manual_override",
            "feedback_out_of_date",
            "feedback_edited",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
            "upload_mismatch",
            "flagged_for_review",
            # H-279: a re-grade held for the teacher (staff only).
            "pending_result",
            "pending_graded_at",
            "excused",
            "excused_at",
        ]

        read_only_fields = [
            "assignment",
            "student",
            "full_name",
            "email",
            "submission_status",
            "grade_status",
            "submission_date",
            "raw_input",
            "grading_state",
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
            "question_breakdown",
            "score",
            "max_points",
            "score_percentage",
            "was_regraded",
            "regraded_at",
            "formatted_grade",
            "is_published",
            "answers",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
        ]

    @extend_schema_field(QuestionEvaluationSerializer(many=True))
    def get_question_breakdown(self, obj):
        """The full per-question grade (question text, student answer,
        rationale, evidence, score) for every question — always present,
        not only when needs_review is set, so a flagged answer can be read
        in the context of the whole submission rather than in isolation. Teacher-facing only: see
        StudentSubmissionDetailStudentVersionSerializer's separately
        whitelisted student-safe subset of these same fields."""
        feedback = obj.feedback if isinstance(obj.feedback, dict) else {}
        return feedback.get("question_evaluations", [])

    @extend_schema_field(ManualOverrideSerializer(allow_null=True))
    def get_manual_override(self, obj):
        """Staff only: who last changed the grade by hand, when, and whether
        the total still equals the sum of its questions; null when nobody
        has. A student's serializer has no such field."""
        feedback = obj.feedback if isinstance(obj.feedback, dict) else {}
        marker = feedback.get("manual_override")
        if not isinstance(marker, dict):
            return None
        return {
            name: marker.get(name) for name in ("total_score", "by", "at", "reconciled")
        }

    def get_feedback_out_of_date(self, obj) -> bool:
        """Staff only: the grade was changed by hand after the AI last
        worded the feedback. Its numbers are up to date; its words may be
        about the old score until POST refresh-feedback words it again."""
        return feedback_out_of_date(obj)

    def get_feedback_edited(self, obj) -> bool:
        """Staff only (Epic E3): the student is shown the teacher's edits of
        the AI feedback. A refresh or a re-grade replaces them."""
        return has_released_edits(obj)

    def get_email(self, obj):
        if "student.local" in obj.student.email:
            return None
        return obj.student.email

    def get_score(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT" and not obj.is_published:
            return None
        return obj.score

    def get_score_percentage(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT" and not obj.is_published:
            return None
        return obj.score_percentage

    def get_formatted_grade(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT":
            # H-127: a student is never sent the column itself.
            if not obj.is_published:
                return None
            return student_safe_formatted_grade(shown_formatted_grade(obj))
        # Epic E3: the teacher reads the words as the student is shown them;
        # the AI's own words are on GET .../feedback-edits.
        return shown_formatted_grade(obj)

    def get_submission_status(self, obj):
        return "SUBMITTED"

    def get_grade_status(self, obj):
        if obj.graded_at and obj.is_published:
            return "GRADED"
        return "NOT GRADED"

    def get_is_grading_scheduled(self, obj) -> bool:
        return bool(
            obj.scheduled_grading_at and obj.scheduled_grading_at > timezone.now()
        )

    def get_max_points(self, obj) -> int:
        return max_points_shown(obj, self.context.get("request"))

    def get_remaining_attempts(self, obj) -> int:
        return remaining_student_attempts(obj)


class StudentSubmissionDetailStudentVersionSerializer(
    SubmissionFlagsMixin, serializers.ModelSerializer
):
    audience = "student"  # H-141

    score = serializers.SerializerMethodField()
    score_percentage = serializers.SerializerMethodField()
    formatted_grade = serializers.SerializerMethodField()
    submission_status = serializers.SerializerMethodField()
    max_points = serializers.SerializerMethodField()
    grade_status = serializers.SerializerMethodField()

    # H-150: these three were declared with sources written with two
    # underscores ("assignment__title"), which name no attribute; being
    # read-only they were skipped, and no student was ever sent them.
    # They are read at the time of the read, released or not. Nothing of
    # a grade: the assignment's title and due date and the course's name.
    assignment_title = serializers.CharField(source="assignment.title", read_only=True)
    # The standard date form, as submission_date beside it; null when the
    # assignment has no due date.
    assignment_due_date = serializers.DateTimeField(
        source="assignment.due_date", read_only=True
    )
    # A course has a name and no title; the key is the one declared.
    course_title = serializers.CharField(
        source="assignment.course.name", read_only=True
    )

    grade_letter = serializers.SerializerMethodField()
    feedback = serializers.SerializerMethodField()
    remaining_attempts = serializers.SerializerMethodField()
    # Not the stored column: before release it carries the grade (H-130).
    raw_input = serializers.SerializerMethodField()

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "assignment",
            "assignment_title",
            "assignment_due_date",
            "course_title",
            "submission_status",
            "score",
            "remaining_attempts",
            "max_points",
            "score_percentage",
            "grade_status",
            "submission_date",
            "raw_input",
            "formatted_grade",
            "grade_letter",
            "feedback",
            "is_published",
            "upload_mismatch",
            "flagged_for_review",
        ]

        read_only_fields = [
            "assignment",
            "assignment_title",
            "assignment_due_date",
            "course_title",
            "submission_status",
            "raw_input",
            "score",
            "grade_status",
            "formatted_grade",
            "max_points",
            "score_percentage",
            "feedback",
        ]

    # What a student is shown of the saved grading result is decided in
    # students/feedback_projection.py (H-127), which every student route
    # shares. second_opinion is not in it at all: it is a second grader's
    # dissenting score and rationale, meant for the teacher's review queue,
    # never for a student to read as ammunition in a grade dispute.

    def get_raw_input(self, obj):
        return answer_document_for_student(obj)

    def get_feedback(self, obj):
        if obj.is_published:
            return student_safe_feedback(shown_feedback(obj))

    def get_score(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT" and not obj.is_published:
            return None
        return obj.score

    def get_score_percentage(self, obj):
        request = self.context.get("request")
        if request and request.user.user_type == "STUDENT" and not obj.is_published:
            return None
        return obj.score_percentage

    def get_formatted_grade(self, obj):
        # This serializer is the student's. H-127: the formatter's output
        # also holds advice to the teacher (its prompt asks for it), so the
        # student is sent a projection of it, and nothing before release.
        if not obj.is_published:
            return None
        return student_safe_formatted_grade(shown_formatted_grade(obj))

    def get_submission_status(self, obj):
        return "SUBMITTED"

    def get_grade_status(self, obj):
        if obj.graded_at and obj.is_published:
            return "GRADED"
        return "NOT GRADED"

    def get_grade_letter(self, obj):
        if obj and obj.score_percentage is not None and obj.is_published:
            from students.services import get_grade_details

            grade_details = get_grade_details(obj.score_percentage)
            return grade_details.get("letter_grade")
        return None

    def get_max_points(self, obj) -> int:
        return max_points_shown(obj, self.context.get("request"))

    def get_remaining_attempts(self, obj) -> int:
        return remaining_student_attempts(obj)


@extend_schema_field(OpenApiTypes.ANY)
class SentAs(serializers.Field):
    """A key that is sent as a constant, whatever the row holds. The row's
    column of that name is not read."""

    def __init__(self, value):
        self.value = value
        super().__init__(read_only=True)

    def get_attribute(self, instance):
        return instance

    def to_representation(self, instance):
        return copy.deepcopy(self.value)


class StudentUploadAnswerSerializer(SubmissionFlagsMixin, serializers.ModelSerializer):
    """H-141: what a student's own answer upload is answered with.

    The route answered with the teacher's StudentSubmissionDetailSerializer,
    built without the request. An upload is refused once the paper is
    graded, but on a paper that is not graded the student was still shown
    the teacher's scheduled grading run and a failed or stale grading
    state.

    The same keys, in the same order, so a page that reads the
    answer finds what it found. The student's own facts keep their values.
    Every staff key is a constant, the value of a paper nobody has graded
    or scheduled: this class does not read the grade's columns at all, so
    what it answers does not depend on the upload having been refused, nor
    on the request. `score` is sent as null, as on the student's other
    routes before release (the teacher's serializer sent the column's
    default, a zero).
    """

    audience = "student"

    full_name = serializers.CharField(source="student.get_full_name", read_only=True)
    first_name = serializers.CharField(source="student.first_name", read_only=True)
    last_name = serializers.CharField(source="student.last_name", read_only=True)
    email = serializers.SerializerMethodField()
    submission_status = serializers.SerializerMethodField()
    remaining_attempts = serializers.SerializerMethodField()
    max_points = serializers.SerializerMethodField()
    # Not the stored column: the student's document (H-130).
    raw_input = serializers.SerializerMethodField()

    score = SentAs(None)
    score_percentage = SentAs(None)
    was_regraded = SentAs(False)
    regraded_at = SentAs(None)
    grade_status = SentAs("NOT GRADED")
    formatted_grade = SentAs(None)
    grading_state = SentAs(GradingState.IDLE.value)
    needs_review = SentAs(False)
    review_reasons = SentAs(None)
    review_severity = SentAs(None)
    review_tier = SentAs(None)
    question_breakdown = SentAs([])
    scheduled_grading_at = SentAs(None)
    grading_task_name = SentAs(None)
    is_grading_scheduled = SentAs(False)
    # H-279: the teacher's page shows a held re-grade; a student never does.
    pending_result = SentAs(None)
    pending_graded_at = SentAs(None)

    class Meta:
        model = StudentSubmission
        # The keys and the order of StudentSubmissionDetailSerializer.
        fields = [
            "id",
            "assignment",
            "student",
            "full_name",
            "first_name",
            "last_name",
            "email",
            "submission_status",
            "score",
            "remaining_attempts",
            "max_points",
            "score_percentage",
            "was_regraded",
            "regraded_at",
            "grade_status",
            "is_published",
            "submission_date",
            "raw_input",
            "formatted_grade",
            "answers",
            "grading_state",
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
            "question_breakdown",
            "scheduled_grading_at",
            "grading_task_name",
            "is_grading_scheduled",
            "upload_mismatch",
            "flagged_for_review",
            # H-279: a re-grade held for the teacher (staff only).
            "pending_result",
            "pending_graded_at",
        ]
        read_only_fields = fields

    def get_email(self, obj):
        if "student.local" in obj.student.email:
            return None
        return obj.student.email

    def get_submission_status(self, obj):
        return "SUBMITTED"

    def get_remaining_attempts(self, obj) -> int:
        return remaining_student_attempts(obj)

    def get_max_points(self, obj):
        # What a submitted paper shows (H-133): the assignment's total, not
        # the maximum the grader stores on the row.
        return obj.assignment.total_points

    def get_raw_input(self, obj):
        return answer_document_for_student(obj)


@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": {"type": "number", "minimum": 0},
        "example": {"3": 8, "5": 4.5},
    }
)
class QuestionScoresField(serializers.JSONField):
    """The body's question_scores. Not validated by DRF: the route checks it
    as a whole (students/question_scores.py), so every refusal is one text."""


class StudentSubmissionGradeUpdateSerializer(serializers.ModelSerializer):
    audience = "staff"  # H-141: the teacher's manual grade

    question_scores = QuestionScoresField(
        required=False,
        help_text=(
            "New scores for individual questions, keyed by question number "
            'as text: {"3": 8, "5": 4.5}. Any value from 0 to that '
            "question's maximum points, with at most 2 decimal places. Only "
            "the questions named change. The total and percentage are "
            "recalculated from ALL the questions in the same save. If "
            "'score' is sent too it must equal that total (within 0.01)."
        ),
    )

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "score",
            "question_scores",
        ]
        extra_kwargs = {
            "score": {
                "required": False,
                "help_text": (
                    "A new total for the whole submission, 0 up to the "
                    "assignment's maximum points, at most 2 decimal places. "
                    "Sent alone, the questions are not changed and the "
                    "result is marked as not matching them "
                    "(manual_override.reconciled false). Sent with "
                    "'question_scores' it must equal their total."
                ),
            }
        }


class StudentSubmissionTeacherFeedbackSerializer(serializers.ModelSerializer):
    audience = "staff"  # H-141: the teacher's feedback route

    class Meta:
        model = StudentSubmission
        fields = [
            "id",
            "formatted_grade",
            "answers",
        ]


class StudentSubmissionGradeAsyncSerializer(serializers.Serializer):
    """Serializer for async grade engine task ID"""

    submission_id = serializers.UUIDField(read_only=True)
    task_id = serializers.UUIDField(read_only=True)
    message = serializers.CharField(read_only=True)


class StudentSubmissionUploadAsyncSerializer(serializers.Serializer):
    """Serializer for async upload answers task ID"""

    task_id = serializers.UUIDField(read_only=True)
    message = serializers.CharField(read_only=True)


class StudentSubmissionUpdateAsyncSerializer(serializers.Serializer):
    """Serializer for the async raw-text re-extraction task ID"""

    submission_id = serializers.UUIDField(read_only=True)
    task_id = serializers.UUIDField(read_only=True)
    message = serializers.CharField(read_only=True)


class StudentSubmissionFormattedGradeAsyncSerializer(serializers.Serializer):
    """Serializer for async formatted grade task ID"""

    submission_id = serializers.UUIDField(read_only=True)
    task_id = serializers.UUIDField(read_only=True)
    message = serializers.CharField(read_only=True)


class StudentListSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(source="get_full_name", read_only=True)
    enrolled_courses = serializers.SerializerMethodField()
    teacher = serializers.SerializerMethodField()
    grade = serializers.SerializerMethodField()
    total_assignments_in_course = serializers.SerializerMethodField()
    total_assignments_submitted = serializers.SerializerMethodField()
    percentage_of_submission = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    at_risk = serializers.SerializerMethodField()
    grade_trend = serializers.SerializerMethodField(
        help_text=(
            "IMPROVING, DECLINING, STABLE or INSUFFICIENT DATA: the student's "
            "last six graded scores across this teacher's courses, from the "
            "same verdict as at_risk (H-251). Filter with ?grade_trend=."
        )
    )
    trend_delta = serializers.SerializerMethodField(
        help_text=(
            "How far the grade moved over those scores, in percentage "
            "points; 3 or more either way is IMPROVING or DECLINING."
        )
    )

    class Meta:
        model = CustomUser
        fields = [
            "id",
            "full_name",
            "email",
            "enrolled_courses",
            "teacher",
            "grade",
            "total_assignments_in_course",
            "total_assignments_submitted",
            "percentage_of_submission",
            "at_risk",
            "grade_trend",
            "trend_delta",
        ]

    def get_email(self, obj):
        if obj.email and str(obj.email).endswith("@student.local"):
            return None
        return obj.email

    def _enrollments(self, obj):
        """Every enrollment for this student, from the prefetch cache.

        `.filter()` on a related manager always issues a fresh query, even
        when the caller prefetched the relation. Six of the methods below
        need an enrollment, so going through the cache once here is the
        difference between ~1 query per student and ~6.
        """
        # H-196: in the one defined order, whether or not the view prefetched.
        return sorted(obj.enrollments.all(), key=enrollment_list_key)

    def _get_relevant_course(self, obj):
        """Which course this row is 'about', memoised per student.

        Six SerializerMethodFields call this, and it used to run its
        lookups again for every one of them - so a page of 20 students cost
        well over a hundred queries before any of the counts below ran.
        """
        if not hasattr(self, "_relevant_course_cache"):
            self._relevant_course_cache = {}
        if obj.pk in self._relevant_course_cache:
            return self._relevant_course_cache[obj.pk]

        course = self._resolve_relevant_course(obj)
        self._relevant_course_cache[obj.pk] = course
        return course

    def _resolve_relevant_course(self, obj):
        enrollments = self._enrollments(obj)
        request = self.context.get("request")

        if request:
            course_id = request.query_params.get("enrollments__course")
            if course_id:
                for enrollment in enrollments:
                    if str(enrollment.course_id) == str(course_id):
                        return enrollment.course

            # fallback: first course taught by the authenticated user if teacher
            if (
                hasattr(request.user, "user_type")
                and request.user.user_type == "TEACHER"
            ):
                for enrollment in enrollments:
                    if enrollment.course.teacher_id == request.user.id:
                        return enrollment.course

        return enrollments[0].course if enrollments else None

    def get_enrolled_courses(self, obj):
        # One object per enrollment (id/name/description), not a bare name
        # string - a consumer needs the id to act on it (e.g. pass it back
        # as `?enrollments__course=<id>`), and `description` moved here
        # since `course_description` named exactly one ambiguous "relevant"
        # course with no way to know which one without the resolution rule.
        return [
            {
                "id": enrollment.course.id,
                "name": enrollment.course.name,
                "description": enrollment.course.description,
            }
            for enrollment in self._enrollments(obj)
        ]

    def get_teacher(self, obj):
        course = self._get_relevant_course(obj)
        if course and course.teacher:
            return f"{course.teacher.first_name} {course.teacher.last_name}"
        return None

    def _counted_enrollments(self, obj):
        """The enrolments every number of the row is built from (`grade`,
        `at_risk` and the three counts): every one of `_enrollments(obj)`
        except WITHDRAWN, as `.active()` and the all-students route count
        them (H-230), within the page's `enrollments__course__session`
        (H-234). The course filter only narrows which students appear; it
        changes none of their numbers (the user's rule, 2026-10-14). A course
        the student withdrew from is still listed in `enrolled_courses`, but
        its work that came due afterwards is not missing work, and its old
        grades are not their grade now.
        """
        return grade_basis_enrollments(
            self._enrollments(obj),
            session_id=self._filter_uuid("enrollments__course__session"),
        )

    def _filter_uuid(self, name):
        # MyStudentsFilter has already answered 400 for a value that is
        # not a UUID; str(uuid.UUID(...)) makes any spelling of one (upper
        # case, no dashes) the same text the database's id prints as.
        request = self.context.get("request")
        value = request.query_params.get(name) if request else None
        return str(uuid.UUID(value)) if value else None

    def _teacher_course_ids(self, obj):
        return {enrollment.course_id for enrollment in self._counted_enrollments(obj)}

    def _cross_course_submissions(self, obj):
        """Every submission of this student's that falls under a course
        this teacher teaches them - every one of `_counted_enrollments(obj)`,
        not just the one "relevant" course `teacher` describes. `grade` and
        `at_risk` are person-level summaries now, so both are built from
        this, not from one course's slice of it.
        """
        course_ids = self._teacher_course_ids(obj)
        return [
            submission
            for submission in obj.submissions.all()
            if submission.assignment.course_id in course_ids
        ]

    def _cross_course_grade(self, obj):
        """The points-weighted grade across every course this teacher
        teaches this student, memoised per student - the same
        grade_service formula every other final-grade figure in the
        codebase uses, just fed this student's FULL submission set instead
        of one course's.
        """
        if not hasattr(self, "_cross_course_grade_cache"):
            self._cross_course_grade_cache = {}
        if obj.pk in self._cross_course_grade_cache:
            return self._cross_course_grade_cache[obj.pk]

        # Same row selection as classrooms.signals.compute_final_grade (the
        # stored StudentCourse.final_grade this used to just read): graded
        # and scored, keyed on `graded_at`/`score`, NOT `score_percentage` -
        # a submission graded before that field existed/was backfilled
        # still counts (H-33), same as the per-course figure always did.
        grade = grade_service.cross_course_grade(
            self._cross_course_submissions(obj),
            student_id=obj.pk,
            course_ids=self._teacher_course_ids(obj),
        )
        self._cross_course_grade_cache[obj.pk] = grade
        return grade

    def get_grade(self, obj):
        grade = self._cross_course_grade(obj)
        if grade is None:
            return None
        grade_details = get_grade_details(grade)
        return {
            "letter_grade": grade_details["letter_grade"],
            "gpa": grade_details["gpa"],
            "remark": grade_details["remark"],
            "percentage": grade,
        }

    def get_total_assignments_in_course(self, obj):
        # H-234: over the same enrolments as `grade` and `at_risk`, not the
        # one "relevant" course. H-235 (the user's rule): published
        # assignments only, due or not; drafts and unpublished ones are out.
        # Read from the prefetch cache, not a fresh query per student.
        return sum(
            1
            for enrollment in self._counted_enrollments(obj)
            for assignment in enrollment.course.assignments.all()
            if self._is_published(assignment)
        )

    def get_total_assignments_submitted(self, obj):
        # H-234: the student's submissions in the counted courses; H-235:
        # to the published assignments the total counts.
        course_ids = self._teacher_course_ids(obj)
        return sum(
            1
            for submission in obj.submissions.all()
            if submission.assignment.course_id in course_ids
            and self._is_published(submission.assignment)
        )

    def get_percentage_of_submission(self, obj):
        total = self.get_total_assignments_in_course(obj)
        if total == 0:
            return 0.0
        submitted = self.get_total_assignments_submitted(obj)
        return round((submitted / total) * 100, 2)

    @staticmethod
    def _is_published(assignment):
        """Published, as the counts (H-235) mean it: the shared definition
        (assignments.models.is_published)."""
        return is_published(assignment)

    @staticmethod
    def _is_expected_by_now(assignment):
        """Published and due: the shared definition
        (assignments.models.is_expected_by_now), which the dashboards' query
        form (expected_q) also follows. It filters the prefetched
        `course.assignments.all()` cache, not a query."""
        return is_expected_by_now(assignment)

    def _risk_result(self, obj):
        """StudentRiskEvaluator's verdict across EVERY course this teacher
        teaches this student, memoised per student (same reasoning as
        `_get_relevant_course`: `at_risk` and any future risk-derived field
        must not re-run this per field). `grade` became a cross-course
        summary, so at_risk follows the same basis rather than judging a
        student's overall standing off whichever one course happened to be
        "relevant".
        """
        if not hasattr(self, "_risk_result_cache"):
            self._risk_result_cache = {}
        if obj.pk in self._risk_result_cache:
            return self._risk_result_cache[obj.pk]

        submissions = self._cross_course_submissions(obj)
        graded_scores = [
            grade_service.risk_score_row(submission)
            for submission in submissions
            if submission.score_percentage is not None
        ]
        expected_count = sum(
            1
            for enrollment in self._counted_enrollments(obj)
            for assignment in enrollment.course.assignments.all()
            if self._is_expected_by_now(assignment)
        )
        result = StudentRiskEvaluator().evaluate(
            RiskInputs(
                expected_assignment_count=expected_count,
                # H-237: only submissions to work that is due count toward
                # the rate, so an early submission cannot hide a missed one.
                submitted_count=sum(
                    1
                    for submission in submissions
                    if self._is_expected_by_now(submission.assignment)
                ),
                graded_scores=graded_scores,
            )
        )

        self._risk_result_cache[obj.pk] = result
        return result

    def get_at_risk(self, obj) -> bool:
        return self._risk_result(obj).at_risk

    def get_grade_trend(self, obj) -> str:
        return self._risk_result(obj).grade_trend

    def get_trend_delta(self, obj) -> float:
        return self._risk_result(obj).trend_delta
