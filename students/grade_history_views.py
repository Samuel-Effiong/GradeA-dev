"""Epic I-2 push 1: the grade history routes (docs/evidence/epic-i2/PLAN.md
§2.4-2.5, owner answers of 2026-12-23).

    GET  /submissions/{id}/grade-history                      earlier grades
    POST /submissions/{id}/grade-history/{entry_id}/restore   restore one
    POST /submissions/{id}/discard-held-result                keep the current grade

Reading: the course's teacher (get_object's course scope, as for
update-grade) and the super admin (owner Q6 A). Restoring and discarding:
the course's teacher only. Anyone else is answered 404, as for a paper
outside their course, and no denial is recorded (Fixer M1: IsSuperAdmin
would record a student as attempting an admin action). The label columns
are never returned. Neither route calls an AI or spends a credit.

Ids that are not UUIDs are 404 (Fixer M2): the entry id is matched as a
UUID in the route, and the super admin's lookup treats a bad id as absent.

Restore applies at once, like update-grade (owner Q2 B): the current grade
and its edits go to the history first, then the entry's grade and its
copied edits become the paper's.
"""

from __future__ import annotations

import logging
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.status import HTTP_200_OK

from audit.enums import ReasonCode
from AutoGrader.handlers import json_404
from AutoGrader.reason_codes import (
    NO_REMEDIATION,
    RESTORE_HELD_NEXT,
    CodedError,
    coded_response,
)
from classrooms.permissions import IsSuperAdmin
from users.models import UserTypes

from . import grade_history
from .feedback_edits import CAUSE_RESTORED, drop_feedback_edits
from .models import (
    FeedbackEdit,
    FeedbackWording,
    GradeHistoryEntry,
    GradeSource,
    ReplacedBy,
    StudentSubmission,
)

logger = logging.getLogger(__name__)

TAG = "07 Student Submissions"

#: The entry's columns a restore puts back. Not its label's provenance of
#: the restore itself: the label is the restored grade's own.
RESTORED_FIELDS = tuple(
    name
    for name in grade_history.COPIED_FIELDS
    if name not in ("was_regraded", "regraded_at")
)


class GradeHistoryEntrySerializer(serializers.ModelSerializer):
    """One earlier grade. Codes, not sentences: the frontend words them."""

    replaced_by_user_name = serializers.SerializerMethodField()

    class Meta:
        model = GradeHistoryEntry
        fields = (
            "id",
            "source",
            "held_outcome",
            "replaced_by",
            "replaced_at",
            "replaced_by_user",
            "replaced_by_user_name",
            "score",
            "ai_score",
            "score_percentage",
            "max_points",
            "feedback",
            "formatted_grade",
            "grading_confidence",
            "graded_at",
            "ai_graded_at",
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
            "was_regraded",
            "regraded_at",
            "was_released",
            "feedback_edits",
        )
        read_only_fields = fields

    def get_replaced_by_user_name(self, entry) -> str | None:
        user = entry.replaced_by_user
        return user.get_full_name() if user is not None else None


def _is_super_admin(user) -> bool:
    return getattr(user, "user_type", None) == UserTypes.SUPER_ADMIN and bool(
        getattr(user, "is_superuser", False)
    )


def _submission_for(view, request, *, super_admin=False):
    """The paper, or None (a 404) for anyone who may not use the route.

    The course's teacher: get_object (its course scope; outside it is a
    404). The super admin, where `super_admin`: any submission, and
    IsSuperAdmin is asked only once the user is one, so it records the
    ADMIN_ACTION grant and never a denial. Anyone else: None, recording
    nothing."""
    user = request.user
    if super_admin and _is_super_admin(user):
        try:
            submission = StudentSubmission.objects.get(pk=view.kwargs["pk"])
        except (StudentSubmission.DoesNotExist, ValidationError, ValueError, TypeError):
            return None
        IsSuperAdmin().has_permission(request, view)
        return submission
    if getattr(user, "user_type", None) != UserTypes.TEACHER:
        return None
    return view.get_object()


def discard_held(request, submission):
    from .services import discard_pending

    row = discard_pending(submission.pk, actor=request.user)
    if row is None:
        raise CodedError(ReasonCode.NO_HELD_REGRADE, remediation=NO_REMEDIATION)
    return row


def _restore_edits(row, entry, now):
    """The entry's copied edits become the paper's (released) edits. Who
    made them is not kept (PLAN §2.2); the safety net still applies: an
    edit shows only while its original is the stored text."""
    FeedbackEdit.objects.bulk_create(
        [
            FeedbackEdit(
                submission_id=row.pk,
                wording=FeedbackWording.RELEASED,
                section=item["section"],
                original=item["original"],
                edited=item["edited"],
                edited_at=item.get("edited_at") or now,
            )
            for item in {
                item["section"]: item
                for item in entry.feedback_edits or []
                if isinstance(item, dict) and item.get("section")
            }.values()
        ]
    )


def restore_entry(request, submission, entry_id):
    from assignments.services import AssignmentProcessingService
    from assignments.tasks import _reconcile_formatted_grade_numbers

    from .feedback_projection import read_formatted_grade
    from .services import (
        notify_student_of_graded_submission,
        student_submission_to_html,
    )

    with transaction.atomic():
        row = StudentSubmission.objects.select_for_update().get(pk=submission.pk)
        try:
            entry = GradeHistoryEntry.objects.get(pk=entry_id, submission_id=row.pk)
        except (GradeHistoryEntry.DoesNotExist, ValidationError, ValueError):
            return None
        # A held re-grade is decided first (publish or discard), so nothing
        # is thrown away without the teacher choosing it.
        if row.pending_result is not None:
            raise CodedError(
                ReasonCode.REGRADE_AWAITING_APPROVAL, remediation=RESTORE_HELD_NEXT
            )
        if not row.feedback:
            raise CodedError(
                ReasonCode.SUBMISSION_NOT_GRADED,
                variant="update_grade",
                remediation=NO_REMEDIATION,
            )
        now = timezone.now()
        grade_history.record_replaced(
            row, replaced_by=ReplacedBy.RESTORED, actor=request.user
        )
        drop_feedback_edits(row, FeedbackWording.RELEASED, cause=CAUSE_RESTORED)
        for name in RESTORED_FIELDS:
            setattr(row, name, getattr(entry, name))
        if row.grading_confidence is None:
            row.grading_confidence = 0
        # A teacher's action, as update-grade: the grade was changed by hand.
        row.was_regraded = True
        row.regraded_at = now
        row.result_source = GradeSource.RESTORED
        # The stored answer document prints the score: rebuilt from the row
        # as it now is, as update-grade does; a fault keeps the old one.
        try:
            row.raw_input = AssignmentProcessingService.html_to_prosemirror_text(
                student_submission_to_html(row)
            )
        except Exception as exc:  # noqa: BLE001 - as update-grade
            logger.error(
                "Restore: the answer document could not be rebuilt: "
                "submission=%s error=%s",
                row.pk,
                type(exc).__name__,
            )
        formatted = read_formatted_grade(row.formatted_grade)
        if formatted is not None:
            row.formatted_grade = str(
                _reconcile_formatted_grade_numbers(formatted, row)
            )
        row.save(
            update_fields=[
                *RESTORED_FIELDS,
                "was_regraded",
                "regraded_at",
                "result_source",
                "raw_input",
            ]
        )
        _restore_edits(row, entry, now)
    if row.is_published:
        notify_student_of_graded_submission(row, is_update=True)
    return row


def _coded(handler):
    try:
        return handler()
    except CodedError as error:
        return coded_response(error)


class GradeHistoryMixin:
    """The three routes, on the submissions viewset."""

    @extend_schema(
        tags=[TAG],
        operation_id="student_submission_grade_history",
        summary="List a submission's earlier grades",
        description=(
            "Every grade this submission had before it was replaced, newest "
            "first, each a full copy: scores, per-question scores and "
            "feedback (inside feedback), the formatted feedback, the review "
            "details, the teacher's feedback edits on it, what produced it "
            "(source), what replaced it (replaced_by) and, for a re-grade "
            "that waited for approval, what became of it (held_outcome). "
            "The course's teacher and the super admin only. Paginated."
        ),
        responses={
            200: GradeHistoryEntrySerializer(many=True),
            404: OpenApiResponse(
                description="Submission not found, or not the course's teacher"
            ),
        },
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="grade-history",
        url_name="grade-history",
    )
    def grade_history(self, request, pk=None):
        view: Any = self  # the submissions viewset
        submission = _submission_for(view, request, super_admin=True)
        if submission is None:
            return json_404(request)
        entries = GradeHistoryEntry.objects.filter(
            submission_id=submission.pk
        ).select_related("replaced_by_user")
        page = view.paginate_queryset(entries)
        data = GradeHistoryEntrySerializer(page, many=True).data
        return view.get_paginated_response(data)

    @extend_schema(
        tags=[TAG],
        operation_id="student_submission_grade_history_restore",
        summary="Restore an earlier grade",
        description=(
            "Makes an earlier grade the submission's grade again, at once, "
            "like a hand edit: the current grade and its feedback edits are "
            "kept in the history first, and the earlier grade's own edits "
            "come back. A released grade's student is told, as for any "
            "grade update. No AI and no credits. Refused while a re-grade "
            "waits for approval (409 REGRADE_AWAITING_APPROVAL)."
        ),
        request=None,
        responses={
            200: OpenApiResponse(description="The submission, as update-grade"),
            400: OpenApiResponse(description="SUBMISSION_NOT_GRADED"),
            404: OpenApiResponse(
                description="Submission or entry not found, or not the "
                "course's teacher"
            ),
            409: OpenApiResponse(description="REGRADE_AWAITING_APPROVAL"),
        },
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path=(
            r"grade-history/(?P<entry_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/restore"
        ),
        url_name="grade-history-restore",
    )
    def restore_grade(self, request, pk=None, entry_id=None):
        from .serializers import StudentSubmissionDetailSerializer

        view: Any = self  # the submissions viewset
        submission = _submission_for(view, request)
        if submission is None:
            return json_404(request)

        def handler():
            row = restore_entry(request, submission, entry_id)
            if row is None:
                return json_404(request)
            return Response(
                StudentSubmissionDetailSerializer(row).data, status=HTTP_200_OK
            )

        return _coded(handler)

    @extend_schema(
        tags=[TAG],
        operation_id="student_submission_discard_held_result",
        summary="Keep the current grade: discard the re-grade waiting for approval",
        description=(
            "Throws away the AI re-grade waiting for approval, and keeps the "
            "current grade and what the student sees. The discarded re-grade "
            "is kept in the grade history. No AI and no credits. 409 "
            "NO_HELD_REGRADE when nothing is waiting."
        ),
        request=None,
        responses={
            200: OpenApiResponse(description="The submission, as update-grade"),
            404: OpenApiResponse(
                description="Submission not found, or not the course's teacher"
            ),
            409: OpenApiResponse(description="NO_HELD_REGRADE"),
        },
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path="discard-held-result",
        url_name="discard-held-result",
    )
    def discard_held_result(self, request, pk=None):
        from .serializers import StudentSubmissionDetailSerializer

        view: Any = self  # the submissions viewset
        submission = _submission_for(view, request)
        if submission is None:
            return json_404(request)

        def handler():
            row = discard_held(request, submission)
            return Response(
                StudentSubmissionDetailSerializer(row).data, status=HTTP_200_OK
            )

        return _coded(handler)
