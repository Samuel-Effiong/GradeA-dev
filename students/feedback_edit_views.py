"""Epic E3: the feedback-edits routes (PLAN §4.4-4.6).

    GET   /submissions/{id}/feedback-edits         the sections, an ETag
    PATCH /submissions/{id}/feedback-edits         save edits (If-Match)
    POST  /submissions/{id}/feedback-edits/revert  delete edits (If-Match)

The course's teacher only (owner Q10): the teacher route permission and
get_object's course scope, as for update-grade. No credits and no balance
(QA-B-02): nothing here calls an AI. Behind FEEDBACK_EDITS_ENABLED: off, the
three routes answer as an unknown URL does; edits already saved are still
shown (the overlay does not depend on the switch).

While a re-grade waits for approval, the routes read and write the held
words (owner Q7): the released edits the student sees stay until approval.
"""

from __future__ import annotations

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.response import Response

from audit.emitter import emit
from audit.enums import AuditAction, ReasonCode
from AutoGrader.handlers import json_404
from AutoGrader.reason_codes import NO_REMEDIATION, CodedError, coded_response

from .feedback_edits import (
    LINES,
    MAX_LINE_CHARACTERS,
    MAX_LINES,
    MAX_TEXT_CHARACTERS,
    TEXT,
    live_edits,
    sections_of,
    version_tag,
    words_of,
)
from .formatted_feedback import FORMATTER_PROMPT_VERSION
from .models import (
    BackgroundProcessingTask,
    BackgroundTaskType,
    FeedbackEdit,
    FeedbackWording,
    GradingState,
    StudentSubmission,
)
from .question_feedback import number_key
from .services import ACTIVE_TASK_STATUSES, held_view
from .signals import invalidate_submission_caches

#: The work that writes new AI words for a paper. While one is queued or
#: running, edits are refused (W3), so they are not lost moments later.
REWRITE_TASK_TYPES = (
    BackgroundTaskType.SUBMISSION_GRADING,
    BackgroundTaskType.BATCH_SUBMISSION_GRADING,
    BackgroundTaskType.FORMATTED_GRADE,
)
#: Audit lists are short (audit/metadata.py MAX_LIST_ITEMS).
MAX_AUDITED_SECTIONS = 50

TAG = "07 Student Submissions"


# --- shapes ----------------------------------------------------------------------


class FeedbackSectionSerializer(serializers.Serializer):
    section = serializers.CharField(
        help_text='e.g. "question:3:feedback_for_student", '
        '"overall:performance_narrative", "recommendations:for_student".'
    )
    kind = serializers.ChoiceField(
        choices=[TEXT, LINES], help_text="text: one string; lines: a list of strings."
    )
    original = serializers.JSONField(help_text="The AI's words (text or lines).")
    shown = serializers.JSONField(
        help_text="What the student is shown: the edit, or the AI's words."
    )
    edited = serializers.BooleanField()
    edited_at = serializers.DateTimeField(allow_null=True)


class FeedbackEditsReplySerializer(serializers.Serializer):
    wording = serializers.ChoiceField(
        choices=FeedbackWording.choices,
        help_text="released: the words the student is shown. held: a re-grade "
        "waiting for approval; edits apply when it is approved.",
    )
    can_edit = serializers.BooleanField(
        help_text="False while new feedback is being written (W3)."
    )
    sections = FeedbackSectionSerializer(many=True)


class FeedbackEditItemSerializer(serializers.Serializer):
    section = serializers.CharField(max_length=64)
    text = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )
    lines = serializers.ListField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
        required=False,
    )


class FeedbackEditsSaveSerializer(serializers.Serializer):
    edits = FeedbackEditItemSerializer(many=True, allow_empty=False)


class FeedbackEditsRevertSerializer(serializers.Serializer):
    sections = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False
    )
    all = serializers.BooleanField(required=False, default=False)


class RefreshFeedbackRequestSerializer(serializers.Serializer):
    """POST refresh-feedback's optional body (Epic E3)."""

    replace_edits = serializers.BooleanField(
        required=False,
        help_text="True confirms that the new feedback replaces the teacher's "
        "edits (they are deleted). Needed while the feedback has edits.",
    )


IF_MATCH = OpenApiParameter(
    "If-Match",
    OpenApiTypes.STR,
    OpenApiParameter.HEADER,
    required=True,
    description="The ETag of the GET. None: 428 FEEDBACK_VERSION_REQUIRED; an "
    "old one: 412 FEEDBACK_EDIT_CONFLICT.",
)
ERRORS = {
    400: OpenApiResponse(
        description="SUBMISSION_NOT_GRADED, FEEDBACK_SECTION_NOT_EDITABLE, "
        "FEEDBACK_EDIT_TOO_LONG, or a body that is not the shape above."
    ),
    404: OpenApiResponse(
        description="Not a paper in one of your courses, or the feature is off."
    ),
    409: OpenApiResponse(
        description="FEEDBACK_NOT_READY, or FEEDBACK_BEING_REWRITTEN."
    ),
}
WRITE_ERRORS = {
    **ERRORS,
    412: OpenApiResponse(description="FEEDBACK_EDIT_CONFLICT"),
    428: OpenApiResponse(description="FEEDBACK_VERSION_REQUIRED"),
}
DESCRIPTION = (
    "A teacher edits the AI's written feedback before (or after) the student "
    "sees it (BE-E-08). The AI's words are kept; the student is shown the "
    "edit, never the original. One edit per section: a new save replaces it. "
    "A re-grade or a refresh of the feedback writes new AI words and deletes "
    "the edits (the page warns first). While a re-grade waits for approval "
    "the held words are edited, and their edits apply on approval. Uses no "
    "AI credits."
)


# --- reading ---------------------------------------------------------------------


def _target(row):
    """(wording, its stored words, the row as those words' result)."""
    if row.pending_result is not None:
        view = held_view(row)
        return FeedbackWording.HELD, view.formatted_grade, view
    return FeedbackWording.RELEASED, row.formatted_grade, row


def _refusal(row):
    """The coded refusal for a paper whose feedback can't be edited (W1,
    W2), or None."""
    if not row.feedback:
        return CodedError(
            ReasonCode.SUBMISSION_NOT_GRADED,
            variant="feedback_edits",
            remediation=NO_REMEDIATION,
        )
    wording, stored, _ = _target(row)
    if words_of(stored) is None:
        return CodedError(ReasonCode.FEEDBACK_NOT_READY)
    return None


def rewrite_in_progress(row) -> bool:
    if row.grading_state == GradingState.RUNNING:
        return True
    return BackgroundProcessingTask.objects.filter(
        submission_id=row.pk,
        task_type__in=REWRITE_TASK_TYPES,
        status__in=ACTIVE_TASK_STATUSES,
    ).exists()


def _rows(row, wording):
    return list(FeedbackEdit.objects.filter(submission_id=row.pk, wording=wording))


def _reply(row, *, response_status=status.HTTP_200_OK):
    wording, stored, _ = _target(row)
    words = words_of(stored)
    sections = sections_of(words)
    rows = _rows(row, wording)
    live = live_edits(rows, sections)
    by_section = {edit.section: edit for edit in rows if edit.section in live}
    body = {
        "wording": wording,
        "can_edit": not rewrite_in_progress(row),
        "sections": [
            {
                "section": section,
                "kind": kind,
                "original": original,
                "shown": live.get(section, original),
                "edited": section in live,
                "edited_at": (
                    by_section[section].edited_at if section in by_section else None
                ),
            }
            for section, (kind, original) in sections.items()
        ],
    }
    response = Response(FeedbackEditsReplySerializer(body).data, status=response_status)
    response["ETag"] = version_tag(stored, rows)
    return response


# --- writing ---------------------------------------------------------------------


def _value(item, kind):
    """The value sent for a section of `kind`, checked against the limits
    (owner Q12 A)."""
    section = item["section"]
    if kind == TEXT:
        if "text" not in item:
            raise serializers.ValidationError(
                {"text": [serializers.CharField().error_messages["required"]]}
            )
        text = item["text"]
        if len(text) > MAX_TEXT_CHARACTERS:
            raise _too_long(section, MAX_TEXT_CHARACTERS)
        return text
    if "lines" not in item:
        raise serializers.ValidationError(
            {"lines": [serializers.ListField().error_messages["required"]]}
        )
    lines = item["lines"]
    if len(lines) > MAX_LINES:
        raise CodedError(
            ReasonCode.FEEDBACK_EDIT_TOO_LONG,
            params={"section": section, "limit": MAX_LINES},
            variant="lines",
        )
    if any(len(line) > MAX_LINE_CHARACTERS for line in lines):
        raise _too_long(section, MAX_LINE_CHARACTERS)
    return list(lines)


def _too_long(section, limit):
    return CodedError(
        ReasonCode.FEEDBACK_EDIT_TOO_LONG,
        params={"section": section, "limit": limit},
        display={"limit": f"{limit:,}"},
    )


def _not_editable(section):
    return CodedError(
        ReasonCode.FEEDBACK_SECTION_NOT_EDITABLE, params={"section": section[:64]}
    )


def _expected_tag(request):
    raw = request.headers.get("If-Match")
    if raw is None or not raw.strip():
        raise CodedError(ReasonCode.FEEDBACK_VERSION_REQUIRED)
    value = raw.strip()
    return value[2:] if value.startswith("W/") else value


def _labels(view, section, words):
    """The training labels of an edit of `section` (BE-E-08, QA-ACC-13)."""
    number = section.split(":")[1] if section.startswith("question:") else ""
    level = ""
    feedback = view.feedback if isinstance(view.feedback, dict) else {}
    evaluations = feedback.get("question_evaluations")
    for evaluation in evaluations if isinstance(evaluations, list) else []:
        if (
            isinstance(evaluation, dict)
            and number
            and number_key(evaluation.get("question_number")) == number
            and isinstance(evaluation.get("level_achieved"), str)
        ):
            level = evaluation["level_achieved"]
    criterion = ""
    questions = getattr(view.assignment, "questions", None)
    for question in questions if isinstance(questions, list) else []:
        if not (
            isinstance(question, dict)
            and number
            and level
            and number_key(question.get("question_number")) == number
        ):
            continue
        rubric = question.get("rubric")
        for rubric_level in rubric if isinstance(rubric, list) else []:
            if (
                isinstance(rubric_level, dict)
                and str(rubric_level.get("level", "")).strip().lower()
                == level.strip().lower()
            ):
                criterion = str(rubric_level.get("description") or "")
    formatter_version = words.get(FORMATTER_PROMPT_VERSION)
    return {
        "graded_at": view.graded_at,
        "assignment_id": view.assignment_id,
        "question_number": number,
        "level_achieved": level[:64],
        "criterion_text": criterion,
        "grading_prompt_version": view.grading_prompt_version,
        "formatter_prompt_version": (
            formatter_version[:128] if isinstance(formatter_version, str) else "unknown"
        ),
        "grading_config_version": view.grading_config_version,
        "grading_model": view.grading_model,
        "strictness": view.grading_strictness,
    }


def _locked(request, pk):
    """The row, locked, once every refusal has been checked. Raises a
    CodedError for each."""
    row = (
        StudentSubmission.objects.select_for_update()
        .select_related("assignment")
        .get(pk=pk)
    )
    refusal = _refusal(row)
    if refusal is not None:
        raise refusal
    if rewrite_in_progress(row):
        raise CodedError(ReasonCode.FEEDBACK_BEING_REWRITTEN)
    expected = _expected_tag(request)
    wording, stored, _ = _target(row)
    if expected != version_tag(stored, _rows(row, wording)):
        raise CodedError(ReasonCode.FEEDBACK_EDIT_CONFLICT)
    return row


def _audit(request, row, action_name, *, sections, wording, **counts):
    emit(
        action_name,
        actor=request.user,
        request=request,
        target_type="StudentSubmission",
        target_id=row.pk,
        metadata={
            "assignment_id": str(row.assignment_id),
            "changed_fields": sorted(sections)[:MAX_AUDITED_SECTIONS],
            "wording": wording,
            **counts,
        },
        touches_student_record=True,
    )


def save_edits(request, submission):
    body = FeedbackEditsSaveSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    items = {item["section"]: item for item in body.validated_data["edits"]}
    with transaction.atomic():
        row = _locked(request, submission.pk)
        wording, stored, view = _target(row)
        words = words_of(stored)
        sections = sections_of(words)
        values = {}
        for section, item in items.items():
            if section not in sections:
                raise _not_editable(section)
            values[section] = _value(item, sections[section][0])
        rows = {edit.section: edit for edit in _rows(row, wording)}
        # The safety net's rows (made on other words) go with any write.
        stale = [
            edit.pk
            for edit in rows.values()
            if edit.section not in sections
            or sections[edit.section][1] != edit.original
        ]
        FeedbackEdit.objects.filter(pk__in=stale).delete()
        rows = {section: edit for section, edit in rows.items() if edit.pk not in stale}
        saved, reverted = [], []
        now = timezone.now()
        for section, value in values.items():
            original = sections[section][1]
            existing = rows.get(section)
            if value == original:
                # The AI's own words: no edit (as revert).
                if existing is not None:
                    existing.delete()
                    reverted.append(section)
                continue
            if existing is not None and existing.edited == value:
                continue
            if existing is not None:
                existing.edited = value
                existing.edited_by = request.user
                existing.edited_at = now
                existing.save(update_fields=["edited", "edited_by", "edited_at"])
            else:
                FeedbackEdit.objects.create(
                    submission_id=row.pk,
                    wording=wording,
                    section=section,
                    original=original,
                    edited=value,
                    edited_by=request.user,
                    edited_at=now,
                    **_labels(view, section, words),
                )
            saved.append(section)
        if saved or reverted:
            _audit(
                request,
                row,
                AuditAction.FEEDBACK_EDIT,
                sections=saved + reverted,
                wording=wording,
                count=len(saved),
                reverted_count=len(reverted),
            )
            transaction.on_commit(lambda: invalidate_submission_caches(row))
    return _reply(row)


def revert_edits(request, submission):
    body = FeedbackEditsRevertSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    with transaction.atomic():
        row = _locked(request, submission.pk)
        wording, stored, _ = _target(row)
        sections = sections_of(words_of(stored))
        rows = FeedbackEdit.objects.filter(submission_id=row.pk, wording=wording)
        if not body.validated_data["all"]:
            named = body.validated_data.get("sections") or []
            for section in named:
                if section not in sections:
                    raise _not_editable(section)
            rows = rows.filter(section__in=named)
        removed = list(rows.values_list("section", flat=True))
        rows.delete()
        if removed:
            _audit(
                request,
                row,
                AuditAction.FEEDBACK_REVERT,
                sections=removed,
                wording=wording,
                count=len(removed),
            )
            transaction.on_commit(lambda: invalidate_submission_caches(row))
    return _reply(row)


def _answer(request, view, handler):
    if not getattr(settings, "FEEDBACK_EDITS_ENABLED", False):
        return json_404(request)
    submission = view.get_object()
    try:
        return handler(request, submission)
    except CodedError as error:
        return coded_response(error)


def _read(request, submission):
    refusal = _refusal(submission)
    if refusal is not None:
        raise refusal
    return _reply(submission)


class FeedbackEditsMixin:
    """The three routes, on the submissions viewset."""

    @extend_schema(
        methods=["GET"],
        tags=[TAG],
        operation_id="student_submission_feedback_edits_read",
        summary="Read the AI feedback with your edits",
        description=DESCRIPTION
        + " The ETag names this version, for If-Match on a save or revert.",
        responses={200: FeedbackEditsReplySerializer, **ERRORS},
    )
    @extend_schema(
        methods=["PATCH"],
        tags=[TAG],
        operation_id="student_submission_feedback_edits_save",
        summary="Edit the AI feedback",
        description=DESCRIPTION
        + ' Send each section with "text" (a text section) or "lines" (a list '
        "section). All or nothing. The AI's own words for a section remove "
        "its edit. Limits: 5,000 characters per text, 20 lines per list and "
        "1,000 characters per line.",
        parameters=[IF_MATCH],
        request=FeedbackEditsSaveSerializer,
        responses={200: FeedbackEditsReplySerializer, **WRITE_ERRORS},
        examples=[
            OpenApiExample(
                "Two sections",
                request_only=True,
                value={
                    "edits": [
                        {
                            "section": "question:3:feedback_for_student",
                            "text": "Good start. Next, explain why.",
                        },
                        {
                            "section": "question:3:strengths",
                            "lines": ["You defined the term clearly."],
                        },
                    ]
                },
            )
        ],
    )
    @action(
        detail=True,
        methods=["GET", "PATCH"],
        url_path="feedback-edits",
        url_name="feedback-edits",
    )
    def feedback_edits(self, request, pk=None):
        handler = _read if request.method == "GET" else save_edits
        return _answer(request, self, handler)

    @extend_schema(
        tags=[TAG],
        operation_id="student_submission_feedback_edits_revert",
        summary="Revert edits of the AI feedback",
        description="Deletes your edits of the named sections (or all), so the "
        "student is shown the AI's own words again. A reverted edit can't be "
        "brought back. A section with no edit is left as it is.",
        parameters=[IF_MATCH],
        request=FeedbackEditsRevertSerializer,
        responses={200: FeedbackEditsReplySerializer, **WRITE_ERRORS},
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path="feedback-edits/revert",
        url_name="feedback-edits-revert",
    )
    def revert_feedback_edits(self, request, pk=None):
        return _answer(request, self, revert_edits)
