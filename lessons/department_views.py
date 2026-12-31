"""D/F2 S6: department lesson routes, on F1's two prefixes.

`/departments/{id}/lessons...` for the department's live members,
`/school-admin/departments/{id}/lessons...` for its school's admin. Dark
unless LESSONS_ENABLED and DEPARTMENTS_ENABLED are both on. Members read,
save, copy and download a department lesson on the ordinary /lessons/{pk}
routes (lessons.views); the admin, who has no lessons of their own, does so
here. Who reaches what is `lessons.access`; anyone else gets the house 404.
Q16 B: a draft is listed and reachable for its author alone.
"""

from django.conf import settings
from django.http import Http404
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from AutoGrader.handlers import json_404
from classrooms.permissions import IsTeacher
from departments.views import DepartmentAdminPermission

from . import access, docs, service
from .export_views import LessonDownloadView, download_doc
from .search import search_lessons
from .serializers import (
    AdminLessonSearchQuerySerializer,
    LessonListSerializer,
    LessonSerializer,
)
from .upload_views import UPLOAD_REPLY, LessonUploadSerializer, LessonUploadView
from .views import (
    DarkUntilEnabled,
    LessonSearchView,
    _VersionDetailBase,
    _VersionListBase,
    _VersionRestoreBase,
    _with_etag,
    expected_tag_count,
    save_from_request,
)


class DepartmentLessonsDark(DarkUntilEnabled):
    """Dark (an unknown URL's answer) unless departments are on too."""

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, "DEPARTMENTS_ENABLED", False):
            return json_404(request)
        return super().dispatch(request, *args, **kwargs)


class _ListBase(DepartmentLessonsDark, GenericAPIView):
    serializer_class = LessonListSerializer

    def department(self, request, department_id):
        raise NotImplementedError

    def get(self, request, department_id):
        department = self.department(request, department_id)
        queryset = access.department_lessons(request.user, department).order_by(
            "-last_edited_at", "id"
        )
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else queryset
        data = LessonListSerializer(rows, many=True).data
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)


def _list_doc(tag, audience):
    return extend_schema(
        tags=[tag],
        summary=f"List a department's lessons ({audience})",
        description="The department's published lessons and your own drafts, "
        "most recently edited first. Rows have no content.",
        responses={
            200: LessonListSerializer(many=True),
            403: docs.FORBIDDEN,
            404: docs.NOT_FOUND,
        },
    )


class DepartmentLessonListView(_ListBase):
    permission_classes = (IsTeacher,)

    def department(self, request, department_id):
        return access.member_department(request.user, department_id)

    @_list_doc(docs.MEMBER_TAG, "member")
    def get(self, request, department_id):
        return super().get(request, department_id)


class AdminDepartmentLessonListView(_ListBase):
    permission_classes = (DepartmentAdminPermission,)

    def department(self, request, department_id):
        return access.admin_lesson_department(request.user, department_id)

    @_list_doc(docs.ADMIN_TAG, "school admin")
    def get(self, request, department_id):
        return super().get(request, department_id)


def _upload_doc(tag, summary):
    """The upload's schema, plus the department's 404."""
    return extend_schema(
        tags=[tag],
        summary=summary,
        description="As POST /lessons/upload, but the draft belongs to the "
        "department. 403 also for DEPARTMENT_EDIT_RESTRICTED (editing off)."
        + docs.CONTENT_READ,
        request={"multipart/form-data": LessonUploadSerializer},
        responses={
            201: UPLOAD_REPLY,
            400: OpenApiResponse(docs.ERROR_BODY, description="A field is not valid."),
            403: docs.RESTRICTED,
            404: docs.NOT_FOUND,
            409: OpenApiResponse(docs.ERROR_BODY, description="LESSON_LIMIT_REACHED"),
            413: OpenApiResponse(docs.ERROR_BODY, description="FILE_TOO_LARGE"),
            415: OpenApiResponse(docs.ERROR_BODY, description="FILE_TYPE_UNSUPPORTED"),
            422: OpenApiResponse(
                docs.ERROR_BODY, description="FILE_UNREADABLE or LESSON_FILE_NO_TEXT"
            ),
        },
    )


class DepartmentLessonUploadView(DepartmentLessonsDark, LessonUploadView):
    """POST departments/{id}/lessons/upload: the upload, owned by the
    department (members with editing on)."""

    permission_classes = (IsTeacher,)

    def lesson_owner(self, request, **kwargs):
        return access.member_department(request.user, kwargs["department_id"])

    @_upload_doc(docs.MEMBER_TAG, "Upload a lesson file into a department (member)")
    def post(self, request, **kwargs):
        return super().post(request, **kwargs)


class AdminDepartmentLessonUploadView(DepartmentLessonsDark, LessonUploadView):
    # The admin's permission in place of the base view's IsTeacher.
    permission_classes = (DepartmentAdminPermission,)  # type: ignore[assignment]

    def lesson_owner(self, request, **kwargs):
        return access.admin_lesson_department(request.user, kwargs["department_id"])

    @_upload_doc(
        docs.ADMIN_TAG, "Upload a lesson file into a department (school admin)"
    )
    def post(self, request, **kwargs):
        return super().post(request, **kwargs)


class AdminDepartmentLessonDetailView(DepartmentLessonsDark, GenericAPIView):
    """The school admin reads, saves and deletes a department lesson."""

    permission_classes = (DepartmentAdminPermission,)
    serializer_class = LessonSerializer
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def lesson(self, request, department_id, pk):
        department = access.admin_lesson_department(request.user, department_id)
        found = (
            access.department_lessons(request.user, department)
            .filter(pk=access._parse(pk))
            .first()
        )
        if found is None:
            raise Http404(access.NOT_FOUND)
        return found

    @extend_schema(
        tags=[docs.ADMIN_TAG],
        summary="Read a department lesson (school admin)",
        description=(
            "One lesson of a department in the admin's own school, with its "
            "content and tags; the ETag header carries its version. Another "
            "author's draft, a personal lesson, a lesson of another department "
            "or school, or an unknown id: 404, the same body for each."
            + docs.CONTENT_READ
        ),
        responses={200: LessonSerializer, 403: docs.FORBIDDEN, 404: docs.NOT_FOUND},
    )
    def get(self, request, department_id, pk):
        return _with_etag(self.lesson(request, department_id, pk))

    @extend_schema(
        tags=[docs.ADMIN_TAG],
        summary="Save a department lesson (school admin)",
        description=(
            "Saves the given fields of a department lesson. Send If-Match with "
            "the version you read: a newer version gives 412 with who saved it "
            "and when, no header gives 428. The owner and department cannot be "
            "changed here. Another author's draft or a lesson the admin cannot "
            "see: 404." + docs.CONTENT_SAVE
        ),
        parameters=[docs.IF_MATCH],
        request=docs.LessonUpdateSerializer,
        responses={
            200: LessonSerializer,
            400: OpenApiResponse(docs.ERROR_BODY, description="A field is not valid."),
            403: docs.FORBIDDEN,
            404: docs.NOT_FOUND,
            412: OpenApiResponse(docs.ERROR_BODY, description="LESSON_EDIT_CONFLICT"),
            428: OpenApiResponse(
                docs.ERROR_BODY, description="LESSON_VERSION_REQUIRED"
            ),
        },
    )
    def patch(self, request, department_id, pk):
        return save_from_request(request, self.lesson(request, department_id, pk))

    @extend_schema(
        tags=[docs.ADMIN_TAG],
        summary="Delete a department lesson (school admin)",
        description=(
            "Deletes a department lesson of the admin's own school and its tag "
            "links; Subject and Unit tags stay. While the lesson is a Lesson tag "
            "on items, the first delete is 409 LESSON_IN_USE with the count; "
            "the delete with expected_tag_count removes those tags too. "
            "Another author's draft or a lesson the admin cannot see: 404."
        ),
        parameters=[docs.EXPECTED_TAG_COUNT],
        responses={
            204: None,
            403: docs.FORBIDDEN,
            404: docs.NOT_FOUND,
            409: docs.IN_USE,
        },
    )
    def delete(self, request, department_id, pk):
        service.delete_lesson(
            self.lesson(request, department_id, pk),
            request.user,
            expected_tag_count=expected_tag_count(request),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminDepartmentLessonSearchView(DepartmentLessonsDark, LessonSearchView):
    """GET /lessons/search's filters, rows and pagination over one
    department of the admin's own school (lessons.search)."""

    # The admin's permission in place of the base view's IsTeacher.
    permission_classes = (DepartmentAdminPermission,)  # type: ignore[assignment]
    query_serializer = AdminLessonSearchQuerySerializer

    def search(self, request, filters):
        return search_lessons(request.user, department=self.department, **filters)

    @docs.ADMIN_SEARCH
    def get(self, request, **kwargs):
        # The department first: a bad filter never says whether one exists.
        self.department = access.admin_lesson_department(
            request.user, kwargs["department_id"]
        )
        return super().get(request, **kwargs)


# --- S9: the admin's version history of a department lesson ---------------------


class _AdminVersionMixin:
    """The admin finds the lesson as on the admin detail route (also the
    admin's download)."""

    def lesson(self, request, **kwargs):
        return AdminDepartmentLessonDetailView().lesson(
            request, kwargs["department_id"], kwargs["pk"]
        )


class AdminDepartmentLessonVersionListView(
    _AdminVersionMixin, DepartmentLessonsDark, _VersionListBase
):
    # The admin\'s permission in place of the base view\'s IsTeacher.
    permission_classes = (DepartmentAdminPermission,)  # type: ignore[assignment]

    @docs.version_list_doc(
        docs.ADMIN_TAG, "List a department lesson's versions (school admin)"
    )
    def get(self, request, **kwargs):
        return super().get(request, **kwargs)


class AdminDepartmentLessonVersionDetailView(
    _AdminVersionMixin, DepartmentLessonsDark, _VersionDetailBase
):
    # The admin\'s permission in place of the base view\'s IsTeacher.
    permission_classes = (DepartmentAdminPermission,)  # type: ignore[assignment]

    @docs.version_detail_doc(
        docs.ADMIN_TAG, "Read a department lesson version (school admin)"
    )
    def get(self, request, **kwargs):
        return super().get(request, **kwargs)


class AdminDepartmentLessonVersionRestoreView(
    _AdminVersionMixin, DepartmentLessonsDark, _VersionRestoreBase
):
    # The admin\'s permission in place of the base view\'s IsTeacher.
    permission_classes = (DepartmentAdminPermission,)  # type: ignore[assignment]

    @docs.version_restore_doc(
        docs.ADMIN_TAG, "Restore a department lesson version (school admin)"
    )
    def post(self, request, **kwargs):
        return super().post(request, **kwargs)


class AdminDepartmentLessonDownloadView(
    _AdminVersionMixin, DepartmentLessonsDark, LessonDownloadView
):
    """GET /lessons/{pk}/download for a lesson the admin reaches."""

    # The admin's permission in place of the base view's IsTeacher.
    permission_classes = (DepartmentAdminPermission,)  # type: ignore[assignment]

    @download_doc(
        docs.ADMIN_TAG,
        "Download a department lesson as PDF or Word (school admin)",
        not_found=" Another author's draft, a personal lesson, a lesson of "
        "another department or school, or an unknown id: 404, the same body "
        "for each.",
    )
    def get(self, request, **kwargs):
        return super().get(request, **kwargs)
