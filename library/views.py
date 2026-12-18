"""D/F2 S7: the shared library API (plan §8, §9).

Two prefixes, as F1 and the department tags use:
- members (teachers): departments/{id}/library (list, add new),
  departments/{id}/library/copy-in, departments/{id}/library/{entry}
  (read, save, remove), and library/copy-out;
- the school admin: school-admin/departments/{id}/library (list, add while
  `library_admin_may_author` is on) and .../library/{entry} (read, remove;
  a save is 403 LB4).

Dark while DEPARTMENTS_ENABLED is off: every route answers exactly what an
unknown URL answers, before authentication. The role is checked before any
lookup (students 403, P0 row 8); a department or entry the caller cannot
see is the house 404 (`library.access`); a save is PATCH with
`If-Match: "<version>"` (LB1 412 from an old version, LB2 428 without one).
"""

from typing import TYPE_CHECKING, Any

from django.conf import settings
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from AutoGrader.handlers import json_404
from AutoGrader.reason_codes import CodedError
from classrooms.permissions import IsSchoolAdmin, IsTeacher
from lessons.docs import ERROR_BODY, IF_MATCH

from . import access, service
from .search import search_entries
from .serializers import (
    CopyInSerializer,
    CopyOutSerializer,
    LibraryEntryListSerializer,
    LibraryEntrySerializer,
    LibraryEntryWriteSerializer,
    LibrarySearchQuerySerializer,
)

if TYPE_CHECKING:
    _ViewBase = APIView
else:
    _ViewBase = object

MEMBER_TAG = "Shared library (members)"
ADMIN_TAG = "Shared library (school admin)"
NOT_FOUND = OpenApiResponse(
    ERROR_BODY,
    description="No such department or entry, or one the caller may not see "
    "(the same answer).",
)
FORBIDDEN = OpenApiResponse(
    ERROR_BODY,
    description="Wrong role, or DEPARTMENT_EDIT_RESTRICTED (editing turned off).",
)
RESULTS = inline_serializer(
    "LibraryCopyResults",
    {
        "results": serializers.ListField(
            child=serializers.DictField(),
            help_text="One per distinct id, in order: source_id, ok, and "
            "entry_id or assignment_id with title, or reason_code with error.",
        ),
        "succeeded_count": serializers.IntegerField(),
        "failed_count": serializers.IntegerField(),
    },
)


class DarkUntilDepartments(_ViewBase):
    """While DEPARTMENTS_ENABLED is off, answer as an unknown URL does."""

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, "DEPARTMENTS_ENABLED", False):
            return json_404(request)
        return super().dispatch(request, *args, **kwargs)


def _etag(entry):
    return '"%d"' % entry.version


def _with_etag(entry, viewer, response_status=status.HTTP_200_OK):
    response = Response(
        LibraryEntrySerializer(entry, context={"viewer": viewer}).data,
        status=response_status,
    )
    response["ETag"] = _etag(entry)
    return response


def _expected_version(request):
    """The version named by If-Match, or 428 (LB2) without one."""
    raw = request.headers.get("If-Match")
    if raw is None or not raw.strip():
        raise CodedError("LIBRARY_VERSION_REQUIRED")
    value = raw.strip()
    if value.startswith("W/"):
        value = value[2:]
    try:
        return int(value.strip('"'))
    except ValueError:
        return -1


def _check_tag_count(request):
    """The tag cap before the body is parsed, so 10,000 ids cost nothing."""
    raw = request.data.get("tag_ids") if hasattr(request.data, "get") else None
    if (
        isinstance(raw, list)
        and len(raw) > service.tag_services.MAX_TAGS_PER_ASSIGNMENT
    ):
        raise CodedError("TOO_MANY_TAGS")


def _results(results):
    succeeded = sum(1 for item in results if item["ok"])
    return Response(
        {
            "results": results,
            "succeeded_count": succeeded,
            "failed_count": len(results) - succeeded,
        }
    )


class _ListAndAdd(DarkUntilDepartments, GenericAPIView):
    serializer_class = LibraryEntryListSerializer

    def department(self, request, department_id):
        raise NotImplementedError

    def get(self, request, department_id):
        department = self.department(request, department_id)
        params = LibrarySearchQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        rows = search_entries(department, viewer=request.user, **params.validated_data)
        context = {"viewer": request.user}
        page = self.paginate_queryset(rows)
        if page is not None:
            return self.get_paginated_response(
                LibraryEntryListSerializer(page, many=True, context=context).data
            )
        return Response(
            LibraryEntryListSerializer(rows, many=True, context=context).data
        )

    def post(self, request, department_id):
        department = self.department(request, department_id)
        _check_tag_count(request)
        body = LibraryEntryWriteSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        fields = dict(body.validated_data)
        title = fields.pop("title")
        tag_ids = fields.pop("tag_ids", None)
        entry = service.create_entry(
            request.user,
            department,
            title=title,
            fields=fields,
            tag_ids=tag_ids,
            request=request,
        )
        return _with_etag(entry, request.user, status.HTTP_201_CREATED)


class _Entry(DarkUntilDepartments, APIView):
    http_method_names = ["get", "patch", "delete", "options"]

    def department(self, request, department_id):
        raise NotImplementedError

    def entry(self, request, department_id, entry_id):
        return access.entry_in(self.department(request, department_id), entry_id)

    def get(self, request, department_id, entry_id):
        return _with_etag(self.entry(request, department_id, entry_id), request.user)

    def delete(self, request, department_id, entry_id):
        entry = self.entry(request, department_id, entry_id)
        service.delete_entry(entry, request.user, request=request)
        return Response(status=status.HTTP_204_NO_CONTENT)


_LIST_DOC: dict[str, Any] = {
    "description": "The department's shared assignments, most recently edited "
    "first. Rows have no content. Filters: q finds words in the title or the "
    "assignment's text (titles rank first) and parts of a title; tag_ids are "
    "the department's Subject and Unit tags; edited_from and edited_to bound "
    "the last edit.",
    "parameters": [LibrarySearchQuerySerializer],
    "responses": {
        200: LibraryEntryListSerializer(many=True),
        400: OpenApiResponse(ERROR_BODY, description="A filter is not valid."),
        403: FORBIDDEN,
        404: NOT_FOUND,
    },
}
_ENTRY_DOC: dict[str, Any] = {
    "description": "The entry with its content and tags. The ETag header holds "
    "its version, for If-Match on save.",
    "responses": {200: LibraryEntrySerializer, 403: FORBIDDEN, 404: NOT_FOUND},
}
_DELETE_DOC: dict[str, Any] = {
    "description": "The teacher who added it (while they may edit) or the school "
    "admin (Q11 B); anyone else is 403 LIBRARY_DELETE_NOT_ALLOWED. Never "
    "removes a tag or a copy already made.",
    "responses": {204: None, 403: FORBIDDEN, 404: NOT_FOUND},
}


# --- members -------------------------------------------------------------------


class MemberLibraryView(_ListAndAdd):
    permission_classes = (IsTeacher,)

    def department(self, request, department_id):
        return access.member_department(request.user, department_id)

    @extend_schema(
        tags=[MEMBER_TAG], summary="List the department's library (member)", **_LIST_DOC
    )
    def get(self, request, department_id):
        return super().get(request, department_id)

    @extend_schema(
        tags=[MEMBER_TAG],
        summary="Add a new library assignment (member)",
        description="A new entry from the given content, for members who may "
        "edit. A title the library already holds with the same content gets "
        '"(copy)". `tag_ids` (optional) sets its tags: the department\'s own '
        "Subject, Unit and Lesson tags, up to 50 (TOO_MANY_TAGS); a Lesson tag "
        "must point at a published lesson of the department; any other id is "
        "404. No credits.",
        request=LibraryEntryWriteSerializer,
        responses={
            201: LibraryEntrySerializer,
            400: OpenApiResponse(
                ERROR_BODY, description="A field is not valid, or TOO_MANY_TAGS."
            ),
            403: FORBIDDEN,
            404: NOT_FOUND,
            409: OpenApiResponse(ERROR_BODY, description="LIBRARY_LIMIT_REACHED"),
        },
    )
    def post(self, request, department_id):
        return super().post(request, department_id)


class MemberEntryView(_Entry):
    permission_classes = (IsTeacher,)

    def department(self, request, department_id):
        return access.member_department(request.user, department_id)

    @extend_schema(
        tags=[MEMBER_TAG], summary="Read a library assignment (member)", **_ENTRY_DOC
    )
    def get(self, request, department_id, entry_id):
        return super().get(request, department_id, entry_id)

    @extend_schema(
        tags=[MEMBER_TAG],
        summary="Save a library assignment (member)",
        description="Change the title, content or tags. If-Match must name "
        "the version the edit was made from: an older one is 412 "
        "LIBRARY_EDIT_CONFLICT (who saved last, and when), none is 428 "
        "LIBRARY_VERSION_REQUIRED; every save, a tags-only one too, adds one "
        "to the version. `tag_ids` (optional) is the full new set of tags "
        "([] clears; leave it out to keep them): the department's own "
        "Subject, Unit and Lesson tags, up to 50 (TOO_MANY_TAGS). A Lesson "
        "tag being added must point at a published lesson of the department; "
        "a tag already on the entry stays even if it is hidden now. Any other "
        "id is 404. Members who may edit only.",
        parameters=[IF_MATCH],
        request=LibraryEntryWriteSerializer,
        responses={
            200: LibraryEntrySerializer,
            400: OpenApiResponse(
                ERROR_BODY, description="A field is not valid, or TOO_MANY_TAGS."
            ),
            403: FORBIDDEN,
            404: NOT_FOUND,
            412: OpenApiResponse(ERROR_BODY, description="LIBRARY_EDIT_CONFLICT"),
            428: OpenApiResponse(ERROR_BODY, description="LIBRARY_VERSION_REQUIRED"),
        },
    )
    def patch(self, request, department_id, entry_id):
        entry = self.entry(request, department_id, entry_id)
        expected = _expected_version(request)
        _check_tag_count(request)
        body = LibraryEntryWriteSerializer(data=request.data, partial=True)
        body.is_valid(raise_exception=True)
        fields = dict(body.validated_data)
        tag_ids = fields.pop("tag_ids", None)
        saved = service.update_entry(
            entry,
            request.user,
            expected_version=expected,
            fields=fields,
            tag_ids=tag_ids,
            request=request,
        )
        return _with_etag(saved, request.user)

    @extend_schema(
        tags=[MEMBER_TAG], summary="Remove a library assignment (member)", **_DELETE_DOC
    )
    def delete(self, request, department_id, entry_id):
        return super().delete(request, department_id, entry_id)


class CopyInView(DarkUntilDepartments, APIView):
    permission_classes = (IsTeacher,)
    http_method_names = ["post", "options"]

    @extend_schema(
        tags=[MEMBER_TAG],
        summary="Copy my assignments into the library (member)",
        description="Up to 50 of the teacher's own assignments, each copied "
        "on its own: an assignment the teacher cannot reach fails that item "
        "as not found. Content only, never submissions or grades. Members "
        "who may edit. No credits.",
        request=CopyInSerializer,
        responses={200: RESULTS, 400: ERROR_BODY, 403: FORBIDDEN, 404: NOT_FOUND},
    )
    def post(self, request, department_id):
        department = access.member_department(request.user, department_id)
        body = CopyInSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return _results(
            service.copy_in(
                request.user,
                department,
                body.validated_data["assignment_ids"],
                request=request,
            )
        )


class CopyOutView(DarkUntilDepartments, APIView):
    permission_classes = (IsTeacher,)
    http_method_names = ["post", "options"]

    @extend_schema(
        tags=[MEMBER_TAG],
        summary="Copy library assignments into my course (member)",
        description="Up to 50 entries from the teacher's departments, each "
        "copied into the course as a draft assignment with no due date. An "
        "entry the teacher cannot read, or a course they cannot reach, fails "
        "that item. Any member may copy, editing on or off. No credits.",
        request=CopyOutSerializer,
        responses={200: RESULTS, 400: ERROR_BODY, 403: FORBIDDEN},
    )
    def post(self, request):
        body = CopyOutSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return _results(
            service.copy_out(
                request.user,
                body.validated_data["entry_ids"],
                body.validated_data["course_id"],
                request=request,
            )
        )


# --- the school admin ------------------------------------------------------------


class AdminLibraryView(_ListAndAdd):
    permission_classes = (IsSchoolAdmin,)

    def department(self, request, department_id):
        return access.admin_department(request.user, department_id)

    @extend_schema(
        tags=[ADMIN_TAG],
        summary="List the department's library (school admin)",
        **_LIST_DOC
    )
    def get(self, request, department_id):
        return super().get(request, department_id)

    @extend_schema(
        tags=[ADMIN_TAG],
        summary="Add a new library assignment (school admin)",
        description="Only while the department lets the admin author "
        "(library_admin_may_author, off by default): otherwise 403 "
        "LIBRARY_ADMIN_MAY_NOT_ADD. `tag_ids` (optional) sets its tags, as "
        "for a member.",
        request=LibraryEntryWriteSerializer,
        responses={
            201: LibraryEntrySerializer,
            400: OpenApiResponse(
                ERROR_BODY, description="A field is not valid, or TOO_MANY_TAGS."
            ),
            403: OpenApiResponse(ERROR_BODY, description="LIBRARY_ADMIN_MAY_NOT_ADD"),
            404: NOT_FOUND,
            409: OpenApiResponse(ERROR_BODY, description="LIBRARY_LIMIT_REACHED"),
        },
    )
    def post(self, request, department_id):
        return super().post(request, department_id)


class AdminEntryView(_Entry):
    permission_classes = (IsSchoolAdmin,)

    def department(self, request, department_id):
        return access.admin_department(request.user, department_id)

    @extend_schema(
        tags=[ADMIN_TAG],
        summary="Read a library assignment (school admin)",
        **_ENTRY_DOC
    )
    def get(self, request, department_id, entry_id):
        return super().get(request, department_id, entry_id)

    @extend_schema(
        tags=[ADMIN_TAG],
        summary="Save a library assignment (school admin: refused)",
        description="School admins do not edit library assignments (Q12 A): "
        "403 LIBRARY_ADMIN_MAY_NOT_EDIT once the entry is found.",
        request=None,
        responses={
            403: OpenApiResponse(ERROR_BODY, description="LIBRARY_ADMIN_MAY_NOT_EDIT"),
            404: NOT_FOUND,
        },
    )
    def patch(self, request, department_id, entry_id):
        self.entry(request, department_id, entry_id)
        raise CodedError("LIBRARY_ADMIN_MAY_NOT_EDIT")

    @extend_schema(
        tags=[ADMIN_TAG],
        summary="Remove a library assignment (school admin)",
        **_DELETE_DOC
    )
    def delete(self, request, department_id, entry_id):
        return super().delete(request, department_id, entry_id)
