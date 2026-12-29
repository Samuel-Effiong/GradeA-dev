"""D/F2 S7: the department's shared assignment library (plan §8, owner Q6 B).

A library entry is its own row holding a copy of an assignment's content
(`assignments.copy.CONTENT_FIELDS`, the one list E2 copy also uses) plus a
title. It has no course, no teacher, no status and nothing from grading, so
no existing assignment queryset, grading path or course screen can ever
meet one (BE-F-10 by construction).

Who may read or change an entry is decided in `library.access` alone, and
every write goes through `library.service`. `version` is the concurrency
token (If-Match, as lessons); the added and last-edited fields are captured
values, not foreign keys, so a name survives a teacher leaving (Q15 A).

Delete direction: a department is never deleted under its entries
(`department` is PROTECT; the department delete moves or removes them first
through the registry, BE-F-12); deleting an entry removes its tag links,
never a tag.
"""

import uuid

from django.db import models
from django.db.models import Q

from ai_processor.strictness import Strictness
from assignments.models import AssignmentTypes
from tags.models import Tag


class LibraryEntry(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(
        "departments.Department",
        on_delete=models.PROTECT,
        related_name="library_entries",
    )
    title = models.CharField(max_length=255)
    # The content fields: assignments.copy.CONTENT_FIELDS, same types.
    instructions = models.TextField(null=True, blank=True, default="")
    raw_input = models.TextField(null=True, blank=True)
    raw_input_hash = models.CharField(max_length=64, null=True, blank=True)
    total_points = models.IntegerField(null=True, blank=True)
    question_count = models.IntegerField(null=True, blank=True)
    assignment_type = models.CharField(
        max_length=20,
        choices=AssignmentTypes.choices,
        default=AssignmentTypes.OBJECTIVE,
    )
    questions = models.JSONField(null=True, blank=True)
    self_assessment = models.TextField(null=True, blank=True)
    custom_ai_prompt = models.TextField(null=True, blank=True)
    #: Epic I-2 push 2: an entry carries its assignment's strictness.
    strictness = models.CharField(
        max_length=16, choices=Strictness.choices, null=True, blank=True
    )
    ai_generated = models.BooleanField(default=False)

    version = models.PositiveIntegerField(default=1)
    added_by_id = models.UUIDField(null=True, blank=True)
    added_by_name = models.CharField(max_length=300, blank=True, default="")
    added_at = models.DateTimeField(auto_now_add=True)
    last_edited_by_id = models.UUIDField(null=True, blank=True)
    last_edited_by_name = models.CharField(max_length=300, blank=True, default="")
    last_edited_at = models.DateTimeField()

    class Meta:
        ordering = ["-last_edited_at", "id"]
        constraints = [
            # The assignment rule (course, title, raw_input_hash), per department.
            models.UniqueConstraint(
                fields=["department", "title", "raw_input_hash"],
                name="library_entry_title_content_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="library_entry_version_ck"
            ),
        ]
        indexes = [models.Index(fields=["department", "-last_edited_at"])]

    def __str__(self):
        return f"LibraryEntry {self.pk}"

    def tags(self):
        return Tag.objects.filter(library_links__entry=self).order_by(
            "tag_type", "normalized_name", "id"
        )


class LibraryEntryTag(models.Model):
    """A tag on a library entry, always one of the department's own tags.
    Registered with the tag service as a link kind, so a tag's impact,
    merge, delete and the department move cover library entries."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(
        LibraryEntry, on_delete=models.CASCADE, related_name="tag_links"
    )
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, related_name="library_links")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "tag"], name="library_entrytag_uniq"
            ),
        ]

    def __str__(self):
        return f"LibraryEntryTag {self.pk}"
