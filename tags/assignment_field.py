"""Epic C1: the read-only `tags` field on the teacher's assignment list and
detail (plan 11 §3.4).

Present only while TAGS_ENABLED is on, so a dark build's assignment
responses stay byte-identical (assignments/tests_c1_dark_snapshot.py).
Students never get it (their serializers do not use this mixin), and
admins list no assignments. The rows come from `prefetch_tags`, so a list
costs one extra query, not one per row.
"""

import uuid
from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models import Count, Prefetch
from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from .models import AssignmentTag, OwnerType, TagType
from .services import MAX_TAGS_PER_ASSIGNMENT

PREFETCH_TO = "prefetched_tag_links"


def tags_enabled():
    return bool(getattr(settings, "TAGS_ENABLED", False))


def prefetch_tags(queryset):
    """The teacher's assignment queryset, with its tag links when the flag
    is on (unchanged otherwise)."""
    if not tags_enabled():
        return queryset
    return queryset.prefetch_related(
        Prefetch(
            "tag_links",
            queryset=AssignmentTag.objects.select_related("tag").order_by(
                "tag__tag_type", "tag__normalized_name", "tag_id"
            ),
            to_attr=PREFETCH_TO,
        )
    )


#: The field in Swagger (docs only: `get_tags` builds the rows itself).
ASSIGNMENT_TAG = inline_serializer(
    "AssignmentTagRow",
    {
        "id": serializers.UUIDField(),
        "tag_type": serializers.ChoiceField(choices=TagType.choices),
        "name": serializers.CharField(),
    },
    many=True,
    help_text="The assignment's tags, by type, then name. Teachers only. "
    "Change them with PUT /assignments/{id}/tags.",
)

if TYPE_CHECKING:
    _SerializerBase = serializers.Serializer
else:
    _SerializerBase = object


class AssignmentTagsFieldMixin(_SerializerBase):
    def get_fields(self):
        fields = super().get_fields()
        if tags_enabled():
            fields["tags"] = serializers.SerializerMethodField()
        return fields

    @extend_schema_field(ASSIGNMENT_TAG)
    def get_tags(self, obj):
        links = getattr(obj, PREFETCH_TO, None)
        if links is None:
            links = obj.tag_links.select_related("tag").order_by(
                "tag__tag_type", "tag__normalized_name", "tag_id"
            )
        return [
            {
                "id": str(link.tag_id),
                "tag_type": link.tag.tag_type,
                "name": link.tag.name,
            }
            for link in links
        ]


def filter_by_tags(queryset, request):
    """S13: `?tags=<id>,<id>` or `?tags=<id>&tags=<id>` keeps the assignments
    that carry every one of the teacher's own tags named. Ignored while the
    flag is off. A subquery, so a row is never multiplied.

    FE-C-04 (owner 2026-11-30): the ownership check lives in the same
    subquery, so the filter adds no query of its own. A tag id that is not
    the teacher's (another teacher's, or none at all) never counts towards
    the match, so a list naming one can match nothing - and nothing about
    that tag is revealed. More than MAX_TAGS_PER_ASSIGNMENT distinct ids can
    never all be carried by one assignment: the answer is an empty list,
    decided before any id is parsed or any tag table is read.
    """
    if not tags_enabled():
        return queryset
    matching = assignments_carrying_tags(request)
    return queryset if matching is None else queryset.filter(pk__in=matching)


def assignments_carrying_tags(request):
    """The `?tags=` rule of `filter_by_tags`, for any list of work: None when
    no tag is named, else a subquery of the ids of the assignments carrying
    every one of the teacher's own tags named (empty when more are named
    than one assignment can carry). The tag reports and the submission and
    course student lists use it too (tag reports, slice 2)."""
    values = {
        part.strip()
        for raw in request.query_params.getlist("tags")
        for part in raw.split(",")
        if part.strip()
    }
    if not values:
        return None
    if len(values) > MAX_TAGS_PER_ASSIGNMENT:
        return AssignmentTag.objects.none().values("assignment_id")
    wanted = set()
    for value in sorted(values):
        try:
            wanted.add(uuid.UUID(value))
        except ValueError:
            raise serializers.ValidationError(
                {"tags": [f"{value!r} is not a valid UUID."]}
            ) from None
    return (
        AssignmentTag.objects.filter(
            tag_id__in=wanted,
            tag__owner_type=OwnerType.TEACHER,
            tag__teacher_id=request.user.pk,
        )
        .values("assignment_id")
        .annotate(matched=Count("tag_id", distinct=True))
        .filter(matched=len(wanted))
        .values("assignment_id")
    )
