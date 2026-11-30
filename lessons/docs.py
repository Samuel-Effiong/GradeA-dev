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

from .serializers import LessonListSerializer, LessonSerializer, LessonUpdateSerializer

TAG = "Lessons"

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
IF_MATCH = OpenApiParameter(
    "If-Match",
    OpenApiTypes.STR,
    OpenApiParameter.HEADER,
    required=True,
    description='The ETag of the version being saved, e.g. "3".',
)

LESSON_VIEWS = {
    "list": extend_schema(
        tags=[TAG],
        summary="List my lessons",
        description="The teacher's own lessons, most recently edited first. "
        "Rows have no content.",
        responses={200: LessonListSerializer(many=True), 403: FORBIDDEN},
    ),
    "retrieve": extend_schema(
        tags=[TAG],
        summary="Read a lesson",
        description="The lesson with its content and tags. The ETag header "
        "holds its version, for If-Match on save.",
        responses={200: LessonSerializer, 403: FORBIDDEN, 404: NOT_FOUND},
    ),
    "partial_update": extend_schema(
        tags=[TAG],
        summary="Save a lesson",
        description="Change the title, content, status, grade level or tags. "
        "If-Match must name the version the edit was made from: an older one "
        "is 412 LESSON_EDIT_CONFLICT (who saved last, and when), none is 428 "
        "LESSON_VERSION_REQUIRED. Owner, version and source cannot be changed.",
        parameters=[IF_MATCH],
        request=LessonUpdateSerializer,
        responses={
            200: LessonSerializer,
            400: OpenApiResponse(ERROR_BODY, description="A field is not valid."),
            403: FORBIDDEN,
            404: NOT_FOUND,
            412: OpenApiResponse(ERROR_BODY, description="LESSON_EDIT_CONFLICT"),
            428: OpenApiResponse(ERROR_BODY, description="LESSON_VERSION_REQUIRED"),
        },
    ),
    "destroy": extend_schema(
        tags=[TAG],
        summary="Delete a lesson",
        description="Deletes the lesson and its tag links; never a tag.",
        responses={204: None, 403: FORBIDDEN, 404: NOT_FOUND},
    ),
    "copy": extend_schema(
        tags=[TAG],
        summary="Copy a lesson",
        description="A deep copy into the teacher's own lessons: a draft at "
        'version 1, titled "<title> (copy)", with the same tags. No credits.',
        request=None,
        responses={
            201: LessonSerializer,
            403: FORBIDDEN,
            404: NOT_FOUND,
            409: OpenApiResponse(ERROR_BODY, description="LESSON_LIMIT_REACHED"),
        },
    ),
}
