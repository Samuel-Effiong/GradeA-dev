"""D/F2 S2: upload a lesson file (BE-D-02, BE-D-03, owner Q2 A).

POST /lessons/upload with one PDF or Word file makes a DRAFT lesson with
source UPLOAD. The file is read here, without AI (`lessons.text_extract`),
and is not kept (Q2 A): only the lesson made from it is. Reading and the
create both run inside the zero-credit scope `lesson.create_upload`.

Pictures are not imported; when a file had some, the reply carries W21 in
`notice` and the count in `pictures_dropped`. The request size cap runs in
`initial()`, before authentication and before the body is read (the shared
`AutoGrader.uploads` rule). Dark while LESSONS_ENABLED is off; teachers only.
"""

import os

from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from AutoGrader import uploads
from billing.zero_credit import register_zero_credit_operations, zero_credit_scope
from classrooms.permissions import IsTeacher

from . import docs, service, wording
from .models import GradeLevel, LessonSource
from .serializers import LessonSerializer
from .text_extract import extract_lesson
from .views import DarkUntilEnabled, _etag

register_zero_credit_operations("lesson.create_upload")


class LessonUploadSerializer(serializers.Serializer):
    file = serializers.FileField(help_text="One PDF or Word (.docx) file.")
    title = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Optional. Without one, the file's name is the title.",
    )
    grade_level = serializers.ChoiceField(
        choices=GradeLevel.choices, required=False, allow_null=True
    )


UPLOAD_REPLY = inline_serializer(
    "LessonUploadReply",
    {
        "lesson": LessonSerializer(help_text="The lesson's fields, at the top level."),
        "pictures_dropped": serializers.IntegerField(
            help_text="How many pictures the file had; none are imported."
        ),
        "notice": serializers.CharField(
            allow_null=True,
            help_text="The sentence to show when pictures_dropped > 0 (W21), "
            "else null.",
        ),
    },
)


def _title_for(given, file_name):
    title = (given or "").strip()
    if title:
        return title
    base = os.path.basename(file_name or "")
    stem = os.path.splitext(base)[0].strip()
    return (stem or base)[: service.MAX_TITLE_LENGTH]


class LessonUploadView(DarkUntilEnabled, APIView):
    permission_classes = (IsTeacher,)
    parser_classes = (MultiPartParser, FormParser)

    def lesson_owner(self, request, **kwargs):
        """The new lesson's owner: None is the teacher themself. The
        department upload routes (S6, lessons.department_views) override it."""
        return None

    def initial(self, request, *args, **kwargs):
        if request.method == "POST":
            uploads.refuse_oversized_upload_request(request)
        super().initial(request, *args, **kwargs)

    @extend_schema(
        tags=[docs.TEACHER_TAG],
        summary="Upload a lesson file (teacher)",
        description="Makes a draft lesson from one PDF or Word file, read "
        "without AI (no credits). Headings, lists, tables, bold and italic "
        "are kept; pictures are not imported (see notice). The file itself "
        "is not kept. Refusals: FILE_EMPTY, FILE_TOO_LARGE (bytes, request, "
        "or PDF pages), FILE_TYPE_UNSUPPORTED (not PDF or Word, decided by "
        "the bytes), FILE_UNREADABLE, LESSON_FILE_NO_TEXT (a scan), "
        "LESSON_TOO_LARGE, LESSON_LIMIT_REACHED. The ETag header holds the "
        "new lesson's version." + docs.CONTENT_READ,
        request={"multipart/form-data": LessonUploadSerializer},
        responses={
            201: UPLOAD_REPLY,
            400: OpenApiResponse(
                docs.ERROR_BODY,
                description="A field is not valid, FILE_EMPTY or LESSON_TOO_LARGE.",
            ),
            403: docs.FORBIDDEN,
            409: OpenApiResponse(docs.ERROR_BODY, description="LESSON_LIMIT_REACHED"),
            413: OpenApiResponse(docs.ERROR_BODY, description="FILE_TOO_LARGE"),
            415: OpenApiResponse(docs.ERROR_BODY, description="FILE_TYPE_UNSUPPORTED"),
            422: OpenApiResponse(
                docs.ERROR_BODY,
                description="FILE_UNREADABLE or LESSON_FILE_NO_TEXT",
            ),
        },
    )
    def post(self, request, **kwargs):
        owner = self.lesson_owner(request, **kwargs)
        body = LessonUploadSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        upload = body.validated_data["file"]
        with zero_credit_scope("lesson.create_upload"):
            extracted = extract_lesson(upload.name, upload.read())
            lesson = service.create_lesson(
                request.user,
                title=_title_for(body.validated_data.get("title"), upload.name),
                content=extracted.content,
                source=LessonSource.UPLOAD,
                owner=owner,
                grade_level=body.validated_data.get("grade_level"),
            )
        reply = dict(LessonSerializer(lesson).data)
        reply["pictures_dropped"] = extracted.pictures_dropped
        reply["notice"] = (
            wording.PICTURES_NOT_IMPORTED if extracted.pictures_dropped else None
        )
        response = Response(reply, status=status.HTTP_201_CREATED)
        response["ETag"] = _etag(lesson)
        return response
