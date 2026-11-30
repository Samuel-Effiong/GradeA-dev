"""D/F2: the lesson API's shapes. Explicit field lists: an owner's id, email
or anything about their courses never reaches a response (P0 row 16)."""

from rest_framework import serializers

from tags.serializers import TagSerializer

from .models import GradeLevel, Lesson, LessonStatus

_ROW = (
    "id",
    "title",
    "status",
    "source",
    "grade_level",
    "owner_type",
    "version",
    "created_by_name",
    "last_edited_by_name",
    "last_edited_at",
    "created_at",
)


class LessonListSerializer(serializers.ModelSerializer):
    """A row of the lesson list: no content."""

    class Meta:
        model = Lesson
        fields = _ROW
        read_only_fields = fields


class LessonSerializer(serializers.ModelSerializer):
    """One lesson, with its content and tags."""

    tags = serializers.SerializerMethodField()

    class Meta:
        model = Lesson
        fields = _ROW + ("content", "tags")
        read_only_fields = fields

    def get_tags(self, lesson) -> list[dict]:
        return list(TagSerializer(lesson.tags(), many=True).data)


class LessonUpdateSerializer(serializers.Serializer):
    """PATCH: what a save may change. Owner, version and source are not
    here, so a body naming them changes nothing (P0 row 27)."""

    title = serializers.CharField(required=False, max_length=255)
    content = serializers.JSONField(required=False)
    status = serializers.ChoiceField(choices=LessonStatus.choices, required=False)
    grade_level = serializers.ChoiceField(
        choices=GradeLevel.choices, required=False, allow_null=True
    )
    tag_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
