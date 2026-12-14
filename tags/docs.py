"""API documentation for the tag routes: a teacher's own tags, an
assignment's tags and department tags (drf-spectacular). Docs only: nothing
here is read at request time. tags/tests_docs.py checks every teacher
example against what the route really answers."""

from typing import Any, NamedTuple

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_serializer,
    inline_serializer,
)
from rest_framework import serializers

from AutoGrader.reason_codes import CodedError, coded_body

from .models import TagType
from .serializers import (
    AssignmentTagsSerializer,
    MergeSerializer,
    TagListSerializer,
    TagSerializer,
)
from .services import MAX_TAGS_PER_ASSIGNMENT

TAG = "Tags"
MEMBER_TAG = "Department tags (members)"
ADMIN_TAG = "Department tags (school admin)"

ERROR_BODY = inline_serializer(
    "TagError",
    {
        "success": serializers.BooleanField(help_text="Always false."),
        "message": serializers.CharField(help_text="The one sentence to show."),
        "error": inline_serializer(
            "TagErrorDetail",
            {
                "field_errors": inline_serializer(
                    "TagErrorFields",
                    {
                        "error": serializers.CharField(
                            required=False, help_text="The same text as `message`."
                        ),
                        "reason_code": serializers.CharField(
                            required=False,
                            help_text="Stable UPPER_SNAKE code to branch on. "
                            "Absent when a field is missing or malformed, and "
                            "on 401, 403 (not a teacher) and 404.",
                        ),
                        "error_class": serializers.CharField(required=False),
                        "remediation": serializers.CharField(
                            required=False,
                            allow_null=True,
                            help_text="What to do about it, when there is more "
                            "to say than `message`.",
                        ),
                        "retryable": serializers.BooleanField(required=False),
                        "params": serializers.DictField(
                            required=False,
                            help_text="The values used in the sentence.",
                        ),
                        "reference": serializers.CharField(
                            required=False, help_text="Quote this to support."
                        ),
                    },
                )
            },
        ),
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


# --- a teacher's own tags, and an assignment's tags -----------------------------

SUBJECT_ID = "0b8f3a52-0000-4000-8000-000000000001"
UNIT_ID = "0b8f3a52-0000-4000-8000-000000000002"
OTHER_UNIT_ID = "0b8f3a52-0000-4000-8000-000000000003"
LESSON_TAG_ID = "0b8f3a52-0000-4000-8000-000000000004"
NEW_TAG_ID = "0b8f3a52-0000-4000-8000-000000000005"
LESSON_ID = "5c1d7e90-0000-4000-8000-000000000001"
ASSIGNMENT_ID = "9e42b6d1-0000-4000-8000-000000000001"
UNKNOWN_ID = "ffffffff-0000-4000-8000-000000000000"
EXAMPLE_REFERENCE = "7e1c0a52-0000-4000-8000-0000000000aa"
EXAMPLE_HOST = "https://api.example.com"

UNAUTHENTICATED = "Please sign in to continue."
NOT_A_TEACHER = "You must be a teacher to access this endpoint."
ITEM_NOT_FOUND = "We couldn't find that item. It may have been deleted."
ASSIGNMENT_NOT_FOUND = "We couldn't find that assignment. It may have been deleted."


class Example(NamedTuple):
    """One documented request and the whole reply it gets. `who` is the
    caller: the teacher, a student or nobody (signed out)."""

    method: str
    path: str
    body: Any
    status: int
    reply: Any
    who: str = "teacher"


def _tag(pk, tag_type, name, lesson_id=None, **extra):
    return {
        "id": pk,
        "tag_type": tag_type,
        "name": name,
        "lesson_id": lesson_id,
        **extra,
    }


def _ok(data):
    return {"success": True, "message": "Request Successful", "data": data}


def _plain(message, fields=None):
    """A refusal without a reason code."""
    return {
        "success": False,
        "message": message,
        "error": {"field_errors": fields or {"detail": message}},
    }


def _coded(code, display=None, **params):
    error = CodedError(code, params=params, display=display)
    body = coded_body(error.reason_code, error.params, str(error), error.remediation)
    body["reference"] = EXAMPLE_REFERENCE
    return {"success": False, "message": str(error), "error": {"field_errors": body}}


SUBJECT = _tag(SUBJECT_ID, "SUBJECT", "Biology")
UNIT = _tag(UNIT_ID, "UNIT", "Cells")
OTHER_UNIT = _tag(OTHER_UNIT_ID, "UNIT", "Genetics")
LESSON_TAG = _tag(LESSON_TAG_ID, "LESSON", "Equivalent fractions", LESSON_ID)

_BAD_TYPE = _plain(
    'Tag type: "TOPIC" is not a valid choice.',
    {"tag_type": ['"TOPIC" is not a valid choice.']},
)
_CHANGED = _coded("TAG_CHANGED_SINCE_CHECK")
_TAG = f"tags/{UNIT_ID}"
_MERGE = f"{_TAG}/merge"
_SET = f"assignments/{ASSIGNMENT_ID}/tags"


def _signed_out_or_student(method, path, body=None):
    return {
        "Signed out": Example(
            method, path, body, 401, _plain(UNAUTHENTICATED), "nobody"
        ),
        "Not a teacher": Example(
            method, path, body, 403, _plain(NOT_A_TEACHER), "student"
        ),
    }


def _page(rows, count, following=None):
    return _ok({"count": count, "next": following, "previous": None, "results": rows})


#: operation -> example name -> Example.
EXAMPLES: dict[str, dict[str, Example]] = {
    "list": {
        "First page": Example(
            "get",
            "tags?page_size=3",
            None,
            200,
            _page(
                [
                    {**SUBJECT, "usage_count": 3},
                    {**UNIT, "usage_count": 2},
                    {**LESSON_TAG, "usage_count": 1},
                ],
                4,
                f"{EXAMPLE_HOST}/api/v1/tags?page=2&page_size=3",
            ),
        ),
        "Suggestions (tag_type=UNIT, q=ce)": Example(
            "get",
            "tags?tag_type=UNIT&q=ce",
            None,
            200,
            _page([{**UNIT, "usage_count": 2}], 1),
        ),
        "No match": Example("get", "tags?q=zzz", None, 200, _page([], 0)),
        "Unknown tag_type": Example("get", "tags?tag_type=TOPIC", None, 400, _BAD_TYPE),
        "Page past the end": Example(
            "get", "tags?page=9", None, 404, _plain("Invalid page.")
        ),
        **_signed_out_or_student("get", "tags"),
    },
    "create": {
        "New Unit tag": Example(
            "post",
            "tags",
            {"tag_type": "UNIT", "name": "Photosynthesis"},
            201,
            _ok(_tag(NEW_TAG_ID, "UNIT", "Photosynthesis")),
        ),
        "Name already used (the existing tag)": Example(
            "post", "tags", {"tag_type": "UNIT", "name": " cells "}, 200, _ok(UNIT)
        ),
        "Lesson already has a tag (the existing tag)": Example(
            "post",
            "tags",
            {"tag_type": "LESSON", "lesson_id": LESSON_ID},
            200,
            _ok(LESSON_TAG),
        ),
        "No name": Example(
            "post", "tags", {"tag_type": "UNIT"}, 400, _coded("TAG_NAME_MISSING")
        ),
        "Name too long": Example(
            "post",
            "tags",
            {"tag_type": "UNIT", "name": "x" * 101},
            400,
            _coded("TAG_NAME_TOO_LONG"),
        ),
        "Unknown tag_type": Example(
            "post", "tags", {"tag_type": "TOPIC", "name": "Cells"}, 400, _BAD_TYPE
        ),
        "LESSON without lesson_id": Example(
            "post",
            "tags",
            {"tag_type": "LESSON"},
            400,
            _plain(
                "Lesson id: This field is required.",
                {"lesson_id": ["This field is required."]},
            ),
        ),
        "Lesson not found": Example(
            "post",
            "tags",
            {"tag_type": "LESSON", "lesson_id": UNKNOWN_ID},
            404,
            _plain(ITEM_NOT_FOUND),
        ),
        **_signed_out_or_student("post", "tags"),
    },
    "rename": {
        "Renamed": Example(
            "patch",
            _TAG,
            {"name": "Cell biology"},
            200,
            _ok({**UNIT, "name": "Cell biology"}),
        ),
        "Name taken": Example(
            "patch",
            _TAG,
            {"name": "genetics"},
            400,
            _coded(
                "TAG_NAME_TAKEN",
                display={"tag_type": TagType.UNIT.label},
                tag_type="UNIT",
                name="Genetics",
            ),
        ),
        "Lesson tag": Example(
            "patch",
            f"tags/{LESSON_TAG_ID}",
            {"name": "Fractions"},
            400,
            _coded("LESSON_TAG_RENAME_NOT_ALLOWED"),
        ),
        "No name": Example("patch", _TAG, {}, 400, _coded("TAG_NAME_MISSING")),
        "Name too long": Example(
            "patch", _TAG, {"name": "x" * 101}, 400, _coded("TAG_NAME_TOO_LONG")
        ),
        "Tag not found": Example(
            "patch",
            f"tags/{UNKNOWN_ID}",
            {"name": "Cells"},
            404,
            _plain(ITEM_NOT_FOUND),
        ),
        **_signed_out_or_student("patch", _TAG),
    },
    "impact": {
        "On 2 items": Example(
            "get", f"{_TAG}/impact", None, 200, _ok({"affected_count": 2})
        ),
        "Tag not found": Example(
            "get", f"tags/{UNKNOWN_ID}/impact", None, 404, _plain(ITEM_NOT_FOUND)
        ),
        **_signed_out_or_student("get", f"{_TAG}/impact"),
    },
    "delete": {
        "Deleted": Example("delete", f"{_TAG}?expected_count=2", None, 204, None),
        "No expected_count": Example(
            "delete",
            _TAG,
            None,
            400,
            _plain(
                "Enter expected count.",
                {"expected_count": ["This field is required."]},
            ),
        ),
        "The count changed": Example(
            "delete", f"{_TAG}?expected_count=1", None, 409, _CHANGED
        ),
        "Tag not found": Example(
            "delete",
            f"tags/{UNKNOWN_ID}?expected_count=0",
            None,
            404,
            _plain(ITEM_NOT_FOUND),
        ),
        **_signed_out_or_student("delete", f"{_TAG}?expected_count=2"),
    },
    "merge": {
        "Merged": Example(
            "post",
            _MERGE,
            {"into_tag_id": OTHER_UNIT_ID, "expected_count": 2},
            200,
            _ok({"affected_count": 2, "tag": OTHER_UNIT}),
        ),
        "Merged into itself": Example(
            "post",
            _MERGE,
            {"into_tag_id": UNIT_ID, "expected_count": 2},
            400,
            _coded("TAG_MERGE_SAME"),
        ),
        "Types differ": Example(
            "post",
            _MERGE,
            {"into_tag_id": SUBJECT_ID, "expected_count": 2},
            400,
            _coded("TAG_MERGE_TYPE_MISMATCH"),
        ),
        "The count changed": Example(
            "post",
            _MERGE,
            {"into_tag_id": OTHER_UNIT_ID, "expected_count": 1},
            409,
            _CHANGED,
        ),
        "Tag not found": Example(
            "post",
            _MERGE,
            {"into_tag_id": UNKNOWN_ID, "expected_count": 2},
            404,
            _plain(ITEM_NOT_FOUND),
        ),
        **_signed_out_or_student("post", _MERGE),
    },
    "set": {
        "Two tags": Example(
            "put",
            _SET,
            {"tag_ids": [UNIT_ID, SUBJECT_ID]},
            200,
            _ok({"tags": [UNIT, SUBJECT]}),
        ),
        "Remove every tag": Example(
            "put", _SET, {"tag_ids": []}, 200, _ok({"tags": []})
        ),
        "Too many tags": Example(
            "put",
            _SET,
            {"tag_ids": [UNIT_ID] * (MAX_TAGS_PER_ASSIGNMENT + 1)},
            400,
            _coded("TOO_MANY_TAGS"),
        ),
        "No tag_ids": Example(
            "put",
            _SET,
            {},
            400,
            _plain("Enter tag ids.", {"tag_ids": ["This field is required."]}),
        ),
        "Tag not found (nothing is changed)": Example(
            "put",
            _SET,
            {"tag_ids": [UNIT_ID, UNKNOWN_ID]},
            404,
            _plain(ITEM_NOT_FOUND),
        ),
        "Assignment not found": Example(
            "put",
            f"assignments/{UNKNOWN_ID}/tags",
            {"tag_ids": []},
            404,
            _plain(ASSIGNMENT_NOT_FOUND),
        ),
        **_signed_out_or_student("put", _SET, {"tag_ids": []}),
    },
}


def _replies(operation, described):
    """`described`: status -> (schema, description). Adds each status's
    examples, and the 401 and 403 every teacher route shares."""
    described = {
        **described,
        401: (ERROR_BODY, "Not signed in, or the sign-in has expired."),
        403: (ERROR_BODY, "Signed in, but not as a teacher."),
    }
    return {
        status: OpenApiResponse(
            schema,
            description=text,
            examples=[
                OpenApiExample(name, value=example.reply)
                for name, example in EXAMPLES[operation].items()
                if example.status == status and example.reply is not None
            ],
        )
        for status, (schema, text) in described.items()
    }


def _requests(operation):
    """The bodies of the examples that succeed, as request examples."""
    return [
        OpenApiExample(name, value=example.body, request_only=True)
        for name, example in EXAMPLES[operation].items()
        if example.status < 300
    ]


TEACHER_TAG_BODY = inline_serializer(
    "TagBody",
    {
        "tag_type": serializers.ChoiceField(
            choices=TagType.choices, help_text="The type can't be changed later."
        ),
        "name": serializers.CharField(
            required=False,
            help_text="Required for SUBJECT and UNIT, up to 100 characters. "
            "Ignored for LESSON.",
        ),
        "lesson_id": serializers.UUIDField(
            required=False,
            help_text="Required for LESSON: a lesson the teacher can read. "
            "Not used for SUBJECT and UNIT.",
        ),
    },
)
TEACHER_RENAME_BODY = inline_serializer(
    "TagRenameBody",
    {"name": serializers.CharField(help_text="The new name, up to 100 characters.")},
)
TEACHER_IMPACT_REPLY = inline_serializer(
    "TagImpact",
    {
        "affected_count": serializers.IntegerField(
            help_text="How many items have this tag."
        )
    },
)
ASSIGNMENT_TAGS_REPLY = inline_serializer(
    "AssignmentTagsReply", {"tags": TagSerializer(many=True)}
)


@extend_schema_serializer(many=False)  # the page itself, not a list of pages
class TagPageSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Tags on all pages together.")
    next = serializers.URLField(
        allow_null=True, help_text="The next page, or null on the last one."
    )
    previous = serializers.URLField(
        allow_null=True, help_text="The previous page, or null on the first one."
    )
    results = TagListSerializer(many=True)


TAG_ID = OpenApiParameter(
    "id", OpenApiTypes.UUID, OpenApiParameter.PATH, description="The tag's id."
)
LIST_QUERY = [
    OpenApiParameter(
        "tag_type",
        OpenApiTypes.STR,
        enum=TagType.values,
        description="Only tags of this type. Leave it out for all types.",
    ),
    OpenApiParameter(
        "q",
        OpenApiTypes.STR,
        description="Only tags whose name **starts with** this text, for "
        "suggestions while typing. Capitals and extra spaces don't matter: "
        '"ce" finds "Cells", "ells" doesn\'t. Blank is the same as leaving it out.',
    ),
    OpenApiParameter(
        "page", OpenApiTypes.INT, description="The page number, from 1 (the default)."
    ),
    OpenApiParameter(
        "page_size",
        OpenApiTypes.INT,
        description="Tags per page: 20 by default, 100 at most.",
    ),
]
_TAG_MISSING = (ERROR_BODY, "No such tag, or it isn't this teacher's.")
_COUNT_CHANGED = (
    ERROR_BODY,
    "`TAG_CHANGED_SINCE_CHECK`: the number of items with this tag is no longer "
    "`expected_count`. Nothing was changed. Call impact again, show the new "
    "count and ask again.",
)

TEACHER = {
    "list": extend_schema(
        tags=[TAG],
        summary="List or search your tags",
        description="The teacher's own tags, most used first, then by name. Use "
        "it for a tag list, and with `q` for suggestions while typing. "
        "`usage_count` is how many items have the tag.",
        parameters=LIST_QUERY,
        responses=_replies(
            "list",
            {
                200: (
                    TagPageSerializer,
                    "One page of tags. No match is an empty page.",
                ),
                400: (ERROR_BODY, "`tag_type` isn't one of the three types."),
                404: (ERROR_BODY, "There is no such page."),
            },
        ),
    ),
    "create": extend_schema(
        tags=[TAG],
        summary="Create a tag, or get the existing one",
        description="Returns the teacher's tag of this type and name: **201** "
        "if it was created, **200** if the teacher already had it. Both have "
        "the same body, so use the returned `id` either way. Names match "
        "whatever their capitals and extra spaces, and the first spelling is "
        "kept. The same name can be used once per type.\n\n"
        "For a `LESSON` tag send `lesson_id` instead of `name`. Its name is "
        "the lesson's title and follows it when the lesson is renamed.",
        request=TEACHER_TAG_BODY,
        examples=_requests("create"),
        responses=_replies(
            "create",
            {
                200: (TagSerializer, "The teacher already had this tag."),
                201: (TagSerializer, "The tag was created."),
                400: (
                    ERROR_BODY,
                    "`TAG_NAME_MISSING`, `TAG_NAME_TOO_LONG`, or a missing or "
                    "invalid `tag_type` or `lesson_id` (no reason code).",
                ),
                404: (ERROR_BODY, "No such lesson, or the teacher can't read it."),
            },
        ),
    ),
    "rename": extend_schema(
        tags=[TAG],
        summary="Rename a tag",
        description="The new name shows on every item that has the tag. Only "
        "the name can be changed, not the type. If the teacher already has a "
        "tag of this type with that name, the rename is refused: use merge to "
        "join the two. A Lesson tag can't be renamed; rename its lesson.",
        parameters=[TAG_ID],
        request=TEACHER_RENAME_BODY,
        examples=_requests("rename"),
        responses=_replies(
            "rename",
            {
                200: (TagSerializer, "The renamed tag."),
                400: (
                    ERROR_BODY,
                    "`TAG_NAME_TAKEN` (`params` has the other tag's `tag_type` "
                    "and `name`), `LESSON_TAG_RENAME_NOT_ALLOWED`, "
                    "`TAG_NAME_MISSING` or `TAG_NAME_TOO_LONG`.",
                ),
                404: _TAG_MISSING,
            },
        ),
    ),
    "impact": extend_schema(
        tags=[TAG],
        summary="Count the items that have a tag",
        description="Call this before a delete or a merge. Show "
        "`affected_count` in the confirmation, then send it as "
        "`expected_count`. Changes nothing.",
        parameters=[TAG_ID],
        responses=_replies(
            "impact",
            {200: (TEACHER_IMPACT_REPLY, "The count."), 404: _TAG_MISSING},
        ),
    ),
    "delete": extend_schema(
        tags=[TAG],
        summary="Delete a tag",
        description="Deletes the tag and takes it off every item that has it. "
        "The items themselves are never deleted. `expected_count` is "
        "**required**: it is the `affected_count` from "
        "`GET /tags/{id}/impact`, so the teacher only confirms what they saw. "
        "A tag on no items is deleted with `expected_count=0`.",
        parameters=[
            TAG_ID,
            OpenApiParameter(
                "expected_count",
                {"type": "integer", "minimum": 0},
                required=True,
                description="The `affected_count` from `GET /tags/{id}/impact`.",
            ),
        ],
        responses=_replies(
            "delete",
            {
                204: (None, "Deleted. The reply has no body."),
                400: (
                    ERROR_BODY,
                    "`expected_count` is missing or isn't a whole number from 0 "
                    "up (no reason code).",
                ),
                404: _TAG_MISSING,
                409: _COUNT_CHANGED,
            },
        ),
    ),
    "merge": extend_schema(
        tags=[TAG],
        summary="Merge one of your tags into another",
        description="The tag in the URL is merged into `into_tag_id`, another "
        "of the teacher's own tags of the same type. Every item that has the "
        "first tag gets the second one instead (an item with both keeps one), "
        "and the first tag is deleted. `expected_count` is the "
        "`affected_count` from `GET /tags/{id}/impact` for the tag in the URL.",
        parameters=[TAG_ID],
        request=MergeSerializer,
        examples=_requests("merge"),
        responses=_replies(
            "merge",
            {
                200: (
                    MERGE_REPLY,
                    "`affected_count` is how many items had the merged tag; "
                    "`tag` is the one that was kept.",
                ),
                400: (
                    ERROR_BODY,
                    "`TAG_MERGE_SAME`, `TAG_MERGE_TYPE_MISMATCH`, or a missing "
                    "or invalid field (no reason code).",
                ),
                404: (ERROR_BODY, "Either tag doesn't exist or isn't this teacher's."),
                409: _COUNT_CHANGED,
            },
        ),
    ),
}

ASSIGNMENT_TAGS = extend_schema(
    tags=[TAG],
    summary="Set an assignment's tags",
    description="Replaces **all** the assignment's tags with `tag_ids`: send "
    "every tag it should have, including the ones it has already. An empty "
    f"list removes them all. Up to {MAX_TAGS_PER_ASSIGNMENT} tags, of any type. "
    "All or nothing: if one tag can't be used, nothing changes. Only the "
    "course's own teacher can do this, with their own tags; a tag made by "
    "`POST /tags` can be used straight away.",
    parameters=[
        OpenApiParameter(
            "id",
            OpenApiTypes.UUID,
            OpenApiParameter.PATH,
            description="The assignment's id.",
        )
    ],
    request=AssignmentTagsSerializer,
    examples=_requests("set"),
    responses=_replies(
        "set",
        {
            200: (
                ASSIGNMENT_TAGS_REPLY,
                "The assignment's tags now, in the order they were sent.",
            ),
            400: (
                ERROR_BODY,
                "`TOO_MANY_TAGS`, or `tag_ids` is missing or has an invalid id "
                "(no reason code).",
            ),
            404: (
                ERROR_BODY,
                "No such assignment, or it isn't in one of this teacher's own "
                "courses; or one of the tags doesn't exist, isn't this "
                "teacher's, or is a new Lesson tag whose lesson the teacher "
                "can no longer read.",
            ),
        },
    ),
)
