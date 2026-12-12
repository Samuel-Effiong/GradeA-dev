"""API documentation for the D/F2 C2 tag routes: department tags and merge
(drf-spectacular). Docs only: nothing here is read at request time."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers

from .models import TagType
from .serializers import MergeSerializer, TagListSerializer, TagSerializer

TAG = "Tags"
MEMBER_TAG = "Department tags (members)"
ADMIN_TAG = "Department tags (school admin)"

ERROR_BODY = inline_serializer(
    "TagError",
    {
        "error": serializers.CharField(help_text="The one sentence to show."),
        "reason_code": serializers.CharField(help_text="Stable UPPER_SNAKE code."),
        "params": serializers.DictField(help_text="Whitelisted scalar values."),
    },
)
TAG_BODY = inline_serializer(
    "DepartmentTagBody",
    {
        "tag_type": serializers.ChoiceField(choices=TagType.choices),
        "name": serializers.CharField(
            required=False, help_text="Subject and Unit tags only."
        ),
        "lesson_id": serializers.UUIDField(
            required=False,
            help_text="LESSON tags only (required for them): a published lesson "
            "of this department. The tag's name is the lesson's title.",
        ),
    },
)
RENAME_BODY = inline_serializer(
    "DepartmentTagRenameBody", {"name": serializers.CharField()}
)
IMPACT_REPLY = inline_serializer(
    "DepartmentTagImpact", {"affected_count": serializers.IntegerField()}
)
MERGE_REPLY = inline_serializer(
    "TagMergeReply",
    {"affected_count": serializers.IntegerField(), "tag": TagSerializer()},
)

NOT_FOUND = OpenApiResponse(
    ERROR_BODY,
    description="The department or tag is unknown, or you can't reach it (one "
    "answer for both).",
)
RESTRICTED = OpenApiResponse(
    ERROR_BODY,
    description="DEPARTMENT_EDIT_RESTRICTED: your school admin has turned off "
    "editing for you in this department. Reads still work.",
)
COUNT_CHANGED = OpenApiResponse(
    ERROR_BODY,
    description="TAG_CHANGED_SINCE_CHECK: the number of items with this tag "
    "changed since the count was shown. Show the new count and ask again.",
)

WHO = (
    " Under /departments: a live member of the department. Under "
    "/school-admin/departments: the admin of the department's school."
    " A LESSON tag whose lesson went back to draft is reached by the lesson's "
    "creator only; anyone else gets 404, on every route (C3)."
)
QUERY = [
    OpenApiParameter("tag_type", OpenApiTypes.STR, enum=TagType.values),
    OpenApiParameter("q", OpenApiTypes.STR, description="Name prefix (suggestions)."),
]
EXPECTED_COUNT = OpenApiParameter(
    "expected_count",
    OpenApiTypes.INT,
    required=True,
    description="The affected_count from GET .../impact.",
)


def _ops(side, tag, audience):
    """The six operations for one prefix. `side` keeps operation ids unique;
    `tag` is the Swagger group and `audience` ends each summary."""
    return {
        "list": extend_schema(
            tags=[tag],
            operation_id=f"{side}_department_tags_list",
            summary=f"List a department's tags ({audience})",
            description="The department's tags, most used first, then by name. "
            "Filter by type and by a name prefix for suggestions." + WHO,
            parameters=QUERY,
            responses={200: TagListSerializer(many=True), 404: NOT_FOUND},
        ),
        "create": extend_schema(
            tags=[tag],
            operation_id=f"{side}_department_tags_create",
            summary=f"Create or reuse a department tag ({audience})",
            description="Returns the department's tag of this type and name: "
            "201 when made, 200 when it already existed (names match after "
            "normalization). A LESSON tag is found by lesson_id instead, for a "
            "published lesson of this department only (else 404)." + WHO,
            request=TAG_BODY,
            responses={
                200: TagSerializer,
                201: TagSerializer,
                403: RESTRICTED,
                404: NOT_FOUND,
            },
        ),
        "rename": extend_schema(
            tags=[tag],
            operation_id=f"{side}_department_tags_rename",
            summary=f"Rename a department tag ({audience})",
            description="A name another tag of this type in the department "
            "already has is refused (DEPARTMENT_TAG_NAME_TAKEN); use merge to "
            "join two tags. A LESSON tag is never renamed "
            "(LESSON_TAG_RENAME_NOT_ALLOWED, 400): its name follows its "
            "lesson." + WHO,
            request=RENAME_BODY,
            responses={
                200: TagSerializer,
                400: OpenApiResponse(ERROR_BODY, description="Name taken or invalid."),
                403: RESTRICTED,
                404: NOT_FOUND,
            },
        ),
        "delete": extend_schema(
            tags=[tag],
            operation_id=f"{side}_department_tags_delete",
            summary=f"Delete a department tag ({audience})",
            description="Removes the tag and its links, never the items, if it "
            "is still on expected_count items." + WHO,
            parameters=[EXPECTED_COUNT],
            responses={204: None, 403: RESTRICTED, 404: NOT_FOUND, 409: COUNT_CHANGED},
        ),
        "impact": extend_schema(
            tags=[tag],
            operation_id=f"{side}_department_tags_impact",
            summary=f"How many items carry a department tag ({audience})",
            description="The count to show before a delete or a merge." + WHO,
            responses={200: IMPACT_REPLY, 404: NOT_FOUND},
        ),
        "merge": extend_schema(
            tags=[tag],
            operation_id=f"{side}_department_tags_merge",
            summary=f"Merge a department tag into another ({audience})",
            description="Every item on this tag moves to into_tag_id (a tag of "
            "the same type in the same department); an item carrying both "
            "keeps one link; this tag is removed. expected_count is GET "
            "impact's count. Refusals: TAG_MERGE_SAME, TAG_MERGE_TYPE_MISMATCH "
            "(400), TAG_CHANGED_SINCE_CHECK (409)." + WHO,
            request=MergeSerializer,
            responses={
                200: MERGE_REPLY,
                400: OpenApiResponse(
                    ERROR_BODY, description="Same tag, or types differ."
                ),
                403: RESTRICTED,
                404: NOT_FOUND,
                409: COUNT_CHANGED,
            },
        ),
    }


MEMBER = _ops("member", MEMBER_TAG, "member")
ADMIN = _ops("admin", ADMIN_TAG, "school admin")

TEACHER_MERGE = extend_schema(
    tags=[TAG],
    summary="Merge one of your tags into another",
    description="Every item on this tag moves to into_tag_id (one of your own "
    "tags of the same type); an item carrying both keeps one link; this tag "
    "is removed. expected_count is GET /tags/{id}/impact's count. Refusals: "
    "TAG_MERGE_SAME, TAG_MERGE_TYPE_MISMATCH (400), TAG_CHANGED_SINCE_CHECK "
    "(409).",
    request=MergeSerializer,
    responses={
        200: MERGE_REPLY,
        400: OpenApiResponse(ERROR_BODY, description="Same tag, or types differ."),
        404: NOT_FOUND,
        409: COUNT_CHANGED,
    },
)
