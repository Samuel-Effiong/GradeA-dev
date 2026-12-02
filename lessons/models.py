"""D/F2: lessons (plan docs/evidence/epic-d-f2/STEP0_PLAN.md §4).

A lesson belongs to one owner, a teacher or (from S6) a department, and never
to a session or a course: lessons outlive terms (BE-D-01). Uploaded and
AI-made lessons are the same row; only `source` differs (BE-D-02).

Who may read or change a lesson is decided in `lessons.access` alone, and
every write goes through `lessons.service`. The service keeps `content_text`
(the plain text of `content`), `version` (the concurrency token and the PDF
cache key) and the last-edited fields, which are captured values, not
foreign keys, so a name survives a teacher leaving (BE-D-08, Q15 A).

Delete direction: a teacher delete takes their own lessons; a department is
never deleted under its lessons (`department` is PROTECT; the department
delete moves or removes them first, BE-F-12); deleting a lesson removes its
tag links, never a tag.
"""

import uuid

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models import Q
from django.utils import timezone


class LessonOwnerType(models.TextChoices):
    TEACHER = "TEACHER", "Teacher"
    DEPARTMENT = "DEPARTMENT", "Department"


class LessonStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    PUBLISHED = "PUBLISHED", "Published"


class LessonSource(models.TextChoices):
    # W18: the labels lists show.
    UPLOAD = "UPLOAD", "Uploaded"
    AI_GENERATED = "AI_GENERATED", "Created with AI"


class GradeLevel(models.TextChoices):
    """W22 (Q4 A revised): single grades."""

    KINDERGARTEN = "K", "Kindergarten"
    GRADE_1 = "1", "Grade 1"
    GRADE_2 = "2", "Grade 2"
    GRADE_3 = "3", "Grade 3"
    GRADE_4 = "4", "Grade 4"
    GRADE_5 = "5", "Grade 5"
    GRADE_6 = "6", "Grade 6"
    GRADE_7 = "7", "Grade 7"
    GRADE_8 = "8", "Grade 8"
    GRADE_9 = "9", "Grade 9"
    GRADE_10 = "10", "Grade 10"
    GRADE_11 = "11", "Grade 11"
    GRADE_12 = "12", "Grade 12"
    HIGHER_EDUCATION = "HIGHER_ED", "Higher education"


class Lesson(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=255)
    #: A ProseMirror document, the same shape as Assignment.raw_input.
    content = models.JSONField(default=dict)
    #: The plain text of `content`, kept by the service (search, retrieval).
    content_text = models.TextField(blank=True, default="")
    #: Filled by the service from S3 (search).
    search_vector = SearchVectorField(null=True, blank=True)

    owner_type = models.CharField(
        max_length=16, choices=LessonOwnerType.choices, default=LessonOwnerType.TEACHER
    )
    #: Set exactly when owner_type is TEACHER.
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="lessons",
    )
    #: Set exactly when owner_type is DEPARTMENT (S6). PROTECT: see above.
    department = models.ForeignKey(
        "departments.Department",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="lessons",
    )

    status = models.CharField(
        max_length=16, choices=LessonStatus.choices, default=LessonStatus.DRAFT
    )
    source = models.CharField(max_length=16, choices=LessonSource.choices)
    grade_level = models.CharField(
        max_length=16, choices=GradeLevel.choices, null=True, blank=True
    )
    #: The credit-hold job of an AI-made lesson (S4).
    ai_job = models.ForeignKey(
        "billing.AIJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lessons",
    )

    #: Starts at 1, +1 on every save: the If-Match token and the PDF cache key.
    version = models.PositiveIntegerField(default=1)

    #: Captured values, not foreign keys (BE-D-08, Q15 A).
    created_by_id = models.UUIDField(null=True, blank=True)
    created_by_name = models.CharField(max_length=300, blank=True, default="")
    last_edited_by_id = models.UUIDField(null=True, blank=True)
    last_edited_by_name = models.CharField(max_length=300, blank=True, default="")
    last_edited_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-last_edited_at", "id"]
        constraints = [
            # Exactly one owner, matching owner_type.
            models.CheckConstraint(
                condition=Q(
                    owner_type="TEACHER", teacher__isnull=False, department=None
                )
                | (Q(owner_type="DEPARTMENT", teacher=None) & ~Q(department=None)),
                name="lessons_lesson_owner_ck",
            ),
            models.CheckConstraint(
                condition=Q(status__in=LessonStatus.values),
                name="lessons_lesson_status_ck",
            ),
            models.CheckConstraint(
                condition=Q(source__in=LessonSource.values),
                name="lessons_lesson_source_ck",
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="lessons_lesson_version_ck"
            ),
            models.CheckConstraint(
                condition=~Q(title=""), name="lessons_lesson_title_not_empty_ck"
            ),
        ]
        indexes = [
            models.Index(
                fields=["teacher", "status", "-last_edited_at"],
                name="lessons_teacher_status_ix",
            ),
            models.Index(
                fields=["department", "status", "-last_edited_at"],
                name="lessons_department_status_ix",
            ),
            GinIndex(fields=["search_vector"], name="lessons_search_ix"),
        ]

    def __str__(self):
        return f"Lesson {self.pk}"

    def tags(self):
        """The lesson's tags, in a stable order."""
        from tags.models import Tag

        return Tag.objects.filter(lesson_links__lesson=self).order_by(
            "tag_type", "normalized_name", "id"
        )


class LessonTag(models.Model):
    """A Subject or Unit tag on a lesson (BE-D-04). Registered with the tag
    service as a link kind, so a tag's impact, merge and delete cover
    lessons."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lesson = models.ForeignKey(
        Lesson, on_delete=models.CASCADE, related_name="tag_links"
    )
    tag = models.ForeignKey(
        "tags.Tag", on_delete=models.CASCADE, related_name="lesson_links"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["lesson", "tag"], name="lessons_lessontag_uniq"
            ),
        ]

    def __str__(self):
        return f"LessonTag {self.pk}"


class LessonVersion(models.Model):
    """A kept version of a lesson (S9; BE-D-07, owner Q5 A; plan §4.3).

    Append-only except the 10-minute draft replace: a draft save by the same
    editor within 10 minutes of the start of their last draft version (not
    the lesson's first version, not a restore) updates that row in place
    instead of adding one. A published row is never replaced. Kept: every
    published version and the last 50 drafts (lessons.service prunes in the
    same transaction). `number` is the lesson's version after the save,
    taken under the lesson row lock. The editor is a foreign key set to null
    when the account goes; the captured name stays, as
    Lesson.last_edited_by_name does (Q15 A).

    Versions are never searched, copied, put into the library or the copy
    out, and never named in a reason code.
    """

    lesson = models.ForeignKey(
        Lesson, on_delete=models.CASCADE, related_name="versions"
    )
    number = models.PositiveIntegerField()
    #: The lesson's status when this version was kept.
    status = models.CharField(max_length=16, choices=LessonStatus.choices)
    title = models.CharField(max_length=255)
    content = models.JSONField(default=dict)
    editor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    editor_name = models.CharField(max_length=300, blank=True, default="")
    #: When this row was first written (the 10-minute rule counts from here).
    created_at = models.DateTimeField(default=timezone.now)
    #: When this row last took a save (equal to created_at unless replaced).
    saved_at = models.DateTimeField(default=timezone.now)
    #: Restores and first versions are never replaced.
    replaceable = models.BooleanField(default=True)

    class Meta:
        ordering = ["lesson", "-number"]
        constraints = [
            models.UniqueConstraint(
                fields=["lesson", "number"], name="lessons_lessonversion_number_uniq"
            ),
            models.CheckConstraint(
                condition=Q(status__in=LessonStatus.values),
                name="lessons_lessonversion_status_ck",
            ),
        ]

    def __str__(self):
        return f"LessonVersion {self.lesson_id} #{self.number}"
