"""Epic C1: the tag API's shapes (plan 11 §3.4)."""

from rest_framework import serializers

from .models import Tag, TagType


class TagSerializer(serializers.ModelSerializer):
    """A tag, as create, rename, merge and set return it."""

    class Meta:
        model = Tag
        # C3: lesson_id is the lesson a LESSON tag points at (null otherwise).
        fields = ["id", "tag_type", "name", "lesson_id"]
        read_only_fields = fields
        extra_kwargs = {
            "name": {"help_text": "For a LESSON tag, the lesson's title."},
            "lesson_id": {
                "help_text": "The lesson a LESSON tag points at; null for the "
                "other types."
            },
        }


class TagListSerializer(TagSerializer):
    """A tag, and how many items have it."""

    # Annotated on the queryset (services.with_usage_count): no query per row.
    usage_count = serializers.IntegerField(
        read_only=True, help_text="How many items have this tag."
    )

    class Meta(TagSerializer.Meta):
        fields = ["id", "tag_type", "name", "lesson_id", "usage_count"]
        read_only_fields = fields


class TagCreateSerializer(serializers.Serializer):
    # The name is checked by tags.normalize (TAG_NAME_MISSING and
    # TAG_NAME_TOO_LONG), so a missing one gets the approved wording.
    tag_type = serializers.ChoiceField(choices=TagType.choices)
    #: C3: required for a LESSON tag (its name is the lesson's title, so any
    #: `name` is ignored); not used for the other types.
    lesson_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if attrs["tag_type"] == TagType.LESSON and not attrs.get("lesson_id"):
            raise serializers.ValidationError(
                {"lesson_id": ["This field is required."]}
            )
        return attrs


class TagListQuerySerializer(serializers.Serializer):
    tag_type = serializers.ChoiceField(choices=TagType.choices, required=False)
    q = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)


class DeleteQuerySerializer(serializers.Serializer):
    expected_count = serializers.IntegerField(min_value=0)


class AssignmentTagsSerializer(serializers.Serializer):
    tag_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=True,
        help_text="Every tag the assignment should have (up to 50). An id sent "
        "twice counts once, but the 50 includes it.",
    )


class MergeSerializer(serializers.Serializer):
    """The tag to keep, and the count the teacher was shown."""

    into_tag_id = serializers.UUIDField(
        help_text="The tag to keep: the same type, and not the tag in the URL."
    )
    expected_count = serializers.IntegerField(
        min_value=0, help_text="The affected_count from GET .../impact."
    )
