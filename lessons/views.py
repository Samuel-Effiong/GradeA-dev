"""D/F2: the lesson API (plan §4). S1: a teacher's own lessons; S6: the
department lessons a live member may see, on the same routes (the school
admin's routes are lessons.department_views).

Dark while LESSONS_ENABLED is off: every route answers exactly what an
unknown URL answers (AutoGrader.handlers.json_404), from `dispatch()`,
before authentication or permissions run. With it on, teachers only (403
otherwise). Who may read or change a lesson is `lessons.access`; anything
else is the house 404, the same bytes as a missing lesson.

A lesson is created by the upload (S2) and AI (S4) paths, not here. A save
is PATCH with `If-Match: "<version>"` (the ETag of GET): a save from an old
version is 412 with W6, one without If-Match is 428 with W7 (Q9 A).
"""

from typing import TYPE_CHECKING

from django.conf import settings
from django.http import Http404
from drf_spectacular.utils import extend_schema_view
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from AutoGrader.handlers import json_404
from AutoGrader.reason_codes import CodedError
from classrooms.permissions import IsTeacher

from . import access, docs, service
from .models import LessonVersion
from .search import search_lessons
from .serializers import (
    LessonListSerializer,
    LessonSearchQuerySerializer,
    LessonSearchRowSerializer,
    LessonSerializer,
    LessonUpdateSerializer,
    LessonVersionListSerializer,
    LessonVersionSerializer,
)

if TYPE_CHECKING:
    _ViewBase = APIView
else:
    _ViewBase = object


class DarkUntilEnabled(_ViewBase):
    """While LESSONS_ENABLED is off, answer as an unknown URL does."""

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, "LESSONS_ENABLED", False):
            return json_404(request)
        return super().dispatch(request, *args, **kwargs)


def _etag(lesson):
    return '"%d"' % lesson.version


class DeleteQuerySerializer(serializers.Serializer):
    """C3 (FR-C-03): the LESSON_IN_USE count the deleter was shown, to
    confirm a delete that removes the lesson's Lesson tags."""

    expected_tag_count = serializers.IntegerField(min_value=0, required=False)


def expected_tag_count(request):
    query = DeleteQuerySerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    return query.validated_data.get("expected_tag_count")


def _expected_version(request):
    """The version named by If-Match, or 428 (W7) without one. A value
    that is not a version can match nothing: 412 against the current row."""
    raw = request.headers.get("If-Match")
    if raw is None or not raw.strip():
        raise CodedError("LESSON_VERSION_REQUIRED")
    value = raw.strip()
    if value.startswith("W/"):
        value = value[2:]
    value = value.strip('"')
    try:
        return int(value)
    except ValueError:
        return -1


def save_from_request(request, lesson):
    """PATCH: If-Match, the tag-count bound, the body, then the service."""
    expected = _expected_version(request)
    raw_ids = request.data.get("tag_ids") if hasattr(request.data, "get") else None
    if isinstance(raw_ids, list) and len(raw_ids) > service.MAX_TAGS_PER_LESSON:
        # Before parsing, so 10,000 ids cost nothing.
        raise CodedError("LESSON_TOO_MANY_TAGS")
    body = LessonUpdateSerializer(data=request.data, partial=True)
    body.is_valid(raise_exception=True)
    saved = service.update_lesson(
        lesson, request.user, expected_version=expected, **body.validated_data
    )
    return _with_etag(saved)


def _with_etag(lesson, response_status=status.HTTP_200_OK):
    response = Response(LessonSerializer(lesson).data, status=response_status)
    response["ETag"] = _etag(lesson)
    return response


@extend_schema_view(**docs.LESSON_VIEWS)
class LessonViewSet(
    DarkUntilEnabled,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = (IsTeacher,)
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"
    serializer_class = LessonListSerializer

    def get_queryset(self):
        return access.own_lessons(self.request.user).order_by("-last_edited_at", "id")

    def retrieve(self, request, pk=None):
        return _with_etag(access.readable_lesson(request.user, pk))

    def partial_update(self, request, pk=None):
        return save_from_request(request, access.editable_lesson(request.user, pk))

    def destroy(self, request, pk=None):
        lesson = access.editable_lesson(request.user, pk)
        service.delete_lesson(
            lesson, request.user, expected_tag_count=expected_tag_count(request)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def copy(self, request, pk=None):
        """A deep copy, as a draft (BE-D-06): into the teacher's own lessons,
        or with `department_id` into that department (Q1 A, sharing)."""
        source = access.readable_lesson(request.user, pk)
        department_id = (
            request.data.get("department_id") if hasattr(request.data, "get") else None
        )
        owner = (
            access.member_department(request.user, department_id)
            if department_id
            else None
        )
        copy = service.copy_lesson(source, request.user, owner=owner)
        return _with_etag(copy, status.HTTP_201_CREATED)


class LessonSearchView(DarkUntilEnabled, GenericAPIView):
    """GET /lessons/search (S3): the caller's own and department lessons,
    filtered; see lessons.search."""

    permission_classes = (IsTeacher,)
    serializer_class = LessonSearchRowSerializer
    query_serializer: type[serializers.Serializer] = LessonSearchQuerySerializer

    def search(self, request, filters):
        """The rows for the validated `filters` (the admin's route narrows
        them to one department)."""
        return search_lessons(request.user, **filters)

    @docs.SEARCH
    def get(self, request, **kwargs):
        params = self.query_serializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        found = self.search(request, params.validated_data)
        page = self.paginate_queryset(found)
        rows = page if page is not None else found
        context = {"q": params.validated_data.get("q")}
        data = LessonSearchRowSerializer(rows, many=True, context=context).data
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)


# --- S9: version history ------------------------------------------------------


def _version_number(number):
    """A path's version number, or the house 404 (the same body as a
    missing lesson, never a URL error)."""
    try:
        value = int(number)
    except (TypeError, ValueError):
        raise Http404(access.NOT_FOUND) from None
    if value < 1:
        raise Http404(access.NOT_FOUND)
    return value


class _VersionBase(DarkUntilEnabled, GenericAPIView):
    """Reading follows the lesson's read rule, restoring its write rule
    (checked inside the save). Subclasses say how the lesson is found."""

    permission_classes = (IsTeacher,)

    def lesson(self, request, **kwargs):
        return access.readable_lesson(request.user, kwargs["pk"])


class _VersionListBase(_VersionBase):
    serializer_class = LessonVersionListSerializer

    def get(self, request, **kwargs):
        lesson = self.lesson(request, **kwargs)
        queryset = LessonVersion.objects.filter(lesson=lesson).order_by("-number")
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else queryset
        data = LessonVersionListSerializer(rows, many=True).data
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)


class _VersionDetailBase(_VersionBase):
    serializer_class = LessonVersionSerializer

    def get(self, request, **kwargs):
        lesson = self.lesson(request, **kwargs)
        found = LessonVersion.objects.filter(
            lesson=lesson, number=_version_number(kwargs["number"])
        ).first()
        if found is None:
            raise Http404(access.NOT_FOUND)
        return Response(LessonVersionSerializer(found).data)


class _VersionRestoreBase(_VersionBase):
    serializer_class = LessonSerializer

    def post(self, request, **kwargs):
        number = _version_number(kwargs["number"])
        lesson = self.lesson(request, **kwargs)
        expected = _expected_version(request)
        saved = service.restore_lesson(
            lesson, request.user, number, expected_version=expected
        )
        return _with_etag(saved)


class LessonVersionListView(_VersionListBase):
    @docs.VERSION_LIST
    def get(self, request, **kwargs):
        return super().get(request, **kwargs)


class LessonVersionDetailView(_VersionDetailBase):
    @docs.VERSION_DETAIL
    def get(self, request, **kwargs):
        return super().get(request, **kwargs)


class LessonVersionRestoreView(_VersionRestoreBase):
    @docs.VERSION_RESTORE
    def post(self, request, **kwargs):
        return super().post(request, **kwargs)
