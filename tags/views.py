"""Epic C1: the tag API (plan 11 §3.4).

On by default since 2026-11-18 (owner). While TAGS_ENABLED is off every tag route
answers exactly what an unknown URL answers (AutoGrader.handlers.json_404),
from `dispatch()`, before authentication, permissions or throttling run, so
no 401 or 403 reveals that the route exists.

With the flag on, only teachers are let in (403 otherwise; 401 without a
sign-in). Every lookup is the requesting teacher's own, so another
teacher's tag or assignment is a 404, never a 403 that confirms it exists.
Only the course's own teacher can tag its assignments
(`teacher_course_access_q`; SM ruling on D7).

D/F2 C2 department tags follow F1's two-prefix rule (departments/views.py):
`/departments/{id}/tags...` for live members, `/school-admin/departments/
{id}/tags...` for the school's admin, dark unless TAGS_ENABLED and
DEPARTMENTS_ENABLED are both on. Who reaches the department is decided by
`departments.access` alone; anyone else gets the house 404. Members with
editing off read only: a write is 403 DEPARTMENT_EDIT_RESTRICTED (F1 W10),
decided under the membership row's lock in the same transaction as the
write.
"""

import uuid
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, extend_schema_view, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from assignments.models import Assignment
from AutoGrader.handlers import json_404
from AutoGrader.reason_codes import CodedError
from classrooms.models import teacher_course_access_q
from classrooms.permissions import IsTeacher
from departments.access import admin_department, can_member_edit, visible_departments
from departments.views import DepartmentAdminPermission

from . import docs, services
from .models import OwnerType, Tag, TagType
from .normalize import (
    MAX_LESSON_NAME_LENGTH,
    MAX_NAME_LENGTH,
    clean_lesson_tag_name,
    normalize_tag_name,
)
from .serializers import (
    AssignmentTagsSerializer,
    DeleteQuerySerializer,
    MergeSerializer,
    TagCreateSerializer,
    TagListQuerySerializer,
    TagListSerializer,
    TagSerializer,
)

UUID_PATTERN = "[0-9a-fA-F-]{36}"


if TYPE_CHECKING:
    _ViewBase = APIView
else:
    _ViewBase = object


class DarkUntilEnabled(_ViewBase):
    """While TAGS_ENABLED is off, answer as an unknown URL does."""

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, "TAGS_ENABLED", False):
            return json_404(request)
        return super().dispatch(request, *args, **kwargs)


TAG_BODY = inline_serializer(
    "TagBody",
    {
        "tag_type": serializers.ChoiceField(choices=TagType.choices),
        "name": serializers.CharField(required=False),
        "lesson_id": serializers.UUIDField(required=False),
    },
)
TAG_RENAME_BODY = inline_serializer("TagRenameBody", {"name": serializers.CharField()})
IMPACT_REPLY = inline_serializer(
    "TagImpact", {"affected_count": serializers.IntegerField()}
)
ASSIGNMENT_TAGS_REPLY = inline_serializer(
    "AssignmentTagsReply", {"tags": TagSerializer(many=True)}
)


def filter_tag_list(queryset, params):
    """The tag list's filters (?tag_type, ?q prefix) and order, shared by a
    teacher's own list and a department's."""
    query = TagListQuerySerializer(data=params)
    query.is_valid(raise_exception=True)
    tag_type = query.validated_data.get("tag_type")
    if tag_type:
        queryset = queryset.filter(tag_type=tag_type)
    typed = query.validated_data.get("q", "")
    if typed.strip():
        # The same rule as the names, so " CELL" finds "Cells".
        try:
            prefix = normalize_tag_name(typed)
        except CodedError:
            # C3: a LESSON tag's name runs to 255, so a longer prefix may
            # still find one (the same rule, without the 100 limit).
            prefix = clean_lesson_tag_name(typed, "")[1]
            if prefix == "lesson-":  # nothing left once cleaned
                prefix = None
        if prefix is None or len(prefix) > MAX_LESSON_NAME_LENGTH:
            return queryset.none()
        if len(prefix) > MAX_NAME_LENGTH:
            queryset = queryset.filter(tag_type=TagType.LESSON)
        queryset = queryset.filter(normalized_name__startswith=prefix)
    # FE-C-03: most-used first, then by name; id breaks ties for paging.
    return services.with_usage_count(queryset).order_by(
        "-usage_count", "normalized_name", "id"
    )


def _merge_reply(tag, body, actor, scope):
    """Merge `tag` into the tag `body` names, found in `scope` only."""
    serializer = MergeSerializer(data=body)
    serializer.is_valid(raise_exception=True)
    into = get_object_or_404(scope, pk=serializer.validated_data["into_tag_id"])
    count = services.merge_tags(
        tag, into, serializer.validated_data["expected_count"], actor=actor
    )
    return Response({"affected_count": count, "tag": TagSerializer(into).data})


@extend_schema(tags=["Tags"])
@extend_schema_view(
    create=extend_schema(
        tags=["Tags"],
        request=TAG_BODY,
        responses={200: TagSerializer, 201: TagSerializer},
    ),
    partial_update=extend_schema(
        tags=["Tags"], request=TAG_RENAME_BODY, responses=TagSerializer
    ),
    impact=extend_schema(tags=["Tags"], responses=IMPACT_REPLY),
)
class TagViewSet(
    DarkUntilEnabled,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = (IsTeacher,)
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_value_regex = UUID_PATTERN

    def get_queryset(self):
        return Tag.objects.filter(
            owner_type=OwnerType.TEACHER, teacher_id=self.request.user.pk
        )

    def get_serializer_class(self):
        return TagListSerializer if self.action == "list" else TagSerializer

    def filter_queryset(self, queryset):
        if self.action != "list":
            return queryset
        return filter_tag_list(queryset, self.request.query_params)

    def create(self, request, *args, **kwargs):
        body = TagCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if body.validated_data["tag_type"] == TagType.LESSON:
            # C3: the teacher's tag for a lesson they can read (else 404).
            tag, created = services.get_or_create_lesson_tag(
                request.user, request.user, body.validated_data["lesson_id"]
            )
            return Response(
                TagSerializer(tag).data,
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        name = request.data.get("name") if hasattr(request.data, "get") else None
        tag, created = services.get_or_create_tag(
            request.user, body.validated_data["tag_type"], name
        )
        return Response(
            TagSerializer(tag).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def partial_update(self, request, *args, **kwargs):
        tag = self.get_object()
        name = request.data.get("name") if hasattr(request.data, "get") else None
        services.rename_tag(tag, name)
        return Response(TagSerializer(tag).data)

    def destroy(self, request, *args, **kwargs):
        tag = self.get_object()
        query = DeleteQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        services.delete_tag(tag, query.validated_data["expected_count"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["get"])
    def impact(self, request, *args, **kwargs):
        return Response({"affected_count": services.tag_impact(self.get_object())})

    @docs.TEACHER_MERGE
    @action(detail=True, methods=["post"])
    def merge(self, request, *args, **kwargs):
        """Merge this tag into `into_tag_id`, one of the teacher's own tags
        of the same type (BE-C-05). The count is GET impact's."""
        return _merge_reply(
            self.get_object(), request.data, request.user, self.get_queryset()
        )


@extend_schema(tags=["Tags"])
class AssignmentTagsView(DarkUntilEnabled, APIView):
    """PUT /assignments/{id}/tags {tag_ids: [...]}: replace the set.

    Its own view (SM correction (b)): AssignmentViewSet has no PUT, and
    adding one would open PUT /assignments/{id} too."""

    permission_classes = (IsTeacher,)
    http_method_names = ["put", "options"]

    @extend_schema(request=AssignmentTagsSerializer, responses=ASSIGNMENT_TAGS_REPLY)
    def put(self, request, pk):
        raw = request.data.get("tag_ids") if hasattr(request.data, "get") else None
        if isinstance(raw, list) and len(raw) > services.MAX_TAGS_PER_ASSIGNMENT:
            # Gate 4: before any parsing, so 10,000 ids cost nothing.
            raise CodedError("TOO_MANY_TAGS")
        body = AssignmentTagsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        # Only the course's own teacher: anyone else gets the house
        # not-found answer for an assignment (H-296), never a 403.
        assignment = get_object_or_404(
            Assignment.objects.filter(
                teacher_course_access_q(request.user, prefix="course__")
            ).only("id", "course_id"),
            pk=pk,
        )
        tags = services.set_assignment_tags(
            assignment, body.validated_data["tag_ids"], teacher=request.user
        )
        return Response({"tags": TagSerializer(tags, many=True).data})


# --- D/F2 C2: department tags ------------------------------------------------


class DepartmentTagsDark(_ViewBase):
    """Dark unless both tags and departments are on."""

    def dispatch(self, request, *args, **kwargs):
        if not (
            getattr(settings, "TAGS_ENABLED", False)
            and getattr(settings, "DEPARTMENTS_ENABLED", False)
        ):
            return json_404(request)
        return super().dispatch(request, *args, **kwargs)


def _uuid_or_404(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise Http404(services.NOT_FOUND) from None


class _MemberSide(_ViewBase):
    """A live member of the department (F1's teacher prefix)."""

    permission_classes = (IsTeacher,)

    def department(self, request, department_id):
        found = (
            visible_departments(request.user)
            .filter(pk=_uuid_or_404(department_id))
            .first()
        )
        if found is None:
            raise Http404(services.NOT_FOUND)
        return found

    def may_edit(self, request, department):
        # Inside the caller's transaction: the membership row stays locked
        # until the write commits, so an admin's switch cannot interleave.
        return can_member_edit(request.user, department, "lessons", lock=True)


class _AdminSide(_ViewBase):
    """The admin of the department's school (F1's school-admin prefix)."""

    permission_classes = (DepartmentAdminPermission,)

    def department(self, request, department_id):
        found = admin_department(request.user, _uuid_or_404(department_id))
        if found is None:
            raise Http404(services.NOT_FOUND)
        return found

    def may_edit(self, request, department):
        return True


class _DepartmentTagBase(DepartmentTagsDark, GenericAPIView):
    serializer_class = TagSerializer

    # Supplied by _MemberSide or _AdminSide.
    def department(self, request, department_id):
        raise NotImplementedError

    def may_edit(self, request, department):
        raise NotImplementedError

    def tags_of(self, request, department):
        """The one queryset behind every department tag route: the
        department's tags without a LESSON tag whose lesson went back to
        draft, unless the caller created that lesson (C3 §3.1, recheck
        point 1). So list, POST, PATCH, DELETE, impact and merge all apply
        the rule, on the member and the admin side alike."""
        return services.visible_to(
            Tag.objects.filter(owner_type=OwnerType.DEPARTMENT, department=department),
            request.user,
        )

    def tag(self, request, department, tag_id):
        return get_object_or_404(
            self.tags_of(request, department), pk=_uuid_or_404(tag_id)
        )

    def check_edit(self, request, department):
        if not self.may_edit(request, department):
            raise CodedError("DEPARTMENT_EDIT_RESTRICTED")


class _DepartmentTagList(_DepartmentTagBase):
    http_method_names = ["get", "post", "options"]

    def get(self, request, department_id):
        department = self.department(request, department_id)
        queryset = filter_tag_list(
            self.tags_of(request, department), request.query_params
        )
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else queryset
        data = TagListSerializer(rows, many=True).data
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)

    def post(self, request, department_id):
        department = self.department(request, department_id)
        body = TagCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        name = request.data.get("name") if hasattr(request.data, "get") else None
        with transaction.atomic():
            self.check_edit(request, department)
            if body.validated_data["tag_type"] == TagType.LESSON:
                # C3: a published lesson of this department only (else 404).
                tag, created = services.get_or_create_lesson_tag(
                    department, request.user, body.validated_data["lesson_id"]
                )
            else:
                tag, created = services.get_or_create_department_tag(
                    request.user, department, body.validated_data["tag_type"], name
                )
            if not self.tags_of(request, department).filter(pk=tag.pk).exists():
                raise Http404(services.NOT_FOUND)  # never a hidden tag
        return Response(
            TagSerializer(tag).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class _DepartmentTagDetail(_DepartmentTagBase):
    http_method_names = ["patch", "delete", "options"]

    def patch(self, request, department_id, tag_id):
        department = self.department(request, department_id)
        tag = self.tag(request, department, tag_id)
        name = request.data.get("name") if hasattr(request.data, "get") else None
        with transaction.atomic():
            self.check_edit(request, department)
            services.rename_tag(tag, name, actor=request.user)
        return Response(TagSerializer(tag).data)

    def delete(self, request, department_id, tag_id):
        department = self.department(request, department_id)
        tag = self.tag(request, department, tag_id)
        query = DeleteQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        with transaction.atomic():
            self.check_edit(request, department)
            services.delete_tag(
                tag, query.validated_data["expected_count"], actor=request.user
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class _DepartmentTagImpact(_DepartmentTagBase):
    http_method_names = ["get", "options"]

    def get(self, request, department_id, tag_id):
        department = self.department(request, department_id)
        tag = self.tag(request, department, tag_id)
        return Response({"affected_count": services.tag_impact(tag)})


class _DepartmentTagMerge(_DepartmentTagBase):
    http_method_names = ["post", "options"]

    def post(self, request, department_id, tag_id):
        department = self.department(request, department_id)
        tag = self.tag(request, department, tag_id)
        with transaction.atomic():
            self.check_edit(request, department)
            return _merge_reply(
                tag, request.data, request.user, self.tags_of(request, department)
            )


@extend_schema_view(get=docs.MEMBER["list"], post=docs.MEMBER["create"])
class DepartmentTagListView(_MemberSide, _DepartmentTagList):
    pass


@extend_schema_view(patch=docs.MEMBER["rename"], delete=docs.MEMBER["delete"])
class DepartmentTagDetailView(_MemberSide, _DepartmentTagDetail):
    pass


@extend_schema_view(get=docs.MEMBER["impact"])
class DepartmentTagImpactView(_MemberSide, _DepartmentTagImpact):
    pass


@extend_schema_view(post=docs.MEMBER["merge"])
class DepartmentTagMergeView(_MemberSide, _DepartmentTagMerge):
    pass


@extend_schema_view(get=docs.ADMIN["list"], post=docs.ADMIN["create"])
class AdminDepartmentTagListView(_AdminSide, _DepartmentTagList):
    pass


@extend_schema_view(patch=docs.ADMIN["rename"], delete=docs.ADMIN["delete"])
class AdminDepartmentTagDetailView(_AdminSide, _DepartmentTagDetail):
    pass


@extend_schema_view(get=docs.ADMIN["impact"])
class AdminDepartmentTagImpactView(_AdminSide, _DepartmentTagImpact):
    pass


@extend_schema_view(post=docs.ADMIN["merge"])
class AdminDepartmentTagMergeView(_AdminSide, _DepartmentTagMerge):
    pass
