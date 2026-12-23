from django.contrib import admin
from django.db import transaction

from . import grade_history
from .grading_label import LABEL_FIELDS
from .models import (
    GradeHistoryEntry,
    GradeSource,
    HeldOutcome,
    ReplacedBy,
    StudentSubmission,
)
from .reading_label import READING_LABEL_FIELDS


@admin.register(StudentSubmission)
class StudentSubmissionAdmin(admin.ModelAdmin):
    list_display = ("student", "assignment", "score", "submission_date")
    list_filter = ("submission_date", "assignment")
    search_fields = ("student__email", "assignment__title")
    # The label describes the AI's marking (BE-I-04); only the grading
    # save writes it, so it is shown here and cannot be edited here.
    # So are the six columns of how the answers were read (slice 2), and
    # what produced the current result (Epic I-2).
    readonly_fields = (
        "id",
        "submission_date",
        "result_source",
        *LABEL_FIELDS,
        *READING_LABEL_FIELDS,
    )
    raw_id_fields = ("student", "assignment")
    date_hierarchy = "submission_date"

    def save_model(self, request, obj, form, change):
        """Epic I-2 (PLAN §2.3, Fixer finding 5): an admin's change of a
        result, or of a held result, is recorded in the grade history like
        any other replacement, under the row lock. Making those fields
        read-only instead would remove an ability, which needs the owner."""
        if not change:
            return super().save_model(request, obj, form, change)
        with transaction.atomic():
            stored = StudentSubmission.objects.select_for_update().get(pk=obj.pk)
            if any(
                getattr(stored, name) != getattr(obj, name)
                for name in grade_history.COPIED_FIELDS
                if name not in LABEL_FIELDS
            ):
                grade_history.record_replaced(
                    stored, replaced_by=ReplacedBy.ADMIN_EDIT, actor=request.user
                )
                obj.result_source = GradeSource.ADMIN_EDIT
            if (
                stored.pending_result is not None
                and stored.pending_result != obj.pending_result
            ):
                grade_history.record_replaced(
                    stored,
                    held=True,
                    replaced_by=ReplacedBy.ADMIN_EDIT,
                    held_outcome=HeldOutcome.REPLACED_WHILE_HELD,
                    actor=request.user,
                )
            # What ModelAdmin.save_model does, written out so the grade
            # history guard sees this write (tests_grade_history_guard).
            obj.save()


@admin.register(GradeHistoryEntry)
class GradeHistoryEntryAdmin(admin.ModelAdmin):
    """Epic I-2: the grade history, to look at only (owner, 2026-12-23).
    Entries are made by the writes that replace a grade, never here."""

    list_display = ("submission", "source", "replaced_by", "replaced_at")
    list_filter = ("source", "replaced_by", "held_outcome")
    raw_id_fields = ("submission", "replaced_by_user")
    date_hierarchy = "replaced_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
