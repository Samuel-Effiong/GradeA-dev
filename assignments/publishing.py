"""An assignment is published only once it has been processed (owner,
2026-12-02, Q3 = A2).

"Processed" means it has questions: the AI has read the teacher's text and
stored its questions, points and rubric. Until then:

* a request for PUBLISHED that comes with text to process (create,
  create-async, an edit that sends raw_input) is remembered in
  `requested_status` while the assignment is held where it is (a new one in
  DRAFT), and `apply_requested_status` applies it once a save has processed
  the assignment;
* a request for PUBLISHED with nothing to process is refused with
  ASSIGNMENT_NOT_PROCESSED;
* any other status is set as asked and forgets an earlier request.

An assignment that already has questions publishes exactly as before.
"""

from audit.enums import ReasonCode
from AutoGrader.reason_codes import REASON_CODES, CodedError

from .models import AssignmentStatus


class AssignmentNotProcessedError(CodedError):
    """ASSIGNMENT_NOT_PROCESSED (400): publishing an assignment with no
    questions."""

    reason_code = ReasonCode.ASSIGNMENT_NOT_PROCESSED
    status_code = REASON_CODES[ReasonCode.ASSIGNMENT_NOT_PROCESSED].http_status


def is_processed(assignment) -> bool:
    return bool(assignment.questions)


def set_status(assignment, requested, *, processing_follows: bool) -> None:
    """Apply a requested status to `assignment` in memory (the caller
    saves). `processing_follows` says whether this same save hands text to
    the AI. Raises AssignmentNotProcessedError before anything changes."""
    if requested is None:
        return
    if requested == AssignmentStatus.PUBLISHED and not is_processed(assignment):
        if not processing_follows:
            raise AssignmentNotProcessedError(
                detail=f"assignment {assignment.pk} has no questions"
            )
        # Held where it is (a new assignment is DRAFT) until processed.
        assignment.requested_status = AssignmentStatus.PUBLISHED
        return
    assignment.status = requested
    assignment.requested_status = None


def apply_requested_status(assignment) -> None:
    """After a save that processed `assignment`: the remembered status, if
    any, is applied now."""
    if not assignment.requested_status or not is_processed(assignment):
        return
    assignment.status = assignment.requested_status
    assignment.requested_status = None
    assignment.save(update_fields=["status", "requested_status", "updated_at"])
