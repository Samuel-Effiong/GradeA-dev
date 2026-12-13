import logging
import secrets
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.validators import MinLengthValidator
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.validators import UniqueTogetherValidator

from assignments.models import AssignmentStatus
from assignments.serializers import (
    AssignmentListSerializer,
    AssignmentListStudentSerializer,
)
from assignments.services import get_student_assignment_status
from AutoGrader.image_formats import ProfileImageField, validate_image_format
from AutoGrader.tasks import send_email_task
from billing.context import (
    clear_license_invitation_context,
    set_license_invitation_context,
)
from students.serializers import StudentSerializer
from students.services import get_grade_details
from tags import services as tag_services
from tags.assignment_field import tags_enabled
from tags.models import Tag
from users.models import CustomUser, UserTypes
from users.serializers import CustomUserSerializer

from . import grade_service
from .models import (
    Course,
    EnrollmentStatusType,
    School,
    Session,
    SessionOwnerType,
    StudentCourse,
    Topic,
    teacher_can_reach_course,
)


class SessionSerializer(serializers.ModelSerializer):
    """Serializer for the AcademicTerm model."""

    teacher = serializers.HiddenField(default=serializers.CurrentUserDefault())
    school = serializers.PrimaryKeyRelatedField(read_only=True)  # added
    owner_type = serializers.ChoiceField(
        choices=SessionOwnerType.choices, read_only=True
    )

    class Meta:
        model = Session
        fields = [
            "id",
            "name",
            "owner_type",
            "teacher",
            "school",
            "is_active",
            "created_by",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "owner_type",
            "teacher",
            "school",
            "created_by",
            "created_at",
        ]

    #: H-147: what a student is sent in place of the ids of the school
    #: that owns a session and of the staff account that created it.
    STUDENT_FIELD_VALUES = {"school": None, "created_by": None}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if getattr(user, "user_type", None) == UserTypes.STUDENT:
            data.update(self.STUDENT_FIELD_VALUES)
        return data


class TopicSerializer(serializers.ModelSerializer):
    """Serializer for Topic"""

    class Meta:
        model = Topic
        fields = [
            "id",
            "name",
            "course",
        ]
        read_only_fields = [
            "id",
        ]

        extra_kwargs = {
            "course": {"write_only": True},
        }

        validators = [
            UniqueTogetherValidator(
                queryset=Topic.objects.all(),
                fields=["name", "course"],
                message="This Course already has this topic",
            )
        ]

    def validate_name(self, value):
        """Validate that name is not empty."""
        if not value.strip():
            raise serializers.ValidationError("Name cannot be empty.")
        return value

    def validate_course(self, value):
        """Reject a course the requesting teacher doesn't own.

        `course` is a plain writable PK field, so without this a caller
        could attach a topic to any course in the system just by knowing
        (or enumerating) its UUID - the viewset's get_queryset() only
        scopes reads and edits of existing rows, never the course a NEW
        topic points at.
        """
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else None
        if user is None or not user.is_authenticated:
            # Fail closed (H-18 hardening): a caller that builds this
            # serializer without the request must not skip the check.
            raise serializers.ValidationError("You do not have access to this course.")

        if user.is_superuser and user.user_type == UserTypes.SUPER_ADMIN:
            return value

        if not teacher_can_reach_course(user, value):
            raise serializers.ValidationError("You do not have access to this course.")
        return value


class CourseSubjectSerializer(serializers.Serializer):
    """The `subject` of a course: the teacher's own Subject tag."""

    id = serializers.UUIDField()
    name = serializers.CharField()


class SubjectTagField(serializers.PrimaryKeyRelatedField):
    """One of the requesting teacher's own Subject tags. Any other id gets
    the framework's "does not exist" refusal, which reveals nothing."""

    def get_queryset(self):
        user = getattr(self.context.get("request"), "user", None)
        if user is None or not user.is_authenticated:
            return Tag.objects.none()
        return tag_services.own_subject_tags(user)


class CourseSerializer(serializers.ModelSerializer):
    """Serializer for the Section model.
    I ask for open eyes and hears to every person using this software
    """

    teacher = serializers.HiddenField(default=serializers.CurrentUserDefault())

    student_count = serializers.SerializerMethodField(method_name="get_student_count")
    students = serializers.SerializerMethodField(method_name="get_students")

    topics = TopicSerializer(many=True, read_only=True)
    topic_names = serializers.ListField(
        child=serializers.CharField(max_length=100),
        write_only=True,
        required=False,
        allow_empty=True,
    )
    assignment_count = serializers.SerializerMethodField()
    # A method field rather than a nested serializer so a student's payload
    # can be filtered to published work - see get_assignments. The schema
    # and every teacher's output are unchanged.
    assignments = serializers.SerializerMethodField()

    class Meta:
        model = Course
        fields = [
            "id",
            "name",
            "session",
            "teacher",
            "is_active",
            "created_at",
            "description",
            "student_count",
            "assignment_count",
            "students",
            "topics",
            "topic_names",
            "assignments",
            "grade_level",
        ]
        read_only_fields = ["id", "created_at", "teacher"]

        extra_kwargs = {
            "is_active": {"required": False},
            "grade_level": {
                # Null clears it; "" is refused, so it is stored one way only.
                "allow_blank": False,
                "help_text": (
                    "Optional; null clears it. AI writes new assignments for "
                    "this grade. Sent to the teacher only, never to a student."
                ),
            },
        }

    #: Owner 2026-12-13: the teacher's settings, never in a student's payload.
    TEACHER_ONLY_FIELDS = ("subject", "grade_level")

    def validate_session(self, value):
        """Ensure a course can only be attached to a session the requesting
        teacher actually owns/has access to — otherwise a teacher could
        point a course at another teacher's individual session or another
        school's session by guessing/enumerating the UUID."""
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else None
        if user is None or not user.is_authenticated:
            # Fail closed (H-18 hardening): a caller that builds this
            # serializer without the request must not skip the check.
            raise serializers.ValidationError("You do not have access to this session.")

        if value is None:
            # H-295: a course needs a session (the field is nullable only for
            # legacy rows). Omitted, null or "" used to crash below (500);
            # it is the framework's own "required" refusal instead.
            raise serializers.ValidationError(
                self.fields["session"].error_messages["required"], code="required"
            )

        if value.owner_type == SessionOwnerType.INDIVIDUAL:
            if user.is_under_license() or value.teacher_id != user.id:
                raise serializers.ValidationError(
                    "You do not have access to this session."
                )
        elif value.owner_type == SessionOwnerType.SCHOOL:
            if not user.is_under_license() or value.school_id != user.school_id:
                raise serializers.ValidationError(
                    "You do not have access to this session."
                )
        return value

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Epic E2: a new course can be seeded from a category template. The
        # field exists only while GRADE_CATEGORIES_ENABLED is on.
        if grade_service.categories_enabled():
            self.fields["template_id"] = serializers.UUIDField(
                write_only=True, required=False, allow_null=True
            )
        # The subject fields exist only while TAGS_ENABLED is on.
        if tags_enabled():
            self.fields["subject_tag_id"] = SubjectTagField(
                source="subject_tag",
                queryset=Tag.objects.all(),
                write_only=True,
                required=False,
                allow_null=True,
                help_text=(
                    "Optional: one of your own Subject tags (GET "
                    "/tags?tag_type=SUBJECT); null clears it. It is added to "
                    "every assignment created in the course from then on."
                ),
            )
            self.fields["subject"] = serializers.SerializerMethodField()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        user = getattr(self.context.get("request"), "user", None)
        if getattr(user, "user_type", None) != UserTypes.TEACHER:
            for name in self.TEACHER_ONLY_FIELDS:
                data.pop(name, None)
        return data

    @extend_schema_field(CourseSubjectSerializer(allow_null=True))
    def get_subject(self, obj):
        tag = tag_services.course_subject(obj)
        return None if tag is None else {"id": str(tag.pk), "name": tag.name}

    def _lock_subject(self, validated_data):
        """Hold the picked tag until the course is saved: one deleted since
        the check above gets that check's refusal, not a database error."""
        tag = validated_data.get("subject_tag")
        if tag is None:
            return
        locked = tag_services.lock_course_subject(self.context["request"].user, tag.pk)
        if locked is None:
            field = self.fields["subject_tag_id"]
            message = field.error_messages["does_not_exist"].format(pk_value=tag.pk)
            raise serializers.ValidationError(
                {"subject_tag_id": [message]}, code="does_not_exist"
            )
        validated_data["subject_tag"] = locked

    def validate_template_id(self, value):
        from classrooms.views_grade_categories import templates_visible_to

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if value is not None and (
            user is None or not templates_visible_to(user).filter(pk=value).exists()
        ):
            raise serializers.ValidationError(
                'Invalid pk "' + str(value) + '" - object does not exist.'
            )
        return value

    def create(self, validated_data):
        """Create course and associated topics from topic_names."""
        topic_names = validated_data.pop("topic_names", [])
        template_id = validated_data.pop("template_id", None)
        with transaction.atomic():
            self._lock_subject(validated_data)
            course = super().create(validated_data)
        if template_id is not None:
            from classrooms.views_grade_categories import apply_template

            request = self.context.get("request")
            apply_template(course, template_id, actor=request.user, request=request)

        # Create topics from the list of names
        for topic_name in topic_names:
            Topic.objects.get_or_create(name=topic_name.strip(), course=course)

        return course

    def update(self, instance, validated_data):
        """Update course and replace topics if topic_names is provided."""
        topic_names = validated_data.pop("topic_names", None)
        # A template seeds a NEW course only; on an update it is ignored.
        validated_data.pop("template_id", None)
        with transaction.atomic():
            self._lock_subject(validated_data)
            # The save below writes the whole row, so look at the course as it
            # is now. Deleted since this request loaded it: the usual 404.
            now = get_object_or_404(
                Course.objects.select_for_update().only("subject_tag_id"),
                pk=instance.pk,
            )
            if "subject_tag" not in validated_data:
                # The tag may have been merged away or deleted in between.
                instance.subject_tag_id = now.subject_tag_id
            course = super().update(instance, validated_data)

        # If topic_names is provided, make the course's topics match it.
        # H-297: match by name, never delete-and-recreate. A topic whose name
        # is still listed keeps its row, so the assignments filed under it
        # stay filed under it. A topic no longer listed is deleted, and its
        # assignments stay, unfiled (Assignment.topic is SET_NULL). The old
        # code deleted every topic and, through a CASCADE, every assignment
        # filed under one, with its submissions and grades.
        if topic_names is not None:
            wanted = list(dict.fromkeys(name.strip() for name in topic_names))
            instance.topics.exclude(name__in=wanted).delete()
            for topic_name in wanted:
                Topic.objects.get_or_create(name=topic_name, course=course)

        return course

    def get_student_count(self, obj) -> int:
        # H-147: a student is sent this too. The founder's representative
        # allowed the size of the class, as a bare number, and nothing else
        # about classmates (2026-10-06).
        if hasattr(obj, "student_count"):
            return obj.student_count

        return (
            obj.enrollments.exclude(enrollment_status=EnrollmentStatusType.WITHDRAWN)
            .distinct()
            .count()
        )

    def _requesting_student(self):
        """The requester when they are a student, otherwise None.

        Only a student's course payload is filtered. Teachers, school
        admins and superadmins keep exactly what they have always received.
        """
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if getattr(user, "user_type", None) == UserTypes.STUDENT:
            return user
        return None

    def _visible_assignments(self, obj):
        """Every assignment for staff; only PUBLISHED ones for a student.

        Drafts and unpublished work are the teacher's, and the assignments
        endpoints already hide them from students by the same rule. Filtered
        in Python: calling .filter() would discard the view's prefetch and
        issue a query per course.
        """
        assignments = obj.assignments.all()
        if self._requesting_student() is None:
            return assignments
        return [a for a in assignments if a.status == AssignmentStatus.PUBLISHED]

    @extend_schema_field(AssignmentListSerializer(many=True))
    def get_assignments(self, obj):
        if self._requesting_student() is not None:
            # H-147: the student's own view of each assignment, the shape
            # the assignment list route gives them. The teacher's list
            # carries `submission_count` (how many classmates have handed
            # in) and the scheduling of a grading run (H-133's rule).
            return AssignmentListStudentSerializer(
                many=True, context=self.context
            ).to_representation(self._visible_assignments(obj))
        return AssignmentListSerializer(
            many=True, context=self.context
        ).to_representation(self._visible_assignments(obj))

    def get_assignment_count(self, obj):
        if self._requesting_student() is not None:
            # Must agree with the filtered `assignments` list. An annotated
            # count, if one is ever added, would include drafts.
            return len(self._visible_assignments(obj))

        if hasattr(obj, "assignment_count"):
            return obj.assignment_count

        # len() of the prefetch cache. `.distinct().count()` discarded it and
        # issued a fresh COUNT for every course on the page; distinct() was
        # pointless anyway, since assignments is a plain reverse FK and the
        # query has no join that could duplicate a row.
        return len(obj.assignments.all())

    @extend_schema_field(StudentSerializer(many=True))
    def get_students(self, obj):
        viewer = self._requesting_student()
        if viewer is not None:
            return self._own_entry(obj, viewer)

        if hasattr(obj, "active_enrollments"):
            enrolled_students = [
                enrollment.student for enrollment in obj.active_enrollments
            ]
        else:
            enrolled_students = [
                enrollment.student
                for enrollment in obj.enrollments.exclude(
                    enrollment_status=EnrollmentStatusType.WITHDRAWN
                )
                .select_related("student")
                .in_list_order()
            ]

        # The enrollment status each student holds in THIS course, passed
        # down so StudentSerializer.get_enrollment_status can read it
        # instead of issuing its own query per student.
        if hasattr(obj, "active_enrollments"):
            status_by_student = {
                enrollment.student_id: enrollment.enrollment_status
                for enrollment in obj.active_enrollments
            }
        else:
            status_by_student = None

        serializer = StudentSerializer(
            enrolled_students,
            many=True,
            context={"course": obj, "enrollment_status_by_student": status_by_student},
        )

        return serializer.data

    def _own_entry(self, obj, viewer):
        """H-147: a student sees nothing of their classmates. Their roster
        is their own entry and no other: built from the one enrolment that
        is theirs, not from the roster with the others taken out."""
        if hasattr(obj, "active_enrollments"):
            own = [e for e in obj.active_enrollments if e.student_id == viewer.pk]
        else:
            own = list(
                obj.enrollments.exclude(
                    enrollment_status=EnrollmentStatusType.WITHDRAWN
                )
                .filter(student=viewer)
                .in_list_order()
            )
        return StudentSerializer(
            [e.student for e in own],
            many=True,
            context={
                "course": obj,
                "enrollment_status_by_student": {
                    e.student_id: e.enrollment_status for e in own
                },
            },
        ).data


class StudentCourseSerializer(serializers.ModelSerializer):
    """Serializer for the StudentSection model."""

    course_description = serializers.CharField(
        source="course.description", read_only=True
    )
    course_title = serializers.CharField(source="course.name", read_only=True)
    teacher = serializers.SerializerMethodField()
    total_no_of_assignment = serializers.SerializerMethodField()
    total_assignment_submitted = serializers.SerializerMethodField()
    submitted_assignment_percentage = serializers.SerializerMethodField()
    grade_letter = serializers.SerializerMethodField()

    class Meta:
        model = StudentCourse
        fields = [
            "id",
            "student",
            "course",
            "course_title",
            "course_description",
            "teacher",
            "total_no_of_assignment",
            "total_assignment_submitted",
            "submitted_assignment_percentage",
            "created_at",
            "enrollment_status",
            "withdrawal_date",
            "final_grade",
            "grade_letter",
            "auto_added",
        ]
        # `student` and `course` are read-only. The viewset exposes no POST
        # (see StudentCourseViewSet.http_method_names), so the only thing
        # their writability ever achieved was letting a PATCH re-point an
        # enrollment the teacher legitimately owns at ANOTHER teacher's
        # course, or at a different student - get_queryset() scopes which
        # row you may edit, not what you may write into it.
        read_only_fields = ["id", "created_at", "auto_added", "student", "course"]

    def get_teacher(self, obj):
        return obj.course.teacher.get_full_name()

    # H-130. The stored `final_grade` counts every graded submission,
    # released or not: it is the staff figure. A student must not learn
    # that a grade exists before the teacher releases it, so anyone who is
    # not staff gets the figure that released work alone implies, by the
    # same arithmetic. "Not staff" rather than "a student": a reader this
    # cannot identify is treated as one. Staff here means a teacher: the
    # viewset serves enrollments to teachers and students and to nobody
    # else (StudentCourseViewSet.get_queryset).

    def _reader_is_staff(self):
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else None
        return getattr(user, "user_type", None) == UserTypes.TEACHER

    def _final_grade_for_reader(self, obj):
        if self._reader_is_staff():
            return obj.final_grade
        # The viewset's own prefetch (student__submissions, each with its
        # assignment): no query per enrollment.
        return grade_service.released_course_grade(
            obj.student.submissions.all(), obj.course_id, student_id=obj.student_id
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._reader_is_staff():
            grade = self._final_grade_for_reader(instance)
            data["final_grade"] = (
                None
                if grade is None
                else self.fields["final_grade"].to_representation(grade)
            )
        return data

    def validate_final_grade(self, value):
        """Validate that final_grade is between 0 and 100."""
        if value is not None and (value < 0 or value > 100):
            raise serializers.ValidationError("Final grade must be between 0 and 100.")
        return value

    def validate_participation_score(self, value):
        """Validate that participation_score is between 0 and 100."""
        if value < 0 or value > 100:
            raise serializers.ValidationError(
                "Participation score must be between 0 and 100."
            )
        return value

    # The three counts below all read from the caches the viewset already
    # populates (prefetch_related("course__assignments") and the scoped
    # "student__submissions" Prefetch), rather than issuing their own
    # queries. `.count()` and `.filter()` both bypass a prefetch cache, so
    # the previous versions cost four extra round trips PER ROW - a 100-row
    # page of /student-course was ~400 avoidable queries.

    def _course_assignments(self, obj):
        # This viewset serves both the owning teacher and the enrolled
        # student (see StudentCourseViewSet.get_queryset). A teacher sees
        # every assignment they authored, drafts included - see
        # test_the_counts_are_still_correct. A student must not learn a
        # draft exists at all, so their counts have to agree with the
        # PUBLISHED-only filter get_assignments applies below, or the
        # stats and the assignment table disagree (the bug this fixes).
        assignments = obj.course.assignments.all()
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else None
        if getattr(user, "user_type", None) != UserTypes.STUDENT:
            return list(assignments)
        return [a for a in assignments if a.status == AssignmentStatus.PUBLISHED]

    def _submitted_assignment_ids(self, obj):
        return {
            submission.assignment_id
            for submission in obj.student.submissions.all()
            if submission.assignment.course_id == obj.course_id
        }

    def get_total_no_of_assignment(self, obj):
        return len(self._course_assignments(obj))

    def get_total_assignment_submitted(self, obj):
        submitted = self._submitted_assignment_ids(obj)
        return sum(1 for a in self._course_assignments(obj) if a.id in submitted)

    def get_submitted_assignment_percentage(self, obj):
        total = self.get_total_no_of_assignment(obj)
        if not total:
            return 0
        return (self.get_total_assignment_submitted(obj) / total) * 100

    def get_grade_letter(self, obj):
        # `is not None`, not truthiness: a genuine 0.00 is a grade (an F),
        # not the absence of one.
        grade = self._final_grade_for_reader(obj)
        if grade is None:
            return None
        return get_grade_details(grade)


class StudentCourseDetailSerializer(StudentCourseSerializer):
    assignments = serializers.SerializerMethodField()

    class Meta(StudentCourseSerializer.Meta):
        fields = StudentCourseSerializer.Meta.fields + ["assignments"]

    def get_assignments(self, obj):
        # Filter the prefetched assignments in Python: calling .filter() on
        # the prefetched .all() would discard the prefetch cache and issue
        # a fresh query per enrollment row — the exact N+1 the view's
        # prefetch_related("course__assignments") exists to prevent.
        # Shares _course_assignments with the stats fields above so the
        # table and the header counts can never disagree again.
        assignments = self._course_assignments(obj)

        # Filter pre-fetched submissions for this specific student

        submissions = {
            s.assignment_id: s
            for s in obj.student.submissions.all()
            if s.assignment.course_id == obj.course_id
        }

        result = []

        for assignment in assignments:
            submission = submissions.get(assignment.id)

            # Status and score for this assignment
            status = get_student_assignment_status(assignment, submission)
            if submission and submission.graded_at and submission.is_published:
                score = submission.score
            else:
                score = None

            result.append(
                {
                    "id": assignment.id,
                    "title": assignment.title,
                    "instructions": assignment.instructions,
                    "total_points": assignment.total_points,
                    "due_date": assignment.due_date,
                    "status": status,
                    "score": score,
                }
            )

        return result


class AddStudentToCourseSerializer(serializers.Serializer):
    """Serializer for adding students to a course.

    H-148: the teacher names the student here. A student does not name
    themselves (the account edit refuses it), so an add by email alone
    made a student nobody could name. The rule for each name is the direct
    add's.
    """

    email = serializers.EmailField(required=True)
    first_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)], required=True
    )
    middle_name = serializers.CharField(
        max_length=150,
        default="",
        allow_blank=True,
    )
    last_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)], required=True
    )

    def validate_email(self, value):
        """
        Validate that the email:
        1. Is not associated with a teacher account
        2. Is a valid email format (handled by EmailField)
        """
        from .services import (
            NOT_A_STUDENT_MESSAGE,
            find_account_by_email,
            is_placeholder_email,
            normalize_email,
        )

        value = normalize_email(value)
        # H-99: a placeholder address is the server's key to a roster-only
        # student, never something a caller may supply.
        if is_placeholder_email(value):
            raise serializers.ValidationError(NOT_A_STUDENT_MESSAGE)
        existing_user = find_account_by_email(value)

        # H-71: one neutral answer for every non-student role, so the form
        # doesn't tell a teacher which addresses belong to staff.
        if existing_user and existing_user.user_type != UserTypes.STUDENT:
            raise serializers.ValidationError(NOT_A_STUDENT_MESSAGE)

        return value


def _create_placeholder_student(**fields):
    """Create a roster-only student under a fresh placeholder address (H-99).

    Only ever creates. An address that is already in use is skipped, not
    attached: this row is a new student, whoever else has the same name.
    The check and the insert are not one statement, so two requests could
    still pick the same token; the unique `email` column refuses the second
    insert, and that request takes another address.
    """
    from .services import (
        PLACEHOLDER_EMAIL_ATTEMPTS,
        find_account_by_email,
        new_placeholder_email,
    )

    for _ in range(PLACEHOLDER_EMAIL_ATTEMPTS):
        email = new_placeholder_email(fields["first_name"], fields["last_name"])
        if find_account_by_email(email) is not None:
            continue
        try:
            with transaction.atomic():
                return CustomUser.objects.create(email=email, **fields)
        except IntegrityError:
            continue
    # The views' own fallback sentence: no new wording for a case that
    # needs several 64-bit collisions in a row.
    raise serializers.ValidationError(
        "We couldn't add this student to the course. Please try again."
    )


class DirectAddStudentSerializer(serializers.Serializer):
    """Serializer for directly adding and activating a student in a course."""

    first_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)], required=True
    )
    middle_name = serializers.CharField(
        max_length=150,
        default="",
        allow_blank=True,
    )
    last_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)], required=True
    )
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    profile_image = ProfileImageField(
        required=False,
        allow_null=True,
        validators=[validate_image_format],
    )

    def validate_email(self, value):
        if not value:
            return value

        from .services import (
            NOT_A_STUDENT_MESSAGE,
            find_account_by_email,
            is_placeholder_email,
            normalize_email,
        )

        value = normalize_email(value)
        # H-99: a placeholder address is the server's key to a roster-only
        # student, never something a caller may supply.
        if is_placeholder_email(value):
            raise serializers.ValidationError(NOT_A_STUDENT_MESSAGE)
        existing_user = find_account_by_email(value)

        # H-71: every non-student role, not just teachers, and the same
        # neutral answer as single add. An admin address used to pass here
        # and fail later as a 500, so the status code told the roles apart.
        if existing_user and existing_user.user_type != UserTypes.STUDENT:
            raise serializers.ValidationError(NOT_A_STUDENT_MESSAGE)

        return value

    def validate(self, attrs):
        first_name = attrs.get("first_name")
        last_name = attrs.get("last_name")
        middle_name = attrs.get("middle_name", "")
        course = self.context.get("course")

        if course:
            existing_enrollments = StudentCourse.find_name_conflicts(
                course=course,
                first_name=first_name,
                last_name=last_name,
                middle_name=middle_name,
            )

            if existing_enrollments.exists():
                full_name = f"{first_name} {middle_name} {last_name}".replace(
                    "  ", " "
                ).strip()
                raise serializers.ValidationError(
                    f"{full_name} is already enrolled in this course.",
                    code="name_clash",
                )

        return attrs

    def create(self, validated_data):

        first_name = validated_data["first_name"]
        middle_name = validated_data.get("middle_name", "")
        last_name = validated_data["last_name"]
        email = validated_data.get("email")
        course = self.context.get("course")

        if not course:
            raise serializers.ValidationError("Course context is required.")

        with transaction.atomic():
            from .services import find_account_by_email

            # H-99: only an address the CALLER supplied can name an existing
            # account. With no address the student is always new: the
            # placeholder generated below is never looked up to attach.
            student = find_account_by_email(email) if email else None

            if student:
                # Check if already enrolled
                if StudentCourse.objects.filter(
                    student=student, course=course
                ).exists():
                    raise serializers.ValidationError(
                        "A student with this email is already enrolled in this course."
                    )

                # This path attaches an EXISTING account, so it needs the
                # same gate as single-add and bulk import. It is reachable
                # with a caller-supplied email, so without this a teacher
                # could pull another school's student in through the
                # "direct add" form even after the other two routes were
                # closed.
                # Imported here, not at module scope: services.roster_import
                # imports this module for DirectAddStudentSerializer, so a
                # top-level import the other way is a genuine cycle.
                from .services import (
                    EnrollmentError,
                    apply_typed_name,
                    check_existing_account_may_join,
                )

                try:
                    check_existing_account_may_join(student, course)
                    # H-247: one email, one student, one name. After the
                    # gate, so the refusal only speaks of a student this
                    # teacher may add; an account with no name takes the
                    # typed one (H-148's rule, as on the single add).
                    name_fields = apply_typed_name(
                        student,
                        first_name=first_name,
                        middle_name=middle_name,
                        last_name=last_name,
                    )
                except EnrollmentError as exc:
                    raise serializers.ValidationError(str(exc)) from exc
                if name_fields:
                    student.save(update_fields=name_fields)

                StudentCourse.objects.create(
                    student=student,
                    course=course,
                    enrollment_status=EnrollmentStatusType.ENROLLED,
                    auto_added=True,
                )
            else:
                fields = {
                    "first_name": first_name,
                    "middle_name": middle_name,
                    "last_name": last_name,
                    "profile_image": validated_data.get("profile_image"),
                    "user_type": UserTypes.STUDENT,
                    "school": course.teacher.school,
                    "is_active": True,
                }
                if email:
                    student = CustomUser.objects.create(email=email, **fields)
                else:
                    student = _create_placeholder_student(**fields)
                # No password, rather than a shared literal. Every student
                # created this way used to get the SAME known password, on
                # an active account whose address followed a guessable
                # pattern (first.last<0-9999>@student.local) - so anyone
                # who learned the literal could sign in as any of them.
                # These are teacher-managed roster entries that are never
                # meant to be signed into directly; a student who later
                # needs real access goes through the invitation flow, which
                # sets a password of their own.
                student.set_unusable_password()
                student.save()

                StudentCourse.objects.create(
                    student=student,
                    course=course,
                    enrollment_status=EnrollmentStatusType.ENROLLED,
                    auto_added=True,
                )

        return student


class StudentRegistrationCompletionSerializer(serializers.Serializer):
    """Serializer for completing student registration."""

    first_name = serializers.CharField(
        max_length=150,
        validators=[MinLengthValidator(2)],
    )
    middle_name = serializers.CharField(max_length=150, default="")
    last_name = serializers.CharField(
        max_length=150,
        validators=[MinLengthValidator(2)],
    )
    password = serializers.CharField(
        write_only=True,
        min_length=8,
        validators=[MinLengthValidator(8)],
    )
    token = serializers.CharField(write_only=True)
    profile_image = ProfileImageField(
        required=False,
        allow_null=True,
        validators=[validate_image_format],
    )


class ExpiredTokenSerializer(serializers.Serializer):
    """Serializer for handling expired tokens."""

    token = serializers.CharField(required=True)


logger = logging.getLogger(__name__)


class SchoolSerializer(serializers.ModelSerializer):
    class Meta:
        model = School
        fields = [
            "id",
            "name",
            "address",
            "phone",
            "website",
            "is_active",
            "created_at",
        ]

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("School name cannot be empty.")
        return value

    def create(self, validated_data):
        # DRF's BooleanField treats a missing field in HTML/multipart form
        # data as an explicit False on non-partial requests, which would
        # silently override the model's default=True whenever a caller
        # creates a school without passing is_active. New schools should
        # always start active — archiving only ever happens via destroy()
        # or an explicit PATCH.
        validated_data.pop("is_active", None)
        return super().create(validated_data)


def _generate_school_admin_password(user):
    """A random password meeting AUTH_PASSWORD_VALIDATORS, never logged.

    Same approach as billing/license_service.py's
    _generate_teacher_password - kept as a separate copy rather than a
    shared import since the two invite flows (license teacher, school
    admin) live in different apps with no existing dependency between
    them.
    """
    from django.utils.crypto import get_random_string

    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*"
    for _ in range(10):
        candidate = get_random_string(20, allowed_chars=alphabet)
        try:
            validate_password(candidate, user=user)
        except Exception:
            continue  # nosec B112  # the next candidate is tried
        return candidate
    # Astronomically unlikely with a 20-char/66-symbol alphabet, but never
    # fall through to a weaker password.
    raise RuntimeError("Failed to generate a password passing validation.")


def _send_school_admin_invitation_email(user, school, generated_password=None):
    """Queue the invitation email for a newly created school admin.

    generated_password is set for the current creation path
    (SchoolWithAdminSerializer.create()): the admin is active immediately
    with a temporary password and the email links straight to /login.

    generated_password is left None for resend_school_admin_invitation(),
    which still serves admin rows created before this change under the old
    is_active=False/activation_token lifecycle - those still complete via
    /auth/register/school-admin, so that email keeps linking there with the
    (freshly reissued) activation token instead of a password.
    """
    frontend_domain = settings.SCHOOL_ADMIN_FRONTEND_DOMAIN

    if generated_password is not None:
        activation_url = f"https://{frontend_domain}/login"
        merge_data = {
            "title": f"You've been added as the admin for {school.name}",
            "name": user.get_full_name() or user.first_name,
            "top_content": (
                f"You have been set up as the school administrator for {school.name} on Grade A+.<br><br>"
                "Your account is ready - log in below with your email and the "
                f"temporary password: {generated_password}"
            ),
            "bottom_content": "",
            "activation_url": activation_url,
            "current_year": timezone.now().year,
            "support_email": settings.SUPPORT_EMAIL,
        }
    else:
        activation_url = (
            f"https://{frontend_domain}/register/school-admin"
            # H-291: encoded, or a "+" in the address reads back as a space.
            f"?email={quote(user.email, safe='@')}"
            f"&token={quote(str(user.activation_token), safe='')}"
        )
        merge_data = {
            "title": f"You've been added as the admin for {school.name}",
            "name": user.get_full_name() or user.first_name,
            "top_content": (
                f"You have been set up as the school administrator for {school.name} on Grade A+.<br><br>"
                "Complete your registration to set up your password and start managing your school."
            ),
            "bottom_content": "This invitation link expires in 7 days.",
            "activation_url": activation_url,
            "current_year": timezone.now().year,
            "support_email": settings.SUPPORT_EMAIL,
        }

    user_email = user.email
    user_id = user.id
    school_id = school.id

    def _dispatch():
        try:
            send_email_task.delay(
                subject=f"You've been added as the admin for {school.name}",
                message="",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user_email],
                html_message=None,
                template_id="ynrw7gy0ye2l2k8e",
                merge_data=merge_data,
            )
        except Exception:
            logger.exception(
                "Failed to queue school admin invitation email to user %s for school %s.",
                user_id,
                school_id,
            )

    transaction.on_commit(_dispatch)


def resend_school_admin_invitation(user):
    """Issue a fresh 7-day invitation token and re-send the school-admin
    invite email for a still-pending admin.

    `SchoolWithAdminSerializer.create()` no longer produces is_active=False
    admins - new admins are active immediately with a temporary password
    (see its own comment). This function now only serves admin rows still
    pending from before that change, so they can still be reached with a
    working invite, rather than being routed through the generic
    self-registration activation flow, which has no password step and
    would silently overwrite this same `activation_token` field with one
    that leads nowhere useful (H-42).
    """
    if not user.school:
        logger.error(
            "Cannot resend school admin invitation for user %s: no school attached.",
            user.id,
        )
        return

    user.activation_token = secrets.token_urlsafe(32)
    user.activation_expires = timezone.now() + timezone.timedelta(days=7)
    user.save(update_fields=["activation_token", "activation_expires"])
    _send_school_admin_invitation_email(user, user.school)


class SchoolWithAdminSerializer(serializers.Serializer):
    # School Fields
    school_name = serializers.CharField(max_length=255)
    school_address = serializers.CharField(required=False, allow_blank=True)
    school_phone = serializers.CharField(required=False, allow_blank=True)
    school_website = serializers.URLField(required=False, allow_blank=True)

    # Admin Fields
    admin_email = serializers.EmailField()
    admin_first_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)]
    )
    admin_last_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)]
    )
    admin_middle_name = serializers.CharField(
        max_length=150, required=False, allow_blank=True
    )

    admin_profile_image = ProfileImageField(
        required=False,
        allow_null=True,
        validators=[validate_image_format],
    )

    def validate_admin_email(self, value):
        from users.utils import is_business_email, is_exempt_email_domain

        value = value.lower().strip()

        # School admins are onboarded here by a superadmin, not self-registering,
        # so the beta whitelist/waitlist gate doesn't apply. We do still enforce
        # the same business-email requirement as the plain /schools/admin path.
        if not is_exempt_email_domain(value) and not is_business_email(value):
            raise serializers.ValidationError(
                "Personal emails are not allowed for school admin accounts. "
                "Please use a business email address."
            )

        return value

    def validate(self, attrs):
        # Ensure school name is unique (case-insensitive)
        school_name = attrs.get("school_name")
        if school_name and School.objects.filter(name__iexact=school_name).exists():
            raise serializers.ValidationError("A school with this name already exists.")

        # Ensure admin email is not already used by any user
        if CustomUser.objects.filter(email__iexact=attrs.get("admin_email")).exists():
            raise serializers.ValidationError(
                "A user with this email address already exists."
            )

        return attrs

    def create(self, validated_data):
        try:
            with transaction.atomic():
                # 1. Create School
                school = School.objects.create(
                    name=validated_data["school_name"],
                    address=validated_data.get("school_address", ""),
                    phone=validated_data.get("school_phone", ""),
                    website=validated_data.get("school_website", ""),
                )

                # 2. Create Admin User, active immediately with a temporary
                # password - they log straight in instead of clicking an
                # activation link first (same pattern as a license-invited
                # teacher; see billing/license_service.py).
                admin_data = {
                    "email": validated_data["admin_email"],
                    "first_name": validated_data["admin_first_name"],
                    "last_name": validated_data["admin_last_name"],
                    "middle_name": validated_data.get("admin_middle_name", ""),
                    "profile_image": validated_data.get("admin_profile_image"),
                    "user_type": UserTypes.SCHOOL_ADMIN,
                    "school": school,
                    "is_active": True,
                    # Unlike the license-teacher path (which leaves this
                    # unset - its generic /auth/verify completion doesn't
                    # gate on is_active), leaving this None here would let
                    # POST /auth/otp (VERIFY_EMAIL) reach this now-active
                    # admin and resend a dead activation-token link via
                    # resend_school_admin_invitation() - that link's own
                    # completion endpoint (/auth/register/school-admin)
                    # filters on is_active=False, which this admin no
                    # longer satisfies. Marking the email verified here
                    # (a superadmin just handed them working credentials
                    # directly, the same trust level as a self-verified
                    # link) makes /auth/otp short-circuit to "already
                    # verified, please login" instead.
                    "email_verified_at": timezone.now(),
                }

                try:
                    # Set license context so the post_save signal skips trial activation
                    set_license_invitation_context(True)
                    user = CustomUser.objects.create_user(**admin_data)
                    # Generate a real password so the admin can log in (and
                    # so the forced-change flow below has something to
                    # force them off of), instead of set_unusable_password()
                    # leaving them with no way to ever authenticate.
                    generated_password = _generate_school_admin_password(user)
                    user.set_password(generated_password)
                    user.must_change_password = True
                    user.save(update_fields=["password", "must_change_password"])
                finally:
                    clear_license_invitation_context()

                # 3. Send the invitation email only after the transaction commits,
                # so a rollback can never leave a queued email referencing a
                # school/admin that doesn't exist.
                _send_school_admin_invitation_email(user, school, generated_password)

                return {
                    "school": school,
                    "admin": user,
                }
        except IntegrityError as e:
            raise serializers.ValidationError(
                "A school or user with these details already exists."
            ) from e


class SchoolWithAdminResponseSerializer(serializers.Serializer):
    """Serializer for returning School and Admin after creation."""

    school = SchoolSerializer()
    admin = CustomUserSerializer()
    message = serializers.CharField(
        default="School and admin created successfully", read_only=True
    )


class SchoolAdminRegistrationCompletionSerializer(serializers.Serializer):
    """Serializer for a school admin completing registration via invite link."""

    email = serializers.EmailField(required=True)
    token = serializers.CharField(required=True, write_only=True)
    password = serializers.CharField(
        write_only=True, required=True, validators=[validate_password]
    )


class SchoolAdminSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    email = serializers.EmailField()
    school = serializers.CharField()
    teachers = serializers.IntegerField()
    students = serializers.IntegerField()
    tokens_used = serializers.IntegerField()
    sessions = serializers.IntegerField()


class SchoolSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    school_name = serializers.CharField()
    address = serializers.CharField(required=False, allow_null=True)
    phone = serializers.CharField(required=False, allow_null=True)
    website = serializers.URLField(required=False, allow_null=True)
    admin_id = serializers.UUIDField(required=False, allow_null=True)
    admin_name = serializers.CharField(required=False, allow_null=True)
    admin_email = serializers.EmailField(required=False, allow_null=True)
    teachers = serializers.IntegerField()
    students = serializers.IntegerField()
    tokens_used = serializers.IntegerField()
    sessions = serializers.IntegerField()
    is_active = serializers.BooleanField()


class SessionTeacherSerializer(serializers.Serializer):
    teacher_id = serializers.UUIDField()
    teacher_name = serializers.CharField()
    assignments = serializers.IntegerField()
    students = serializers.IntegerField()
    tokens = serializers.IntegerField()


class SessionBreakdownSerializer(serializers.Serializer):
    session_id = serializers.UUIDField()
    session_name = serializers.CharField()
    owner_type = serializers.CharField(
        help_text="INDIVIDUAL (one teacher) or SCHOOL (shared, may have multiple contributing teachers)."
    )
    assignments = serializers.IntegerField(help_text="Sum of teachers[].assignments.")
    students = serializers.IntegerField(help_text="Sum of teachers[].students.")
    tokens = serializers.IntegerField(help_text="Sum of teachers[].tokens.")
    teachers = SessionTeacherSerializer(
        many=True,
        help_text="Per-teacher breakdown within this session. Empty for a "
        "SCHOOL session with no courses yet.",
    )


class SchoolDetailSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    school_name = serializers.CharField()
    address = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    phone = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    website = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    admin_id = serializers.UUIDField(required=False, allow_null=True)
    admin_name = serializers.CharField(required=False, allow_null=True)
    admin_email = serializers.EmailField(required=False, allow_null=True)
    teachers = serializers.IntegerField()
    students = serializers.IntegerField()
    tokens_used = serializers.IntegerField()
    tokens_unattributed = serializers.IntegerField(
        help_text=(
            "Portion of tokens_used that couldn't be tied to any session "
            "(no course context — e.g. school-admin actions, custom AI "
            "chat, pre-Assignment extraction). "
            "sum(session_breakdown[].tokens) + tokens_unattributed == "
            "tokens_used."
        )
    )
    sessions = serializers.IntegerField()
    courses = serializers.IntegerField(required=False)
    is_active = serializers.BooleanField()
    session_breakdown = SessionBreakdownSerializer(many=True, required=False)


class TeacherSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    email = serializers.EmailField()
    school = serializers.CharField()
    students = serializers.IntegerField()
    assignments = serializers.IntegerField()
    tokens_used = serializers.IntegerField(
        help_text=(
            "Without session_id: the teacher's full personal token total "
            "(every AI feature they've used). With session_id: scoped to "
            "that session's courses, same as assignments/students."
        )
    )
    tokens_used_outside_session = serializers.IntegerField(
        help_text=(
            "The rest of the teacher's token total not counted in "
            "tokens_used — other sessions, or usage with no course context "
            "at all (custom AI chat, pre-Assignment extraction). Always 0 "
            "when no session_id filter is applied. tokens_used + "
            "tokens_used_outside_session == the teacher's full personal "
            "total."
        )
    )


class MonthlyTokenUsageSerializer(serializers.Serializer):
    month = serializers.CharField()
    tokens = serializers.IntegerField()


class BulkAddStudentSerializer(serializers.Serializer):
    """Serializer for bulk adding students via CSV or Excel paste."""

    file = serializers.FileField(required=False)
    raw_data = serializers.CharField(required=False, allow_blank=True)

    # "Neither a file nor text" is ROSTER_NO_INPUT, coded by the view (Epic A
    # S7d, catalogue D1), no longer a field error here.
