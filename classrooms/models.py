import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, UniqueConstraint, UUIDField
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from lessons.models import GradeLevel


# Create your models here.
class School(models.Model):
    id = UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255, unique=True, db_index=True)
    address = models.TextField(blank=True, null=True)
    phone = models.CharField(max_length=20, blank=True, null=True)
    website = models.URLField(max_length=500, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class SessionOwnerType(models.TextChoices):
    INDIVIDUAL = "INDIVIDUAL", _("Individual Teacher")
    SCHOOL = "SCHOOL", _("School")


class Session(models.Model):
    """Represents an Academic period (semester, year, quarter)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, db_index=True)
    created_at = models.DateField(auto_now_add=True)

    owner_type = models.CharField(
        max_length=20,
        choices=SessionOwnerType.choices,
        default=SessionOwnerType.INDIVIDUAL,
        db_index=True,
        help_text=(
            "INDIVIDUAL = owned by a single teacher (no school). SCHOOL = "
            "created by a school admin and shared read-only with every "
            "teacher under that school."
        ),
    )

    teacher = models.ForeignKey(
        "users.CustomUser",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="sessions",
        help_text="Set only when owner_type=INDIVIDUAL.",
    )

    school = models.ForeignKey(
        "classrooms.School",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="sessions",
        help_text="Set only when owner_type=SCHOOL.",
    )

    # H-278: THE active session of its school (SCHOOL) or of its teacher
    # (INDIVIDUAL). At most one per scope, enforced below; none is fine.
    is_active = models.BooleanField(default=False, db_default=False)

    created_by = models.ForeignKey(
        "users.CustomUser",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=(
            "Audit trail of who actually created this session — the "
            "teacher for INDIVIDUAL sessions, or the school admin for "
            "SCHOOL sessions. Kept separate from `teacher` so a SCHOOL "
            "session's `teacher` field can stay null while still "
            "recording who made it."
        ),
    )

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            UniqueConstraint(
                fields=["name", "teacher"],
                condition=models.Q(owner_type="INDIVIDUAL"),
                name="unique_session_name_per_teacher",
            ),
            UniqueConstraint(
                fields=["name", "school"],
                condition=models.Q(owner_type="SCHOOL"),
                name="unique_session_name_per_school",
            ),
            UniqueConstraint(
                fields=["school"],
                condition=models.Q(owner_type="SCHOOL", is_active=True),
                name="one_active_session_per_school",
            ),
            UniqueConstraint(
                fields=["teacher"],
                condition=models.Q(owner_type="INDIVIDUAL", is_active=True),
                name="one_active_session_per_teacher",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):

        if self.owner_type == SessionOwnerType.INDIVIDUAL:
            if not self.teacher_id:
                raise ValidationError("INDIVIDUAL sessions must have a teacher.")
            if self.school_id:
                raise ValidationError("INDIVIDUAL sessions must not have a school.")
        elif self.owner_type == SessionOwnerType.SCHOOL:
            if not self.school_id:
                raise ValidationError("SCHOOL sessions must have a school.")
            if self.teacher_id:
                raise ValidationError("SCHOOL sessions must not have a teacher.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class Course(models.Model):
    """Represents different groups/periods within a classroom"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, db_index=True)
    teacher = models.ForeignKey(
        "users.CustomUser",
        on_delete=models.CASCADE,
        related_name="courses",
        blank=True,
        null=True,
    )
    session = models.ForeignKey(
        Session,
        on_delete=models.CASCADE,
        related_name="courses",
        blank=True,
        null=True,
    )
    description = models.TextField(blank=True, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    # Epic E2 (Q2): whether published work past its due date that a student
    # never handed in counts as 0. On by default for every course, new and
    # existing (owner 2026-11-19, option 1); a teacher can switch it off.
    # Read only while GRADE_CATEGORIES_ENABLED is on.
    missing_counts_as_zero = models.BooleanField(default=True, db_default=True)
    # Owner 2026-12-13: the teacher's own SUBJECT tag, added to every new
    # assignment in the course (tags.services.add_course_subject). Deleting
    # the tag empties this; merging it moves this to the kept tag.
    subject_tag = models.ForeignKey(
        "tags.Tag",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subject_courses",
    )
    # Owner 2026-12-13: the level the AI writes new assignments for. Null
    # when not set, never "".
    grade_level = models.CharField(
        max_length=16, choices=GradeLevel.choices, null=True, blank=True
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            UniqueConstraint(
                fields=["name", "teacher", "session"],
                name="unique_section_name_per_session",
            ),
        ]

    def __str__(self):
        # E2E F2: a legacy course may have no session (new ones need one,
        # H-295); it is then its name alone. The formatter prompt reads this.
        if self.session_id is None:
            return self.name
        return f"{self.session.name} - {self.name}"


class Topic(models.Model):
    """DORMANT (remove course Topics, owner 2026-12-16; plan
    docs/evidence/remove-topics/PLAN.md §3). No route, serializer, task or
    report reads or writes it now. It stays in the model state for one
    release so that deleting a course still deletes its old topic rows (the
    table's foreign key to the course would refuse the delete otherwise),
    and the contract step (push 2) deletes the model and drops the table.
    Do not use it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, db_index=True)
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="topics",
        blank=True,
        null=True,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            UniqueConstraint(
                fields=["name", "course"],
                name="unique_topic_name_per_course",
            ),
        ]

    def __str__(self):
        return f"{self.course.name} - {self.name}"


class CourseCategory(models.Model):
    """A named, weighted grade category of one course (Epic E2, FR-E-03;
    03a §2.8, the repair of H-6).

    `course` is required by every code path; the column stays nullable
    because a NOT NULL column without a database default would break a
    code-only rollback (H-56). The rows that existed before E2 belonged to
    no course and were deleted by classrooms 0019 (Q7). The weights of a
    course add up to 100 (or it has none): a multi-row rule, kept by
    `classrooms.grade_categories.set_course_categories` under a lock on the
    course row.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, db_index=True)
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="grade_categories",
        null=True,
        blank=True,
    )
    weight_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        db_default=Decimal("0.00"),
    )
    position = models.IntegerField(default=0, db_default=0)
    created_at = models.DateTimeField(default=timezone.now, db_default=Now())

    class Meta:
        ordering = ["position", "name"]
        constraints = [
            UniqueConstraint(
                fields=["course", "name"], name="unique_category_name_per_course"
            ),
            models.CheckConstraint(
                condition=Q(weight_percent__gte=0) & Q(weight_percent__lte=100),
                name="category_weight_percent_0_100",
            ),
        ]

    def __str__(self):
        return self.name


class CategoryTemplateOwner(models.TextChoices):
    TEACHER = "TEACHER", _("Teacher")
    SCHOOL = "SCHOOL", _("School")


class CategoryTemplate(models.Model):
    """A named set of category weights that seeds a new course (Epic E2,
    FR-E-03; 03a §2.7). A teacher's own, or a school's (made by its school
    admin, Q5). `items` is `[{"name": ..., "weight_percent": "50.00"}]`,
    adding up to 100; it is copied into CourseCategory rows when a course is
    made from it and never queried by item."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    owner_type = models.CharField(
        max_length=16, choices=CategoryTemplateOwner.choices, db_index=True
    )
    teacher = models.ForeignKey(
        "users.CustomUser",
        on_delete=models.CASCADE,
        related_name="category_templates",
        null=True,
        blank=True,
    )
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name="category_templates",
        null=True,
        blank=True,
    )
    items = models.JSONField()
    created_by_id = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            UniqueConstraint(
                fields=["teacher", "name"],
                condition=Q(owner_type="TEACHER"),
                name="unique_teacher_category_template_name",
            ),
            UniqueConstraint(
                fields=["school", "name"],
                condition=Q(owner_type="SCHOOL"),
                name="unique_school_category_template_name",
            ),
            models.CheckConstraint(
                condition=(
                    Q(owner_type="TEACHER", teacher__isnull=False, school__isnull=True)
                    | Q(owner_type="SCHOOL", school__isnull=False, teacher__isnull=True)
                ),
                name="category_template_one_owner",
            ),
        ]

    def __str__(self):
        return self.name


class EnrollmentStatusType(models.TextChoices):
    ENROLLED = "ENROLLED", _("Enrolled")
    WITHDRAWN = "WITHDRAWN", _("Withdrawn")
    COMPLETED = "COMPLETED", _("Completed")
    PENDING = "PENDING", _("Pending")


#: The enrollment states that entitle a student to READ a course's content
#: (its assignments and their PDFs).
#:
#: Derived from the rules the rest of the codebase already applies, not
#: invented here:
#:   * ENROLLED   - the only state that receives the "new assignment posted"
#:                  notification and the due-date reminder
#:                  (assignments/tasks.py), so it is the state the product
#:                  already treats as "in the class".
#:   * COMPLETED  - finished the course; must keep their own history, and
#:                  dashboard/views.py already groups it with ENROLLED as
#:                  `active_enrollment_statuses`.
#:   * PENDING    - invited but has not finished registering. Never notified
#:                  about anything, and users/views.py promotes the row to
#:                  ENROLLED the moment registration completes.
#:   * WITHDRAWN  - deliberately removed from the course.
#:
#: Deliberately NOT expressed as `StudentCourseQuerySet.active()`, which
#: excludes only WITHDRAWN and is used by seven dashboard aggregates whose
#: reported numbers would silently change if it were narrowed. This is a
#: read-authorization rule; that one is a reporting rule.
#:
#: THE SINGLE SOURCE OF TRUTH for what a student may read. Before this was
#: unified, four endpoints disagreed about the same question (the fourth,
#: course topics, was removed on 2026-12-16):
#:   * assignments   - ENROLLED + COMPLETED
#:   * courses       - anything except WITHDRAWN (so PENDING too)
#:   * sessions      - ENROLLED only (so a COMPLETED student could open an
#:                     assignment but not see the session holding it)
#:   * topics        - NO status filter at all, so a WITHDRAWN student kept
#:                     reading the topic list of a course they were removed
#:                     from
#: Every student-facing read of course content now filters on this tuple.
#: Adding a status here widens access in all four places at once, which is
#: the point: the rule should not be re-decided per endpoint.
#:
#: Teacher-facing *reporting* (dashboard aggregates, "my students") is a
#: separate question and deliberately still excludes only WITHDRAWN - a
#: teacher counting their roster should see a pending invitee.
COURSE_ACCESS_ENROLLMENT_STATUSES = (
    EnrollmentStatusType.ENROLLED,
    EnrollmentStatusType.COMPLETED,
)


def teacher_course_access_q(user, prefix=""):
    """Q for the courses `user` (a teacher) may currently reach (H-38).

    `course.teacher == user` is permanent, so on its own it outlives the
    teacher's membership of the school whose session the course sits in. A
    course in a SCHOOL session is reachable only while the teacher still
    belongs to that school; one in an INDIVIDUAL session (or with no
    session) is theirs regardless.

    `prefix` reaches the course from another model, e.g. "course__" or
    "enrollments__course__". Build it into ONE filter() call so multi-valued
    relations match against the same related row.
    """
    own = Q(**{f"{prefix}teacher": user})
    reachable = Q(**{f"{prefix}session__isnull": True}) | Q(
        **{f"{prefix}session__owner_type": SessionOwnerType.INDIVIDUAL}
    )
    if user.school_id:
        reachable |= Q(
            **{
                f"{prefix}session__owner_type": SessionOwnerType.SCHOOL,
                f"{prefix}session__school_id": user.school_id,
            }
        )
    return own & reachable


def teacher_can_reach_course(user, course):
    """Object-level twin of `teacher_course_access_q` (H-38).

    For code that already holds a Course and asks "may this teacher act on
    it?". Must stay in step with the Q version; the two are tested against
    each other.
    """
    if course is None or user is None or course.teacher_id != user.id:
        return False
    session = course.session
    if session is None or session.owner_type == SessionOwnerType.INDIVIDUAL:
        return True
    return bool(user.school_id) and session.school_id == user.school_id


def reachable_courses(user):
    """Every Course `user` (a teacher) may currently act on."""
    return Course.objects.filter(teacher_course_access_q(user))


def teacher_sessions(user):
    """The Sessions `user` (a teacher) may read.

    A school-managed teacher (under a license) reads their school's SCHOOL
    sessions; any other teacher reads their own INDIVIDUAL sessions. Keyed
    off is_under_license() rather than school_id, so a teacher removed from a
    license (or whose license lapsed) still reaches their own individual
    sessions. A SCHOOL session has no teacher, so `teacher=user` never finds
    one. Narrower than teacher_course_access_q: which courses inside the
    session are the teacher's is still that rule's question.
    """
    if user.is_under_license():
        return Session.objects.filter(
            owner_type=SessionOwnerType.SCHOOL, school=user.school
        )
    return Session.objects.filter(owner_type=SessionOwnerType.INDIVIDUAL, teacher=user)


def grade_basis_enrollments(enrollments, *, session_id=None):
    """The enrolments every number of a my-students row is built from (H-234,
    the user's rule of 2026-10-14): the grade, at_risk and the three counts.
    `enrollments` are already this teacher's reachable ones, in memory;
    WITHDRAWN ones are dropped (H-230), and `session_id` (the id's canonical
    text, str(uuid.UUID(...)), or None) keeps only that session's courses.
    There is deliberately no course argument: the course filter only
    narrows which students appear, never their numbers.
    """
    basis = [
        enrollment
        for enrollment in enrollments
        if enrollment.enrollment_status != EnrollmentStatusType.WITHDRAWN
    ]
    if session_id is not None:
        basis = [e for e in basis if str(e.course.session_id) == session_id]
    # With no session: the whole history (every reachable course not
    # withdrawn from), the user's choice (option 1).
    return basis


# H-196: the one definition of the order enrolments are listed in (a course's
# roster, a student's courses): the order they were made in, oldest first, with
# the id as the tie-break so two rows made at the same instant still have a
# fixed place. Before this the lists had no order and followed whatever the
# database's query plan returned. To change the order, change it here.
ENROLLMENT_LIST_ORDER = ("created_at", "id")


def enrollment_list_key(enrollment):
    """The same order as ENROLLMENT_LIST_ORDER, for rows already in memory."""
    return (enrollment.created_at, enrollment.id)


class StudentCourseQuerySet(models.QuerySet):
    def active(self):
        return self.exclude(enrollment_status=EnrollmentStatusType.WITHDRAWN)

    def in_list_order(self):
        return self.order_by(*ENROLLMENT_LIST_ORDER)


class StudentCourse(models.Model):
    """Manages student enrollment in sections"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    student = models.ForeignKey(
        "users.CustomUser", on_delete=models.CASCADE, related_name="enrollments"
    )
    course = models.ForeignKey(
        Course, on_delete=models.CASCADE, related_name="enrollments"
    )
    auto_added = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    enrollment_status = models.CharField(
        max_length=20,
        choices=EnrollmentStatusType.choices,
        default=EnrollmentStatusType.PENDING,
        db_index=True,
    )
    withdrawal_date = models.DateTimeField(null=True, blank=True)

    final_grade = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True
    )

    ai_summary = models.TextField(
        null=True,
        blank=True,
        help_text="AI-generated personalised summary of the student's performance in this course.",
    )
    ai_summary_generated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of the last AI summary generation.",
    )

    objects = StudentCourseQuerySet.as_manager()
    all_objects = models.Manager()

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["student", "course"],
                name="unique_student_section_per_classroom",
            )
        ]

    def withdrawn(self, when=None):
        if self.enrollment_status == EnrollmentStatusType.WITHDRAWN:
            return
        when = when or timezone.now()
        self.enrollment_status = EnrollmentStatusType.WITHDRAWN
        self.withdrawal_date = when
        self.save(update_fields=["enrollment_status", "withdrawal_date"])

    def reactivate(self):
        self.enrollment_status = EnrollmentStatusType.ENROLLED
        self.withdrawal_date = None
        self.save(update_fields=["enrollment_status", "withdrawal_date"])

    @staticmethod
    def _normalize_name_part(value):
        return (value or "").strip()

    @classmethod
    def find_name_conflicts(
        cls,
        *,
        course,
        first_name,
        last_name,
        middle_name="",
        exclude_pk=None,
        exclude_student_id=None,
    ):
        first_name = cls._normalize_name_part(first_name)
        last_name = cls._normalize_name_part(last_name)
        middle_name = cls._normalize_name_part(middle_name)

        if not course or not first_name or not last_name:
            return cls.objects.none()

        conflicts = cls.objects.filter(
            course=course,
            student__first_name__iexact=first_name,
            student__last_name__iexact=last_name,
            student__middle_name__iexact=middle_name,
        )

        if exclude_pk:
            conflicts = conflicts.exclude(pk=exclude_pk)

        if exclude_student_id:
            conflicts = conflicts.exclude(student_id=exclude_student_id)

        return conflicts

    def clean(self):
        if not self.student_id or not self.course_id:
            return

        from django.core.exceptions import ValidationError

        student = self.student
        first_name = self._normalize_name_part(student.first_name)
        last_name = self._normalize_name_part(student.last_name)
        middle_name = self._normalize_name_part(getattr(student, "middle_name", ""))

        existing_enrollments = self.find_name_conflicts(
            course=self.course,
            first_name=first_name,
            last_name=last_name,
            middle_name=middle_name,
            exclude_pk=self.pk,
            exclude_student_id=self.student_id,
        )

        if existing_enrollments.exists():
            full_name = f"{first_name} {middle_name} {last_name}".replace(
                "  ", " "
            ).strip()
            # H-296: owner-approved text; roster import recognizes the
            # refusal by its code, not by the words.
            raise ValidationError(
                f"{full_name} is already enrolled in this course.",
                code="name_clash",
            )

    # Fields whose value cannot change what the name-conflict rule, the FK
    # existence checks or the unique constraint see. A write that touches only
    # these is validated field by field; anything else gets full_clean().
    HOT_PATH_FIELDS = frozenset(
        {"final_grade", "ai_summary", "ai_summary_generated_at"}
    )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields and set(update_fields) <= self.HOT_PATH_FIELDS:
            # H-5. The grading signal writes final_grade inside a
            # select_for_update() row lock. Full validation there costs six
            # queries (FK existence, the student and course loads, the name
            # lookup, the unique lookup) for a rule that depends on none of
            # these fields. The written fields are still validated.
            self.clean_fields(
                exclude=[
                    f.name for f in self._meta.fields if f.name not in update_fields
                ]
            )
        else:
            self.full_clean()
        super().save(*args, **kwargs)


class GoLiveRun(models.Model):
    """Run-once marker for a one-time job (Epic E2 automatic go-live, owner
    2026-11-19). One row per job `name` (unique). A run claims the row with a
    conditional UPDATE that sets `claim_token` and a short lease in
    `claimed_until`, renewing it as it goes; `completed_at` set means the job
    never runs again by itself. A crashed run's lease lapses, so the next run
    takes over (the job itself is idempotent). See
    classrooms/missing_work_go_live.py."""

    name = models.CharField(max_length=64, unique=True)
    claim_token = models.CharField(max_length=64, blank=True, default="")
    claimed_until = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    courses_checked = models.PositiveIntegerField(default=0)
    grades_changed = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        state = "done" if self.completed_at else "pending"
        return f"{self.name} ({state})"
