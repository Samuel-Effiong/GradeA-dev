"""D/F2: the lesson API's shapes. Explicit field lists: an owner's id, email
or anything about their courses never reaches a response (P0 row 16)."""

from rest_framework import serializers

from tags.serializers import TagSerializer

from . import wording
from .models import GradeLevel, Lesson, LessonStatus, LessonVersion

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


class LessonSearchRowSerializer(serializers.ModelSerializer):
    """A search result: the list row, where it lives, and a plain-text
    excerpt around the first match (never the content, S3)."""

    department_id = serializers.UUIDField(read_only=True, allow_null=True)
    department_name = serializers.SerializerMethodField()
    excerpt = serializers.SerializerMethodField()

    class Meta:
        model = Lesson
        fields = _ROW + ("department_id", "department_name", "excerpt")
        read_only_fields = fields

    def get_department_name(self, lesson) -> str | None:
        return lesson.department.name if lesson.department_id else None

    def get_excerpt(self, lesson) -> str:
        from .retrieval import excerpt

        return excerpt(getattr(lesson, "text_head", ""), self.context.get("q"))


class LessonSearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(
        required=False, allow_blank=True, max_length=200, help_text="Words to find."
    )
    tag_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=10,
        help_text="Tags every result must have (up to 10).",
    )
    status = serializers.ChoiceField(choices=LessonStatus.choices, required=False)
    edited_from = serializers.DateField(required=False)
    edited_to = serializers.DateField(required=False)
    scope = serializers.ChoiceField(
        choices=("all", "mine"),
        required=False,
        default="all",
        help_text="all: your lessons and your departments'; mine: yours only.",
    )
    department_id = serializers.CharField(
        required=False, help_text="One department you are a member of."
    )


class AdminLessonSearchQuerySerializer(LessonSearchQuerySerializer):
    """The school admin's department search: the path gives the department."""

    scope = None  # type: ignore[assignment]  # DRF: None removes the field
    department_id = None  # type: ignore[assignment]


class LessonDownloadQuerySerializer(serializers.Serializer):
    file_type = serializers.ChoiceField(
        choices=("pdf", "docx"), required=False, default="pdf"
    )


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


# --- S9: version history ------------------------------------------------------

_VERSION_ROW = ("number", "status", "title", "editor_name", "saved_at")


class LessonVersionListSerializer(serializers.ModelSerializer):
    """A row of a lesson's version history: no content, no editor id."""

    class Meta:
        model = LessonVersion
        fields = _VERSION_ROW
        read_only_fields = fields


class LessonVersionSerializer(serializers.ModelSerializer):
    """One kept version, with its content."""

    class Meta:
        model = LessonVersion
        fields = _VERSION_ROW + ("content",)
        read_only_fields = fields


class LessonGenerateSerializer(serializers.Serializer):
    """The create-with-AI form (S4; Q4 A revised, W22; research
    AI_LESSON_CREATION §3). Topic and grade level are required; the free
    text fields are optional and bounded."""

    topic = serializers.CharField(max_length=200)
    grade_level = serializers.ChoiceField(choices=GradeLevel.choices)
    subject = serializers.CharField(max_length=100, required=False, allow_blank=True)
    duration_minutes = serializers.IntegerField(
        min_value=15, max_value=180, required=False, default=45
    )
    objectives = serializers.CharField(max_length=500, required=False, allow_blank=True)
    standards = serializers.CharField(max_length=200, required=False, allow_blank=True)
    reference_lesson_id = serializers.UUIDField(required=False, allow_null=True)
    extra_instructions = serializers.CharField(
        max_length=1000, required=False, allow_blank=True
    )
    #: The teacher route only: a department the caller may add to.
    department_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_topic(self, value):
        if len(value.strip()) < 3:
            raise serializers.ValidationError(wording.TOPIC_TOO_SHORT)
        return value.strip()


class LessonGenerateEstimateSerializer(serializers.Serializer):
    """BE-B-03/04/09: display credits, as the wallet shows them."""

    estimate = serializers.IntegerField()
    verdict = serializers.ChoiceField(choices=["SUFFICIENT", "INSUFFICIENT"])
    spendable = serializers.IntegerField()
    projected_remaining = serializers.IntegerField()


class LessonGenerateStartedSerializer(LessonGenerateEstimateSerializer):
    #: Poll GET tasks/status/{task_id}; on success it names the lesson.
    task_id = serializers.CharField()
