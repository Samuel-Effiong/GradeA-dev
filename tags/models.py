"""Epic C1 tags (plan 11 §3.1): a teacher's own Subject and Unit tags, and
the links that file assignments under them. D/F2 C2 (FR-C-02, A3) adds
department tags: owned by one department, shared by its live members, put on
department content only (D/F2 plan §5).

Delete direction (the H-297 lesson): deleting a tag removes its links,
never an assignment; deleting an assignment removes its links; deleting a
teacher removes their tags. A department is never deleted under its tags:
`department` is PROTECT, and the department delete moves or removes them
first (tags.services.move_department_tags / delete_department_tags), so no
content is untagged silently (D/F2 plan §5.1).

C3 (plan team/PLAN_C3_E4_2026-12-03.md §3.1) adds LESSON tags: `lesson` is
set exactly for them, one per scope per lesson, named after the lesson's
title (so the name columns hold 255 characters; typed Subject and Unit names
keep their 100-character rule in tags.normalize). `lesson` is RESTRICT, not
PROTECT: a teacher account delete cascades to both the teacher's lessons and
their tags, which PROTECT would block, while every lesson delete path removes
the lesson's tags first (lessons.service).
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class TagType(models.TextChoices):
    SUBJECT = "SUBJECT", "Subject"
    UNIT = "UNIT", "Unit"
    LESSON = "LESSON", "Lesson"  # W3, owner-approved 2026-12-03


class OwnerType(models.TextChoices):
    TEACHER = "TEACHER", "Teacher"
    DEPARTMENT = "DEPARTMENT", "Department"


class LinkSource(models.TextChoices):
    USER = "USER", "User"
    #: Written only by the topic backfill, which was never run and was
    #: removed with course Topics (owner 2026-12-16, 1B). Nothing writes it
    #: now; kept so the column's choices and the source rules stay as they
    #: are without a migration.
    TOPIC_BACKFILL = "TOPIC_BACKFILL", "Topic backfill"


class Tag(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tag_type = models.CharField(max_length=16, choices=TagType.choices)
    #: As the teacher typed it, cleaned (tags.normalize). The first spelling
    #: wins; a later spelling with the same key reuses this tag.
    name = models.CharField(max_length=255)
    #: The uniqueness key (tags.normalize, FR-C-08); not unique for LESSON.
    normalized_name = models.CharField(max_length=255)
    owner_type = models.CharField(
        max_length=16, choices=OwnerType.choices, default=OwnerType.TEACHER
    )
    #: Set exactly when owner_type is TEACHER.
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        related_name="tags",
    )
    #: Set exactly when owner_type is DEPARTMENT. PROTECT: see the module
    #: docstring.
    department = models.ForeignKey(
        "departments.Department",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tags",
    )
    #: Set exactly when tag_type is LESSON (C3). RESTRICT: see the module
    #: docstring.
    lesson = models.ForeignKey(
        "lessons.Lesson",
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="lesson_tags",
    )
    #: Who made it, captured as a value, not a link. Null when the topic
    #: backfill made it.
    created_by_id = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["teacher", "tag_type", "normalized_name"],
                condition=Q(owner_type="TEACHER") & ~Q(tag_type="LESSON"),
                name="tags_tag_teacher_type_name_v2_uniq",
            ),
            models.UniqueConstraint(
                fields=["department", "tag_type", "normalized_name"],
                condition=Q(owner_type="DEPARTMENT") & ~Q(tag_type="LESSON"),
                name="tags_tag_department_type_name_v2_uniq",
            ),
            models.UniqueConstraint(
                fields=["teacher", "lesson"],
                condition=Q(owner_type="TEACHER", tag_type="LESSON"),
                name="tags_tag_teacher_lesson_uniq",
            ),
            models.UniqueConstraint(
                fields=["department", "lesson"],
                condition=Q(owner_type="DEPARTMENT", tag_type="LESSON"),
                name="tags_tag_department_lesson_uniq",
            ),
            # Exactly one owner, matching owner_type.
            models.CheckConstraint(
                condition=Q(
                    owner_type="TEACHER", teacher__isnull=False, department=None
                )
                | (Q(owner_type="DEPARTMENT", teacher=None) & ~Q(department=None)),
                name="tags_tag_owner_ck",
            ),
            models.CheckConstraint(
                condition=Q(tag_type__in=["SUBJECT", "UNIT", "LESSON"]),
                name="tags_tag_type_v2_ck",
            ),
            models.CheckConstraint(
                condition=Q(tag_type="LESSON", lesson__isnull=False)
                | (~Q(tag_type="LESSON") & Q(lesson__isnull=True)),
                name="tags_tag_lesson_ck",
            ),
            models.CheckConstraint(
                condition=~Q(normalized_name=""),
                name="tags_tag_normalized_name_not_empty_ck",
            ),
        ]

    def __str__(self):
        return f"{self.get_tag_type_display()} tag {self.pk}"


class AssignmentTag(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    assignment = models.ForeignKey(
        "assignments.Assignment",
        on_delete=models.CASCADE,
        related_name="tag_links",
    )
    tag = models.ForeignKey(
        Tag, on_delete=models.CASCADE, related_name="assignment_links"
    )
    #: USER for every link written now. A set that keeps a TOPIC_BACKFILL
    #: link leaves it so (SM, C1 (ii)); none exist (the backfill never ran).
    source = models.CharField(
        max_length=16, choices=LinkSource.choices, default=LinkSource.USER
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "tag"], name="tags_assignmenttag_uniq"
            ),
        ]

    def __str__(self):
        return f"AssignmentTag {self.pk}"
