import uuid
from decimal import Decimal

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Q
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from users.models import CustomUser

# Create your models here.


class AssignmentTypes(models.TextChoices):
    OBJECTIVE = "OBJECTIVE", _("OBJECTIVE")
    ESSAY = "ESSAY", _("ESSAY")
    SHORT_ANSWER = "SHORT-ANSWER", _("SHORT ANSWER")
    HYBRID = "HYBRID", _("HYBRID")


class AssignmentStatus(models.TextChoices):
    DRAFT = "DRAFT", _("DRAFT")
    PUBLISHED = "PUBLISHED", _("PUBLISHED")
    UNPUBLISHED = "UNPUBLISHED", _("UNPUBLISHED")


# The one definition of "published" and of "work a student can fairly be
# expected to have submitted by now", in Python and as a query (H-237).
# DRAFT and UNPUBLISHED work was never, or is no longer, shown to students;
# published work that is not yet due is not missing. Every at-risk figure,
# and every count that follows the published rule, reads these.


def is_expected(status, due_date, now=None):
    """The rule on an assignment's two fields, for code that holds them as
    values (`.values()` rows) rather than as an Assignment."""
    now = now or timezone.now()
    return status == AssignmentStatus.PUBLISHED and (
        due_date is None or due_date <= now
    )


def is_published(assignment):
    return assignment.status == AssignmentStatus.PUBLISHED


def is_expected_by_now(assignment, now=None):
    return is_expected(assignment.status, assignment.due_date, now)


def published_q(prefix=""):
    """`prefix` reaches the assignment through a relation, for example
    "student__submissions__assignment__"."""
    return Q(**{f"{prefix}status": AssignmentStatus.PUBLISHED})


def expected_q(prefix="", now=None):
    now = now or timezone.now()
    return published_q(prefix) & (
        Q(**{f"{prefix}due_date__isnull": True}) | Q(**{f"{prefix}due_date__lte": now})
    )


class Assignment(models.Model):

    # REQUIRED FIELD NEEDED TO CREATE MODEL
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    course = models.ForeignKey(
        "classrooms.Course", on_delete=models.CASCADE, related_name="assignments"
    )

    # H-297: SET_NULL, not CASCADE. Removing a topic unfiles its
    # assignments; it must never delete them (or their submissions).
    topic = models.ForeignKey(
        "classrooms.Topic",
        on_delete=models.SET_NULL,
        related_name="assignments",
        null=True,
        blank=True,
    )

    # Epic E2 (FR-E-03/05): the course grade category this counts toward,
    # and how much it counts inside that category relative to the others
    # (a final with 2 counts twice a midterm with 1, points being equal).
    category = models.ForeignKey(
        "classrooms.CourseCategory",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assignments",
    )
    relative_weight = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("1.00"),
        db_default=Decimal("1.00"),
    )
    title = models.CharField(max_length=255, null=True, blank=True, db_index=True)
    raw_input = models.TextField(null=True, blank=True)
    raw_input_hash = models.CharField(max_length=64, editable=False, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    # Bumped on every save. Read by assignments/pdf_cache.py, which builds
    # its cache key from this timestamp: an edit changes the key, so the
    # next download is a natural miss and the stale entry simply ages out
    # under its TTL - there is no invalidation hook to keep in sync with
    # future write paths.
    updated_at = models.DateTimeField(auto_now=True, db_default=Now())

    # AI GENERATED FIELDS
    instructions = models.TextField(null=True, blank=True, default="")
    total_points = models.IntegerField(null=True, blank=True)
    question_count = models.IntegerField(null=True, blank=True)
    assignment_type = models.CharField(
        max_length=20,
        choices=AssignmentTypes.choices,
        default=AssignmentTypes.OBJECTIVE,
    )
    questions = models.JSONField(null=True, blank=True)
    # Owner 2026-12-02 (Q3 = A2): the status a teacher asked for while the
    # assignment had no questions yet. It is held in DRAFT and this status
    # is applied by the first save that processes it (assignments.publishing).
    requested_status = models.CharField(
        max_length=20, choices=AssignmentStatus.choices, null=True, blank=True
    )

    # --- Denormalized rigor components (see assignments/rigor.py) ---
    # Derived from `questions` and kept in sync by the pre_save hook in
    # assignments/signals.py. Stored rather than computed on read because the
    # school-admin dashboard and weekly digest aggregate these across every
    # assignment of every teacher in a school, and re-parsing the questions
    # JSON per request made that an N+1 over JSON blobs. Both are null when
    # the source data cannot support a score.
    rigor_demand = models.FloatField(
        null=True,
        blank=True,
        # Deliberately unindexed: the dashboard roll-up filters by
        # course__teacher_id and status (both already indexed) and only
        # aggregates this column, so a standalone index on it would never be
        # chosen -- while its non-concurrent CREATE INDEX would hold an
        # exclusive write lock over the whole table at deploy time.
        help_text=(
            "Points-weighted mean Bloom's taxonomy level across this "
            "assignment's questions, 0-5. Null when Bloom's coverage is below "
            "assignments.rigor.MIN_BLOOMS_COVERAGE."
        ),
    )
    rigor_standards = models.FloatField(
        null=True,
        blank=True,
        help_text=(
            "Share of open-ended questions carrying a usable rubric, scaled "
            "0-5. Null when the assignment has no open-ended questions."
        ),
    )
    rigor_blooms_coverage = models.FloatField(
        null=True,
        blank=True,
        help_text=(
            "Fraction of question points that carried a recognised "
            "blooms_level, 0.0-1.0. Reported alongside the score so a "
            "confident-looking number drawn from sparse data is visible."
        ),
    )

    due_date = models.DateTimeField(null=True, blank=True)
    auto_grade_on_due_date = models.BooleanField(
        default=False,
        help_text="If True, all ungraded submissions will be automatically graded when the due date passes.",
    )
    extraction_confidence = models.IntegerField(null=True, blank=True, default=0)
    potential_issues = ArrayField(
        models.CharField(max_length=1000), null=True, blank=True
    )
    self_assessment = models.TextField(null=True, blank=True)

    custom_ai_prompt = models.TextField(null=True, blank=True)

    # ASSESSMENT FIELDS

    ai_generated = models.BooleanField(default=True)
    ai_raw_payload = models.JSONField(null=True, blank=True)
    ai_generated_at = models.DateTimeField(null=True, blank=True)

    was_overridden = models.BooleanField(default=False)
    overridden_at = models.DateTimeField(null=True, blank=True)

    extraction_started_at = models.DateTimeField(null=True, blank=True)
    extraction_completed_at = models.DateTimeField(null=True, blank=True)

    status = models.CharField(
        max_length=20, choices=AssignmentStatus.choices, default=AssignmentStatus.DRAFT
    )
    scheduled_grading_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "The time all submissions for this assignment are scheduled to be graded"
        ),
    )
    grading_task_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text=_("The name of the Celery task handling the batch grading"),
    )
    admin_grading_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When school admins were notified that grading finished for this "
            "assignment. Also acts as an idempotency guard so the notification "
            "is only ever sent once per assignment."
        ),
    )

    # IN REVIEW FOR REMOVAL
    teacher = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assignments",
    )

    class Meta:
        ordering = ["title"]

        constraints = [
            models.UniqueConstraint(
                fields=["course", "title", "raw_input_hash"],
                name="unique_assignment_per_course",
            ),
            # Added NOT VALID by assignments 0042, validated by 0043.
            models.CheckConstraint(
                condition=Q(relative_weight__gt=0),
                name="assignment_relative_weight_positive",
            ),
        ]

        indexes = [
            # Backs course__teacher=user (assignments/views.py) sorted by
            # the default ordering above - Meta.ordering alone doesn't
            # create a DB index.
            models.Index(
                fields=["course", "title"], name="assignment_course_title_idx"
            ),
        ]


class PendingAssignment(models.Model):
    """An assignment create-async promised and the AI is still reading
    (owner, 2026-12-13). It is not an Assignment, so no list, count,
    dashboard or export can show it; assignments/pending.py is the only
    module that reads it (a test keeps that so).

    `id` is the id the 202 promised and the Assignment will have. The row
    goes in the transaction that ends its task: replaced by the Assignment
    on success, dropped on a failure or a cancel. It holds the teacher's own
    text, so it also goes with the course and with the task (and through it
    with the teacher's account).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    processing_task = models.OneToOneField(
        "students.BackgroundProcessingTask",
        on_delete=models.CASCADE,
        related_name="pending_assignment",
    )
    course = models.ForeignKey(
        "classrooms.Course", on_delete=models.CASCADE, related_name="+"
    )
    topic = models.ForeignKey(
        "classrooms.Topic",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    category = models.ForeignKey(
        "classrooms.CourseCategory",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    relative_weight = models.DecimalField(
        max_digits=6, decimal_places=2, default=Decimal("1.00")
    )
    title = models.CharField(max_length=255, null=True, blank=True)
    raw_input = models.TextField()
    raw_input_hash = models.CharField(max_length=64, editable=False)
    due_date = models.DateTimeField(null=True, blank=True)
    auto_grade_on_due_date = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20, choices=AssignmentStatus.choices, default=AssignmentStatus.DRAFT
    )
    requested_status = models.CharField(
        max_length=20, choices=AssignmentStatus.choices, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # As unique_assignment_per_course: a missing title is never a
            # duplicate (NULLs are distinct).
            models.UniqueConstraint(
                fields=["course", "title", "raw_input_hash"],
                name="unique_pending_assignment_per_course",
            ),
        ]


class AssignmentUploadFingerprint(models.Model):
    """
    One row per distinct uploaded assignment file per course, keyed by the
    SHA-256 of its bytes.

    Uploading an assignment file is billed per file, and a teacher who sees
    part of a batch fail will reasonably upload the whole batch again. This
    row makes that retry safe: a file whose assignment already exists gets
    that assignment back instead of being extracted and charged again.

    Claimed before any AI call, completed in the same transaction that saves
    the assignment, deleted if the upload fails, and deleted with its
    assignment, so a deleted assignment can be uploaded again. See
    assignments/file_uploads.py.
    """

    class Status(models.TextChoices):
        PROCESSING = "PROCESSING", _("PROCESSING")
        COMPLETED = "COMPLETED", _("COMPLETED")

    course = models.ForeignKey(
        "classrooms.Course",
        on_delete=models.CASCADE,
        related_name="upload_fingerprints",
    )
    sha256 = models.CharField(max_length=64)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PROCESSING
    )
    # Changes whenever a stale claim is taken over, so a request that lost
    # its claim can neither complete nor release the newer claimant's.
    claim_token = models.UUIDField(default=uuid.uuid4)
    claimed_at = models.DateTimeField()
    assignment = models.OneToOneField(
        Assignment,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="upload_fingerprint",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["course", "sha256"],
                name="unique_upload_fingerprint_per_course",
            )
        ]


class AssignmentGenerationHistory(models.Model):
    """
    Stores the history of assignment generation requests.

    This model maintains a record of:
    - User prompts sent to the AI
    - Assignments generated in response to those prompts

    Used for the chat-like history UI where users can browse
    and reuse previously generated assignments without re-running AI.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="assignment_generation_history",
    )

    # The original prompt/input the user provided
    prompt = models.TextField(
        help_text="The original prompt sent to generate or extract the assignment"
    )

    # The resulting assignment that was generated
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.SET_NULL,
        null=True,
        related_name="generation_history",
        help_text="The assignment generated from this prompt",
    )

    assignment_snapshot = models.JSONField(null=True, blank=True)

    # Timestamp for when this generation occurred
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class AssignmentGenerationSession(models.Model):
    """
    Groups a teacher's assignment-generation conversation for a single course.
    The frontend can treat this as a chat thread and fetch its messages in order.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="assignment_generation_sessions",
    )
    course = models.ForeignKey(
        "classrooms.Course",
        on_delete=models.CASCADE,
        related_name="assignment_generation_sessions",
    )
    title = models.CharField(max_length=255, null=True, blank=True)
    # E4 (FR-E-10, BE-E-09; owner Q6 A): the lesson later turns stay
    # grounded in. Access is re-checked every turn; a deleted lesson leaves
    # the session without one (past messages keep only its id).
    reference_lesson = models.ForeignKey(
        "lessons.Lesson",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at", "-created_at"]
        indexes = [
            models.Index(fields=["user", "course", "-updated_at"]),
        ]

    def __str__(self):
        return self.title or f"{self.course.name} generation session"


class AssignmentGenerationRole(models.TextChoices):
    USER = "USER", _("User")
    ASSISTANT = "ASSISTANT", _("Assistant")


class AssignmentGenerationMessage(models.Model):
    """
    Stores individual prompt/response items inside an assignment-generation session.

    Assistant messages may optionally link to a saved Assignment when one is created
    from that AI response.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        AssignmentGenerationSession,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    role = models.CharField(
        max_length=20,
        choices=AssignmentGenerationRole.choices,
        db_index=True,
    )
    content = models.TextField()
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generation_messages",
    )
    assignment_snapshot = models.JSONField(null=True, blank=True)
    metadata = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["session", "created_at"]),
            models.Index(fields=["session", "role", "created_at"]),
        ]

    def __str__(self):
        return f"{self.role} message in {self.session_id}"
