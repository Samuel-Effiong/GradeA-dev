"""API documentation for the lesson routes (drf-spectacular). Docs only:
nothing here is read at request time."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers

from .serializers import (
    AdminLessonSearchQuerySerializer,
    LessonGenerateEstimateSerializer,
    LessonGenerateSerializer,
    LessonGenerateStartedSerializer,
    LessonListSerializer,
    LessonSearchQuerySerializer,
    LessonSearchRowSerializer,
    LessonSerializer,
    LessonUpdateSerializer,
    LessonVersionListSerializer,
    LessonVersionSerializer,
)

#: The Swagger groups, by who calls the routes (owner, 2 Dec 2026).
TEACHER_TAG = "Lessons: my lessons (teacher)"
MEMBER_TAG = "Lessons: department (members)"
ADMIN_TAG = "Lessons: department (school admin)"

ERROR_BODY = inline_serializer(
    "LessonError",
    {
        "error": serializers.CharField(help_text="The one sentence to show."),
        "reason_code": serializers.CharField(help_text="Stable UPPER_SNAKE code."),
        "params": serializers.DictField(help_text="Whitelisted scalar values."),
    },
)
NOT_FOUND = OpenApiResponse(
    ERROR_BODY,
    description="No such lesson, or one the teacher may not read (the same answer).",
)
FORBIDDEN = OpenApiResponse(ERROR_BODY, description="Not a teacher.")
RESTRICTED = OpenApiResponse(
    ERROR_BODY,
    description="Not a teacher; or, on a department lesson, "
    "DEPARTMENT_EDIT_RESTRICTED (editing is off for you in this department).",
)
DELETE_REFUSED = OpenApiResponse(
    ERROR_BODY,
    description="Not a teacher; DEPARTMENT_EDIT_RESTRICTED; or "
    "LESSON_DELETE_NOT_ALLOWED (a department lesson is deleted by the teacher "
    "who added it or the school admin).",
)
EXPECTED_TAG_COUNT = OpenApiParameter(
    "expected_tag_count",
    OpenApiTypes.INT,
    location=OpenApiParameter.QUERY,
    required=False,
    description="C3: the affected_count of an earlier LESSON_IN_USE reply. "
    "Confirms a delete that also removes the lesson's Lesson tags from that "
    "many items (the items stay). A count that no longer matches is "
    "TAG_CHANGED_SINCE_CHECK (409).",
)
IN_USE = OpenApiResponse(
    ERROR_BODY,
    description="LESSON_IN_USE: the lesson is the Lesson tag on items "
    "(params.affected_count, a number only); send the delete again with "
    "expected_tag_count. Or TAG_CHANGED_SINCE_CHECK: the count changed.",
)
CONTENT_READ = " content is text: the document as a JSON string."
CONTENT_SAVE = (
    " content may be sent as text (a JSON string, as a read sends it) or as "
    "the document object; the reply always has text."
)
DEPARTMENT_NOTE = (
    " A department lesson is reachable here by the department's live members "
    "(a draft by its author only)."
)
IF_MATCH = OpenApiParameter(
    "If-Match",
    OpenApiTypes.STR,
    OpenApiParameter.HEADER,
    required=True,
    description='The ETag of the version being saved, e.g. "3".',
)

LESSON_VIEWS = {
    "list": extend_schema(
        tags=[TEACHER_TAG],
        summary="List my lessons (teacher)",
        description="The teacher's own lessons, most recently edited first. "
        "Rows have no content.",
        responses={200: LessonListSerializer(many=True), 403: FORBIDDEN},
    ),
    "retrieve": extend_schema(
        tags=[TEACHER_TAG],
        summary="Read a lesson (teacher)",
        description="The lesson with its content and tags. The ETag header "
        "holds its version, for If-Match on save." + CONTENT_READ + DEPARTMENT_NOTE,
        responses={200: LessonSerializer, 403: FORBIDDEN, 404: NOT_FOUND},
    ),
    "partial_update": extend_schema(
        tags=[TEACHER_TAG],
        summary="Save a lesson (teacher)",
        description="Change the title, content, status, grade level or tags. "
        "If-Match must name the version the edit was made from: an older one "
        "is 412 LESSON_EDIT_CONFLICT (who saved last, and when), none is 428 "
        "LESSON_VERSION_REQUIRED. Owner, version and source cannot be changed."
        + CONTENT_SAVE
        + DEPARTMENT_NOTE,
        parameters=[IF_MATCH],
        request=LessonUpdateSerializer,
        responses={
            200: LessonSerializer,
            400: OpenApiResponse(ERROR_BODY, description="A field is not valid."),
            403: RESTRICTED,
            404: NOT_FOUND,
            412: OpenApiResponse(ERROR_BODY, description="LESSON_EDIT_CONFLICT"),
            428: OpenApiResponse(ERROR_BODY, description="LESSON_VERSION_REQUIRED"),
        },
    ),
    "destroy": extend_schema(
        tags=[TEACHER_TAG],
        summary="Delete a lesson (teacher)",
        description="Deletes the lesson and its tag links; never a Subject or "
        "Unit tag. While the lesson is a Lesson tag on items (in any teacher's "
        "work), the first delete is 409 LESSON_IN_USE with the count; the "
        "delete with expected_tag_count removes those tags too." + DEPARTMENT_NOTE,
        parameters=[EXPECTED_TAG_COUNT],
        responses={204: None, 403: DELETE_REFUSED, 404: NOT_FOUND, 409: IN_USE},
    ),
    "copy": extend_schema(
        tags=[TEACHER_TAG],
        summary="Copy a lesson (teacher)",
        description="A deep copy into the teacher's own lessons: a draft at "
        'version 1, titled "<title> (copy)", with the same tags. No credits. '
        "With department_id, the copy goes to that department instead "
        "(sharing; tags are matched by name in the department)." + CONTENT_READ,
        request=inline_serializer(
            "LessonCopyRequest",
            {
                "department_id": serializers.UUIDField(
                    required=False,
                    help_text="Optional: a department you are a member of.",
                )
            },
        ),
        responses={
            201: LessonSerializer,
            403: RESTRICTED,
            404: NOT_FOUND,
            409: OpenApiResponse(ERROR_BODY, description="LESSON_LIMIT_REACHED"),
        },
    ),
}


SEARCH = extend_schema(
    tags=[TEACHER_TAG],
    summary="Search lessons (teacher)",
    description="Your own lessons and your departments' (published ones, and "
    "your own drafts), filtered. q finds words in the title or the lesson "
    "text (titles rank first) and parts of a title. Each row says where the "
    "lesson lives (department_id, department_name; null for your own) and "
    "carries a plain-text excerpt. A department you are not a member of is "
    "404.",
    parameters=[LessonSearchQuerySerializer],
    responses={
        200: LessonSearchRowSerializer(many=True),
        400: OpenApiResponse(ERROR_BODY, description="A filter is not valid."),
        403: FORBIDDEN,
        404: NOT_FOUND,
    },
)

ADMIN_SEARCH = extend_schema(
    tags=[ADMIN_TAG],
    summary="Search a department's lessons (school admin)",
    description="The department's published lessons and your own drafts, "
    "filtered as GET /lessons/search filters (no scope or department_id: the "
    "path gives the department). q finds words in the title or the lesson "
    "text (titles rank first) and parts of a title. Each row carries a "
    "plain-text excerpt. A department outside your school is 404.",
    parameters=[AdminLessonSearchQuerySerializer],
    responses={
        200: LessonSearchRowSerializer(many=True),
        400: OpenApiResponse(ERROR_BODY, description="A filter is not valid."),
        403: FORBIDDEN,
        404: NOT_FOUND,
    },
)


# --- S9: version history ------------------------------------------------------

_VERSION_KEPT = (
    " A version is kept when the lesson is made and when a save changes its "
    "title, content or status. History is append-only except the 10-minute "
    "draft replace: a draft save by the same person replaces their last draft "
    "version if that version was first saved less than 10 minutes ago. "
    "Published versions, version 1 and restored versions are never replaced. "
    "Every published version and the last 50 drafts are kept. Version 1 is a "
    "draft, so it can be pruned once 50 newer drafts exist."
)
_VERSION_404 = (
    " Anyone who cannot read the lesson, or an unknown version number: 404, "
    "the same body as a missing lesson."
)


def version_list_doc(tag, summary):
    return extend_schema(
        tags=[tag],
        summary=summary,
        description="The lesson's kept versions, newest first. Rows have no "
        "content." + _VERSION_KEPT + _VERSION_404,
        responses={
            200: LessonVersionListSerializer(many=True),
            403: FORBIDDEN,
            404: NOT_FOUND,
        },
    )


def version_detail_doc(tag, summary):
    return extend_schema(
        tags=[tag],
        summary=summary,
        description="One kept version of the lesson, with its title, content "
        "and status at the time." + CONTENT_READ + _VERSION_404,
        responses={200: LessonVersionSerializer, 403: FORBIDDEN, 404: NOT_FOUND},
    )


def version_restore_doc(tag, summary):
    return extend_schema(
        tags=[tag],
        summary=summary,
        description="Copies the version's title and content into the lesson "
        "as a new version, through the normal save: If-Match must name the "
        "lesson's current version (an older one is 412 LESSON_EDIT_CONFLICT, "
        "none is 428 LESSON_VERSION_REQUIRED). The status stays as it is and "
        "no earlier version changes. No body." + CONTENT_READ + _VERSION_404,
        request=None,
        parameters=[IF_MATCH],
        responses={
            200: LessonSerializer,
            403: RESTRICTED,
            404: NOT_FOUND,
            412: OpenApiResponse(ERROR_BODY, description="LESSON_EDIT_CONFLICT"),
            428: OpenApiResponse(ERROR_BODY, description="LESSON_VERSION_REQUIRED"),
        },
    )


VERSION_LIST = version_list_doc(TEACHER_TAG, "List a lesson's versions (teacher)")
VERSION_DETAIL = version_detail_doc(TEACHER_TAG, "Read a lesson version (teacher)")
VERSION_RESTORE = version_restore_doc(TEACHER_TAG, "Restore a lesson version (teacher)")


# --- create with AI (S4) ----------------------------------------------------------

_FORM = (
    "The form: topic (3-200 characters) and grade_level (K, 1-12 or "
    "HIGHER_ED) are required; subject, duration_minutes (15-180, default 45), "
    "objectives, standards, extra_instructions and reference_lesson_id (a "
    "lesson you can read, sent as a short excerpt) are optional. Pre-fill "
    "grade_level from GET users/settings default_grade_level; each start "
    "saves the chosen grade there. "
)
_PRICE = (
    "estimate, spendable and projected_remaining are display credits (as the "
    "wallet shows them); verdict is SUFFICIENT or INSUFFICIENT. "
)
_STARTED = (
    "202: the lesson is being written. Poll GET tasks/status/{task_id}: when "
    "it is completed, resource_type is lesson and resource_id the new draft "
    "lesson (source AI_GENERATED). A failed task made no lesson and charged "
    "nothing; its error is the sentence to show. "
)
REFUSED = OpenApiResponse(
    ERROR_BODY,
    description="INSUFFICIENT_CREDITS: the estimate does not fit the balance. "
    "Nothing ran.",
)
# Owner, 2 Dec 2026: hidden from the API docs only; the route works as before
# (the text stays as the record of its reply).
GENERATE_ESTIMATE = extend_schema(
    exclude=True,
    tags=[TEACHER_TAG],
    summary="Price a lesson made with AI (teacher)",
    description=_FORM + _PRICE + "Spends nothing and starts nothing.",
    request=LessonGenerateSerializer,
    responses={
        200: LessonGenerateEstimateSerializer,
        400: OpenApiResponse(ERROR_BODY, description="A field is not valid."),
        403: FORBIDDEN,
        404: NOT_FOUND,
    },
)
GENERATE = extend_schema(
    tags=[TEACHER_TAG],
    summary="Create a lesson with AI (teacher)",
    description=_FORM
    + "department_id (optional): a department you may add lessons to; your "
    "own credits pay. " + _PRICE + _STARTED,
    request=LessonGenerateSerializer,
    responses={
        202: LessonGenerateStartedSerializer,
        400: OpenApiResponse(ERROR_BODY, description="A field is not valid."),
        402: REFUSED,
        403: RESTRICTED,
        404: NOT_FOUND,
    },
)
ADMIN_GENERATE = extend_schema(
    tags=[ADMIN_TAG],
    summary="Create a department lesson with AI (school admin)",
    description=_FORM
    + "The lesson is made in this department; your own credits pay. "
    + _PRICE
    + _STARTED,
    request=LessonGenerateSerializer,
    responses={
        202: LessonGenerateStartedSerializer,
        400: OpenApiResponse(ERROR_BODY, description="A field is not valid."),
        402: REFUSED,
        403: FORBIDDEN,
        404: NOT_FOUND,
    },
)
