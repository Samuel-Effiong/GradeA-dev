"""D/F2 S7: the library API's shapes. Explicit field lists: an adder's id or
email, a course, a student or anything from grading never reaches a
response (P0 row 16)."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from assignments.models import AssignmentTypes
from students.strictness import StrictnessField
from tags import services as tag_services
from tags.serializers import TagSerializer

from .models import LibraryEntry

_ROW = (
    "id",
    "title",
    "assignment_type",
    "total_points",
    "question_count",
    "version",
    "added_by_name",
    "added_at",
    "last_edited_by_name",
    "last_edited_at",
)
_CONTENT = (
    "instructions",
    "raw_input",
    "questions",
    "self_assessment",
    "custom_ai_prompt",
    "strictness",
    "ai_generated",
)


class _WithTags(serializers.ModelSerializer):
    tags = serializers.SerializerMethodField()

    def get_tags(self, entry) -> list[dict]:
        # C3 §3.1: a department LESSON tag whose lesson went back to draft is
        # shown to the lesson's creator only (the view passes the viewer).
        tags = tag_services.visible_to(entry.tags(), self.context.get("viewer"))
        return list(TagSerializer(tags, many=True).data)


class LibraryEntryListSerializer(_WithTags):
    """A row of the library list: no content."""

    class Meta:
        model = LibraryEntry
        fields = _ROW + ("tags",)
        read_only_fields = fields


class LibraryEntrySerializer(_WithTags):
    """One entry, with its content and tags."""

    class Meta:
        model = LibraryEntry
        fields = _ROW + _CONTENT + ("tags",)
        read_only_fields = fields


class LibrarySearchQuerySerializer(serializers.Serializer):
    """The list's filters (FR-F-13), as the lesson search's."""

    q = serializers.CharField(
        required=False, allow_blank=True, max_length=200, help_text="Words to find."
    )
    tag_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=10,
        help_text="Tags every result must have (up to 10).",
    )
    edited_from = serializers.DateField(required=False)
    edited_to = serializers.DateField(required=False)


@extend_schema_field(OpenApiTypes.UUID)
class _TagId(serializers.CharField):
    """A tag id. Parsed by the service, so a malformed id is the house 404,
    as an unknown one (no field error names it)."""


class LibraryEntryWriteSerializer(serializers.Serializer):
    """The admin's POST (add new) and a member's PATCH (save). Department, version, the adder and
    the hash are not here, so a body naming them changes nothing (row 27)."""

    title = serializers.CharField(max_length=255)
    instructions = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    raw_input = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    questions = serializers.JSONField(required=False, allow_null=True)
    # No bounds here: the question checks (library.service.check_questions)
    # refuse 0 and below with the assignment save's own messages.
    total_points = serializers.IntegerField(required=False, allow_null=True)
    question_count = serializers.IntegerField(required=False, allow_null=True)
    assignment_type = serializers.ChoiceField(
        choices=AssignmentTypes.choices, required=False
    )
    self_assessment = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    custom_ai_prompt = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    # Epic I-2 push 2: the entry's strictness, copied with its content.
    strictness = StrictnessField()
    ai_generated = serializers.BooleanField(required=False)
    tag_ids = serializers.ListField(
        child=_TagId(),
        required=False,
        help_text="The entry's full new set of tags ([] clears; leave it out "
        "to keep them): the department's own Subject, Unit and Lesson tags, "
        "up to 50. A Lesson tag must point at a published lesson of the "
        "department. Any other id is 404.",
    )

    def validate_questions(self, value):
        if value is not None and not isinstance(value, list):
            raise serializers.ValidationError("Expected a list of items.")
        return value


class CopyInSerializer(serializers.Serializer):
    assignment_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False
    )

    def validate_assignment_ids(self, value):
        from assignments.copy import BULK_LIMIT, W10_BULK_LIMIT

        if len(dict.fromkeys(value)) > BULK_LIMIT:
            raise serializers.ValidationError(W10_BULK_LIMIT)
        return value


class CopyOutSerializer(serializers.Serializer):
    course_id = serializers.UUIDField()
    entry_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)

    def validate_entry_ids(self, value):
        from assignments.copy import BULK_LIMIT, W10_BULK_LIMIT

        if len(dict.fromkeys(value)) > BULK_LIMIT:
            raise serializers.ValidationError(W10_BULK_LIMIT)
        return value
