import copy
import json
import logging
from datetime import timedelta
from decimal import Decimal
from html import escape

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import NOT_PROVIDED, Q, Value
from django.db.models.functions import Concat
from django.template.loader import render_to_string
from django.utils import timezone

from ai_processor.extraction_flags import REVIEW_FLAG
from ai_processor.extraction_flags import REVIEW_REASON_TYPE as EXTRACTION_FLAG
from ai_processor.extraction_flags import answers_with_flags, flags_from_extraction
from ai_processor.extraction_schemas import BLANK, ILLEGIBLE, NOT_FOUND_IN_DOCUMENT
from ai_processor.grading_run import GradingRun
from ai_processor.reading_run import ReadingRun
from ai_processor.services import (
    AI_CONFIDENCE_THRESHOLD,
    GRADING_ASSIGNMENT_PROMPT,
    REPLY_CORRECTED,
    ai_processor,
    is_readable_answer,
)
from assignments.exceptions import SubmissionEmptyError
from assignments.models import Assignment, AssignmentStatus
from assignments.services import AssignmentProcessingService
from audit import history
from audit.emitter import emit
from audit.enums import AuditAction, AuditOutcome
from AutoGrader.celery import app as celery_app
from AutoGrader.safe_logging import describe_error_for_log
from AutoGrader.tasks import send_email_task
from billing.holds import metered_unit
from classrooms.models import teacher_course_access_q
from classrooms.tasks import student_summary_async
from users.models import CustomUser, UserTypes
from users.services import get_opted_in_school_admins

from . import grade_history, held_hand_edits, score_mismatch
from .exceptions import (
    SUBMISSION_BUSY_FOR_STUDENT,
    SUBMISSION_CLOSED_FOR_STUDENT,
    AssignmentNotOpenError,
    StudentNameUnmatchedError,
    StudentNotOnRosterError,
    SubmissionAlreadyGradedError,
    SubmissionAnswersUnreadableError,
    SubmissionBeingGradedError,
    SubmissionGradedMeanwhileError,
    SubmissionGradingInProgressError,
    SubmissionLimitReachedError,
    SubmissionProcessingInProgressError,
)
from .feedback_edits import (
    CAUSE_DISCARDED,
    CAUSE_REGRADE,
    drop_feedback_edits,
    hand_over_held_edits,
)
from .feedback_projection import grading_result_for_formatter
from .grading_gates import ensure_gradable
from .grading_label import LABEL_FIELDS, STRICTNESS_LABEL_FIELDS, UNLABELLED
from .models import (
    BackgroundProcessingTask,
    BackgroundTaskStatus,
    BackgroundTaskType,
    FeedbackWording,
    GradeSource,
    GradingState,
    HeldOutcome,
    ReplacedBy,
    StudentSubmission,
)
from .reading_label import READING_LABEL_FIELDS, apply_reading_label
from .review_state import (
    ALL_LEFT_OUT,
    ANSWERS_UNREADABLE,
    LOW_CONFIDENCE,
    reported_confidence,
    review_state,
)
from .signals import invalidate_submission_caches
from .strictness import resolve as resolve_strictness
from .task_tracking import (
    cancellable_final_save,
    create_processing_task,
    ensure_task_not_cancelled,
    launch_processing_task,
)

logger = logging.getLogger(__name__)

# How many times a student may submit their own answers to one assignment.
MAX_STUDENT_SUBMISSION_ATTEMPTS = 3


# H-165. `answers` is a JSON column and takes any JSON; the answer document
# and grading read it as a list of objects, one per question. What a stored
# value holds that is not that cannot be printed or graded. It is never an
# error to READ such a row: the document says, in one fixed line of ours,
# that something was left out. The lines are fixed text, never anything
# from the row, and say nothing of grading: a student reads them too.
ANSWERS_NOT_DISPLAYED = "This submission's answers could not be displayed."
SOME_ANSWERS_NOT_DISPLAYED = "Some of this submission's answers could not be displayed."
ANSWERS_UNREADABLE_FOR_TEACHER = (
    "This submission's answers could not be read. Upload the paper again "
    "or re-enter its answers, then grade it."
)


def printable_answers(answers) -> tuple[list, int | str]:
    """The entries of a stored `answers` value that can be printed, and
    what was left out: 0, a count, or ALL_LEFT_OUT when the value is not
    empty and nothing of it can be printed.

    An empty value of any kind leaves nothing out: there was nothing.
    """
    if not answers:
        return [], 0
    if not isinstance(answers, list):
        return [], ALL_LEFT_OUT
    printable = [entry for entry in answers if is_readable_answer(entry)]
    if not printable:
        return [], ALL_LEFT_OUT
    return printable, len(answers) - len(printable)


def is_a_list_of_objects(answers) -> bool:
    """What both writers of `answers` accept. Until H-165 a list holding
    anything else was kept out only by the document builder raising inside
    them; the builder no longer raises, so they refuse it themselves."""
    return isinstance(answers, list) and all(
        is_readable_answer(entry) for entry in answers
    )


def unreadable_answers_log_line(submission, left_out) -> tuple:
    """The one log line for a row whose answers were not all readable: ids
    and the kind of value, never the value. Logged where a document or a
    grade is stored for such a row, not in the builder, which runs on
    every read of an unreleased paper by its student."""
    return (
        "Unreadable answers: submission=%s answers=%s left_out=%s",
        submission.pk,
        type(submission.answers).__name__,
        left_out,
    )


def student_submission_to_html(submission, *, show_grade=True) -> str:
    """
    Converts student submission JSON into a globally standard HTML format
    suitable for rich-text editors (ProseMirror, TinyMCE, Quill, CKEditor, etc).

    `show_grade=False` writes the header exactly as a newly submitted row
    has it, whatever the row holds: no grading time, and the score
    column's own default, printed by the same lines below. It is the form
    a student reads until the grade is released (see
    `answer_document_for_student`).

    Two different escapes are used on purpose. `safe()` escapes plain values
    that must never be markup. `rich()` runs the allowlist over the fields that
    legitimately *are* markup - question_text and answer_html come from the AI
    extractor reading a student-uploaded PDF or image, which makes them
    attacker-influenced, and they land in raw_input and are later rendered in a
    teacher's browser. The assignment renderer has always sanitised the
    equivalent fields; this one did not.
    """

    def safe(val):
        return escape(str(val)) if val else ""

    def rich(val):
        return AssignmentProcessingService.sanitize_ai_html(val) if val else ""

    student_name = submission.student.get_full_name()
    if show_grade:
        graded_at, score = submission.graded_at, submission.score
        if graded_at and score is not None:
            # A graded row prints its score with two decimals whichever
            # path builds the document. Grading and the manual grade hold
            # the score as a float ("7.0"), a row read back holds a decimal
            # ("7.00"), and a genuine zero is falsy, which `safe()` prints
            # as nothing. A row with no grading time is left as it was.
            score = format(Decimal(str(score)), ".2f")
    else:
        # Not `None`: a new row's score is the column's default (zero), and
        # the document of a submitted row is printed from that.
        graded_at = None
        score = StudentSubmission._meta.get_field("score").get_default()

    meta_html = f"""
    <section>

        {rich(submission.assignment.title)}
        <p><strong>Due Date:</strong> {safe(submission.assignment.due_date)}</p>


        <h3>Student Information</h3>
        <p><strong>Name:</strong> {safe(student_name)}</p><br />


        <h3>Submission Metadata</h3>
        <p><strong>Submitted At:</strong> {safe(submission.submission_date.strftime("%Y-%m-%d"))}</p>
        <p><strong>Graded At:</strong>
        {safe(graded_at.strftime("%Y-%m-%d")) if graded_at else "Not graded yet"}</p>
        <p><strong>Score:</strong>
        {safe(score) if score is not None else "Not graded yet"}</p>
    </section>
    <hr/><br/>
    """

    questions_html = "<section><h3>Student Responses</h3>"

    # Never raises on the shape of `answers` (H-165). The two levels of
    # indentation are kept: the text below is part of the document.
    printable, left_out = printable_answers(submission.answers)
    if printable:
        # H-253: each answer with its own flag, from the paper's stored ones.
        printable = answers_with_flags(
            printable, getattr(submission, "extraction_flags", None)
        )
        for ans in printable:
            answer_html = rich(ans.get("answer_html"))
            if answer_html:
                status = "Answered"
            else:
                # H-253: an answer not found or not read is not "skipped".
                status, empty = EMPTY_ANSWER_WORDING.get(
                    ans.get("answer_status"), ("Skipped", "No answer submitted.")
                )
                answer_html = f"<em>{empty}</em>"
            flag = ans.get(REVIEW_FLAG)
            flag_html = (
                f"<p><strong>Flagged for review:</strong> "
                f"{safe(flag.get('message'))} {safe(flag.get('detail'))}</p>"
                if isinstance(flag, dict)
                else ""
            )

            questions_html += f"""
            <article style="margin-bottom: 24px;">
                <h4>Question {safe(ans.get('question_number'))}</h4>
                {rich(ans.get('question_text'))}

                <div>
                    <strong>Student Answer:</strong>
                    <div style="margin:8px 0; padding:10px; border-left:4px solid #ccc;">
                        {answer_html}
                    </div>
                </div>

                <p><strong>Status:</strong> {status}</p>{flag_html}
            </article>
            """

    if left_out:
        line = (
            ANSWERS_NOT_DISPLAYED
            if left_out == ALL_LEFT_OUT
            else SOME_ANSWERS_NOT_DISPLAYED
        )
        questions_html += f"<p><em>{escape(line, quote=False)}</em></p>"

    questions_html += "</section>"

    return f"""
    <article class="student-submission">
        {meta_html}
        {questions_html}
    </article>
    """


def answer_document_for_student(submission):
    """The answer document as a student may read it.

    The one place a student-facing reader gets `raw_input` from (H-130). A
    student must not learn that a grade exists before the teacher releases
    it, and the stored document says so in its header ("Graded At",
    "Score") from the moment grading saves it.

    So until release the student always gets the document rebuilt from the
    row in its ungraded form, and after release the stored one. Always,
    not "once it is graded": there is then no reading of the row's grading
    columns to get wrong (a new row already has a score, the default
    zero), and since the rebuild happens before grading as well as after,
    grading changes nothing the student reads.

    Nothing stored is rewritten, and staff read the stored document as
    before. Rebuilding loses no text: every writer of `raw_input` builds
    it from the row with `student_submission_to_html` (upload, grading,
    the raw-text edit, the lazy rebuild on a read). What it gives up:
    before release the header follows the assignment's current title and
    due date and the student's current name, not those at upload time.

    A row with no stored document is served as it is: nothing is made up
    for a submission that is still being processed.
    """
    if submission.is_published or not submission.raw_input:
        return submission.raw_input
    return AssignmentProcessingService.html_to_prosemirror_text(
        student_submission_to_html(submission, show_grade=False)
    )


# Celery's hard kill point for one grading run - grade_engine_async sets
# this as its time_limit (see assignments.tasks), and the Redis broker
# visibility_timeout in settings is sized above it. Referenced by name in
# AutoGrader/settings.py's CELERY_BROKER_TRANSPORT_OPTIONS comment.
GRADING_TASK_TIME_LIMIT_SECONDS = 25 * 60

# How long a RUNNING grading claim may sit before another worker is allowed
# to steal it. Generous on purpose: a legitimate run is several sequential AI
# calls with retries, so a tight window would let a slow-but-alive run be
# stolen and double-billed - the exact problem the claim exists to prevent.
# Derived from (not merely near) the task's hard kill point: a worker that
# somehow ran past the kill point is dead by the time this window elapses,
# so a stale claim really is abandoned rather than merely slow.
GRADING_CLAIM_STALE_AFTER = timedelta(seconds=GRADING_TASK_TIME_LIMIT_SECONDS + 5 * 60)


def graded_since(moment):
    """The papers whose newest result - graded, held for approval, or typed
    by the teacher - is later than `moment`. For a scheduled grading, the
    time it was scheduled for: then this is a second delivery of its message,
    which has no tracked task to tell it so, or the teacher got there first."""
    return (
        Q(graded_at__gt=moment)
        | Q(pending_graded_at__gt=moment)
        | Q(regraded_at__gt=moment)
    )


def _claim_submission_for_grading(
    submission_id, only_if_ungraded=False, scheduled_for=None
):
    """
    Atomically claim a submission for grading (C3). Returns True if the
    claim was acquired.

    A single conditional UPDATE, so two concurrent claimants (a Celery
    redelivery racing the still-running original, or a double-clicked
    grade button) serialize on the row lock and exactly one wins: the
    loser's UPDATE re-evaluates the WHERE clause against the winner's
    committed RUNNING state and matches zero rows.

    Claimable states: anything that is not a *fresh* RUNNING claim - IDLE,
    DONE (legitimate re-grade), FAILED, and a RUNNING claim older than
    GRADING_CLAIM_STALE_AFTER (left behind by a crashed/killed worker).

    H-215a: with only_if_ungraded the same UPDATE also requires graded_at
    to be empty, so an automatic run never grades a paper graded since it
    was queued. The check and the claim are one statement, so a grade
    committed before the claim is always seen. `scheduled_for` does the same
    for a paper graded since that time.
    """
    now = timezone.now()
    stale_cutoff = now - GRADING_CLAIM_STALE_AFTER
    candidates = StudentSubmission.objects.filter(pk=submission_id)
    if only_if_ungraded:
        candidates = candidates.filter(graded_at__isnull=True)
    if scheduled_for:
        candidates = candidates.exclude(graded_since(scheduled_for))
    claimed = candidates.exclude(
        grading_state=GradingState.RUNNING,
        grading_started_at__gt=stale_cutoff,
    ).update(grading_state=GradingState.RUNNING, grading_started_at=now)
    if claimed:
        # H-1 Stage 3 (pre-existing staleness P1): .update() bypasses
        # post_save, and only the FAILED release path below invalidated -
        # a successful claim left the teacher's cached submission list
        # showing the pre-grading state for the whole run.
        submission = (
            StudentSubmission.objects.select_related("assignment__course__teacher")
            .filter(pk=submission_id)
            .first()
        )
        if submission is not None:
            invalidate_submission_caches(submission)
    return bool(claimed)


#: How often a grading that waits for a cancelled run asks again, and at most
#: how many times: by then that run's claim is stale, so anyone may take it.
GRADING_WAIT_SECONDS = 15
GRADING_WAIT_TRIES = (
    int(GRADING_CLAIM_STALE_AFTER.total_seconds()) // GRADING_WAIT_SECONDS + 1
)


def last_claimed_by_a_cancelled_run(submission_id):
    """Whether the paper's newest grading claim is one of a run the user
    cancelled. That run keeps it until its AI call ends and saves no grade, so
    a new run waits for it; any other run holding it will grade the paper.

    The claim names no run, but its time does: made while the cancelled task
    existed, soon after it started and before its cancel. A task cancelled
    before a worker took it, or while it waited itself, has no started_at and
    claimed nothing. "Soon" leaves out a dead task cancelled late, whose stale
    claim a live run took over. Left out too: a task delivered again long after
    its first worker died, then cancelled. A new run skips then: no grade, but
    never a second charge."""
    claimed_at = (
        StudentSubmission.objects.filter(pk=submission_id)
        .values_list("grading_started_at", flat=True)
        .first()
    )
    return (
        claimed_at is not None
        and BackgroundProcessingTask.objects.filter(
            submission_id=submission_id,
            task_type__in=(
                BackgroundTaskType.SUBMISSION_GRADING,
                BackgroundTaskType.BATCH_SUBMISSION_GRADING,
            ),
            status=BackgroundTaskStatus.CANCELLED,
            # A NULL never matches. Half: a claim is seconds from the start, and
            # a held paper's started_at is set again just after its claim.
            started_at__gt=claimed_at - GRADING_CLAIM_STALE_AFTER / 2,
            created_at__lte=claimed_at,
            cancel_requested_at__gte=claimed_at,
        ).exists()
    )


def _mark_grading_claim_failed(submission_id):
    """Release a held claim after a failed run so the submission is
    immediately re-gradable (FAILED is a claimable state). Only a claim still
    held: an error after the grade was saved leaves a graded paper (DONE)."""
    StudentSubmission.objects.filter(
        pk=submission_id, grading_state=GradingState.RUNNING
    ).update(grading_state=GradingState.FAILED)
    # .update() bypasses post_save, so the cache-invalidation receiver
    # (students.signals.clear_student_submission_cache) never fires -
    # without this a failed submission keeps serving its cached
    # pre-failure detail (grading_state RUNNING) for up to CACHE_TTL, and
    # nobody sees that the run needs retrying. Uses the receiver's own
    # helper so the generation bumps can't drift from what a normal save()
    # would have invalidated.
    submission = (
        StudentSubmission.objects.select_related("assignment__course__teacher")
        .filter(pk=submission_id)
        .first()
    )
    if submission is not None:
        invalidate_submission_caches(submission)


# Every column the grading pipeline is allowed to write. The final save is
# restricted to these (not a full-row save) because a run takes minutes,
# and the in-memory instance was loaded before it started: a full save
# would write back the stale copy of every OTHER column - a re-upload's
# `answers`/`attempt_count`, a publish's `is_published` - silently
# reverting whatever landed in between.
# `formatted_grade` is among them to be CLEARED, never to be written back:
# see _populate_and_save_grade (H-146).
GRADING_RESULT_FIELDS = (
    "ai_graded_at",
    "ai_grading_completed_at",
    "score",
    "ai_score",
    "max_points",
    "score_percentage",
    "feedback",
    "formatted_grade",
    "grading_confidence",
    "graded_at",
    "grading_state",
    "needs_review",
    "review_reasons",
    "review_severity",
    "review_tier",
    "raw_input",
    # BE-I-04: the grade's label, written by this same UPDATE, so a grade
    # and its label cannot disagree and a grade cannot be missing its label.
    *LABEL_FIELDS,
    # Epic I-2 push 2: where the level came from and its version.
    *STRICTNESS_LABEL_FIELDS,
)


# H-279 (owner, 2026-11-02): an AI re-grade of a RELEASED grade is held for
# the teacher. Every column the grading run would have written goes, whole,
# into `pending_result`; the released columns - and so every reader a
# student or an analytic has - stay as they were until the teacher approves
# it (promote_pending: the publish routes, or a hand edit).
HELD_RESULT_FIELDS = tuple(
    name for name in GRADING_RESULT_FIELDS if name != "grading_state"
)
#: What the held save writes: the run's own state and the held result.
HELD_SAVE_FIELDS = ("grading_state", "pending_result", "pending_graded_at")
#: What a promotion writes: the released columns and the emptied hold.
PROMOTION_FIELDS = (*HELD_RESULT_FIELDS, "pending_result", "pending_graded_at")


def holds_a_released_grade(row) -> bool:
    """A grade a student can read: released, and graded. A published row
    with no grade (not reachable through the publish routes) holds none, so
    its first grading writes as any first grading does."""
    return bool(row.is_published) and row.graded_at is not None


def _missing_held_value(field):
    """A column a held result saved by older code does not name (Epic I-2,
    Fixer finding 3): its database default, else None where the column
    allows it, else its model default. An explicit None would defeat the
    database default and break a NOT NULL column at the promotion's save."""
    db_default = field.db_default
    if db_default is not NOT_PROVIDED:
        return getattr(db_default, "value", db_default)
    if field.null:
        return None
    return field.get_default()


def held_values(pending_result) -> dict:
    """The held result as column values, each through its model field. A
    column the held result does not name reads as its default
    (_missing_held_value)."""
    values = {}
    for name in HELD_RESULT_FIELDS:
        field = StudentSubmission._meta.get_field(name)
        values[name] = (
            field.to_python(pending_result[name])
            if name in pending_result
            else _missing_held_value(field)
        )
    return values


def held_view(row):
    """A copy of `row` reading as if its held result were released. For
    the readers that word or record the held result; never saved."""
    view = copy.copy(row)
    for name, value in held_values(row.pending_result).items():
        setattr(view, name, value)
    return view


def held_result_stamp(row) -> str:
    """grading_result_stamp of the held result (H-145): its grading time and
    the row's regrade time. A promotion makes the released stamp this one,
    so a task queued for a held result writes wherever the result is."""
    return "|".join(
        moment.isoformat() if moment else ""
        for moment in (row.pending_graded_at, row.regraded_at)
    )


def _hold_if_released(submission) -> bool:
    """Called under the final save's transaction. If the row, read under its
    lock now, holds a released grade, the result on `submission` is held:
    only the run's state and the held result are written, and `submission`
    is left reading the released columns again. Decided here, at the save,
    because a publish can land while the AI call runs."""
    stored = StudentSubmission.objects.select_for_update().get(pk=submission.pk)
    actor = getattr(submission, "_history_actor", None)
    if not holds_a_released_grade(stored):
        # Epic I-2: the result this grading replaces (none at a first
        # grading) goes to the history first, under this lock.
        grade_history.record_replaced(
            stored, replaced_by=ReplacedBy.AI_GRADING, actor=actor
        )
        return False
    # Epic I-2: a newer held result replaces the held one, which today
    # would be lost: it goes to the history first.
    grade_history.record_replaced(
        stored,
        held=True,
        replaced_by=ReplacedBy.AI_REGRADE_HELD,
        held_outcome=HeldOutcome.REPLACED_WHILE_HELD,
        actor=actor,
    )
    payload = json.loads(
        json.dumps(
            {name: getattr(submission, name) for name in HELD_RESULT_FIELDS},
            cls=DjangoJSONEncoder,
        )
    )
    held_at = submission.graded_at
    for name in HELD_RESULT_FIELDS:
        setattr(submission, name, getattr(stored, name))
    submission.is_published = stored.is_published
    submission.pending_result = payload
    submission.pending_graded_at = held_at
    fields = HELD_SAVE_FIELDS
    if held_hand_edits.keeps_released_time(stored.pending_result):
        # The hand edit this replaces is gone, and its time with it.
        submission.regraded_at = held_hand_edits.released_regraded_at(stored)
        fields = (*fields, "regraded_at")
    submission.save(update_fields=fields)
    submission._held = True
    return True


def take_held_result(row) -> bool:
    """Put `row`'s held result into its released columns, in memory, and
    empty the hold. The caller saves PROMOTION_FIELDS, under the row lock.
    Returns whether there was one."""
    if row.pending_result is None:
        return False
    for name, value in held_values(row.pending_result).items():
        setattr(row, name, value)
    # The JSON copy of a time is cut to milliseconds (DjangoJSONEncoder);
    # the column is whole. The released grading time must be the held
    # stamp's exactly, or the held result's formatting task, queued with
    # that stamp, would find itself superseded once the result is released.
    row.graded_at = row.pending_graded_at
    row.pending_result = None
    row.pending_graded_at = None
    return True


def promote_pending(submission_id, *, actor, notify=True):
    """Release a held re-grade (H-279): the teacher's approval. Returns the
    promoted row, or None when nothing is held.

    Under the row lock, so of two approvals one promotes and the other finds
    nothing (owner, 2026-11-03: the newest held result is released). One
    instance save: the GRADE_CHANGE, the cache invalidation and the final
    grade follow from it. After the commit, and only for a promotion, the
    student is told as for any grade update (a row that is not released is
    told by its release instead) and the AI summary is refreshed (Q3)."""
    with transaction.atomic():
        row = StudentSubmission.objects.select_for_update().get(pk=submission_id)
        # Epic I-2: the released result this approval replaces, with its
        # edits, before take_held_result changes the row in memory.
        replaced = grade_history.snapshot(row)
        # Owner, 2026-12-23 (SM Q1): a held hand edit is released as the
        # teacher's edit, and refreshes no AI summary (owner, 2026-12-02).
        by_hand = held_hand_edits.by_hand(row.pending_result)
        released = copy.copy(row)
        if not take_held_result(row):
            return None
        if by_hand:
            # The changed questions ride on this save's one GRADE_CHANGE, as
            # on a hand edit's own (owner 2026-12-02, Q4 = B).
            question_before, question_after = held_hand_edits.question_changes(
                released, row
            )
            if question_after:
                history.add_change(
                    row,
                    before={"question_scores": question_before},
                    after={"question_scores": question_after},
                )
        grade_history.write(
            replaced,
            replaced_by=(
                ReplacedBy.TEACHER_EDIT if by_hand else ReplacedBy.AI_REGRADE_APPROVED
            ),
            actor=actor,
        )
        # Epic E3 (owner Q6, Q7): the old released words go, and their
        # edits with them; the edits made on the held words come in.
        hand_over_held_edits(row)
        fields = (*PROMOTION_FIELDS, "result_source")
        if by_hand:
            row.result_source = GradeSource.TEACHER_EDIT
            # As a hand edit always has: a formatting task queued for the
            # result before this release no longer writes.
            row.was_regraded = True
            row.regraded_at = timezone.now()
            fields = (*fields, "was_regraded", "regraded_at")
        else:
            row.result_source = GradeSource.AI_REGRADE_APPROVED
        row.save(update_fields=fields)
        tell = notify and row.is_published
        transaction.on_commit(
            lambda: _after_promotion(row, actor, tell, summary=not by_hand)
        )
    return row


def discard_pending(submission_id, *, actor):
    """Keep the current result: throw away the held re-grade (Epic I-2,
    PLAN §2.4, owner Q2). Returns the row, or None when nothing is held.

    Under the row lock. The held result and its held edits go to the
    history (held_outcome=discarded), then the hold is emptied. The released
    result, its edits and what the student sees do not change. No AI call
    and no credits."""
    with transaction.atomic():
        row = StudentSubmission.objects.select_for_update().get(pk=submission_id)
        if row.pending_result is None:
            return None
        grade_history.record_replaced(
            row,
            held=True,
            replaced_by=ReplacedBy.DISCARDED,
            held_outcome=HeldOutcome.DISCARDED,
            actor=actor,
        )
        drop_feedback_edits(row, FeedbackWording.HELD, cause=CAUSE_DISCARDED)
        # A discarded hand edit takes its time with it.
        row.regraded_at = held_hand_edits.released_regraded_at(row)
        row.pending_result = None
        row.pending_graded_at = None
        row.save(update_fields=["pending_result", "pending_graded_at", "regraded_at"])
        # One GRADE_CHANGE, ids only: the released grade did not change, the
        # held one was discarded (PLAN §2.4).
        emit(
            AuditAction.GRADE_CHANGE,
            actor=actor,
            target_type="StudentSubmission",
            target_id=row.pk,
            outcome=AuditOutcome.SUCCESS,
            metadata={
                "assignment_id": str(row.assignment_id),
                "student_id": str(row.student_id),
                "source": "held_regrade_discarded",
            },
            touches_student_record=True,
        )
    return row


def promote_all_pending(queryset, *, actor):
    """promote_pending for every row of `queryset` holding a re-grade, each
    under its own lock, in pk order. Returns how many were released."""
    held = queryset.filter(pending_graded_at__isnull=False).order_by("pk")
    return sum(
        promote_pending(pk, actor=actor) is not None
        for pk in list(held.values_list("pk", flat=True))
    )


def _after_promotion(row, actor, tell, summary=True):
    if tell:
        try:
            notify_student_of_graded_submission(row, is_update=True)
        except Exception:
            logger.exception(
                "Failed to notify student of a released re-grade",
                extra={"submission_id": str(row.id)},
            )
    if summary:
        refresh_student_summary(row, actor)


def refresh_student_summary(row, actor):
    """The AI student summary, refreshed once per approval of a held
    re-grade (publish or publish-all; H-279). A hand edit does not refresh
    it (owner, 2026-12-02). Called after the change has committed; a dispatch failure is
    logged, never raised: the grade is already saved."""
    try:
        student_summary_async.delay(
            str(row.student_id),
            str(actor.id),
            str(row.assignment.course_id),
        )
    except Exception as exc:
        logger.error(
            "Failed to dispatch the AI summary after a grade change: "
            "submission=%s %s",
            row.id,
            describe_error_for_log(exc),
            extra={"submission_id": str(row.id)},
        )


# Review-queue ordering and tiers: students/review_state.py (R1), shared
# with the 0037 cleanup migration.


def _whole_count(value):
    """A count read back out of a saved grading result: never raises."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


#: H-253: what the answer document says for an answer with no text, by its
#: status: (status line, the line in the answer's place).
EMPTY_ANSWER_WORDING = {
    BLANK: ("Left blank", "Left blank."),
    NOT_FOUND_IN_DOCUMENT: (
        "Not found in the upload",
        "No answer could be found for this question in the upload.",
    ),
    ILLEGIBLE: ("Could not be read", "This answer could not be read from the upload."),
}

#: H-242: the columns a new reading of a paper owns for its review state.
EXTRACTION_REVIEW_FIELDS = (
    "extraction_flags",
    "needs_review",
    "review_reasons",
    "review_severity",
    "review_tier",
)


def _extraction_flag_reason(flag):
    """One extraction flag as a review-queue reason."""
    return {"type": EXTRACTION_FLAG, **flag}


def apply_extraction_flags(submission, extraction_result):
    """H-242: set what the reader noticed about a new reading of a paper,
    and the review state it calls for, on `submission` (not saved).

    A new reading replaces the paper's answers, so it replaces the review
    state too: every reason on file was about the answers being replaced.
    A paper with no flags is taken off the queue; a paper with any is put
    on it with the reader's reasons. Grading later rebuilds the reasons and
    keeps these (_populate_and_save_grade).

    H-253: the answer document prints each answer's flag, so call this
    before it is built."""
    flags = flags_from_extraction(extraction_result)
    submission.extraction_flags = flags
    filed = [_extraction_flag_reason(flag) for flag in flags]
    if filed:
        submission.needs_review = True
        submission.review_reasons = filed
        submission.review_severity, submission.review_tier = review_state(filed)
    else:
        submission.needs_review = False
        submission.review_reasons = None
        submission.review_severity = None
        submission.review_tier = None
    return flags


def _coerce_confidence(value):
    """Clamp a model-reported 0-100 confidence to a safe int; the DB field
    is non-nullable, and the model can emit null or junk here."""
    try:
        confidence = int(float(value))
    except (TypeError, ValueError):
        return 0
    return min(100, max(0, confidence))


def emit_grading_completed(submission, *, actor, before, task_id=None):
    """The one GRADING_COMPLETED event for an AI grading, from either path
    (the Celery task, or the synchronous grade route).

    Epic A S4 (SM note 2 and R2): the grade's before/after go on this event,
    in its before/after columns, and the grading save itself writes no
    GRADE_CHANGE. `before` is `history.snapshot(submission)` taken before
    `grade_engine` ran; the after is read back from the saved row."""
    # BE-A-09 #2: the model that actually served THIS grading run - not
    # necessarily MAIN_MODEL, since OpenRouter may have routed to one of
    # GRADING_FALLBACK_MODELS or, for a call with an image,
    # IMAGE_FALLBACK_MODELS (H-205) - is already captured on the graded result as
    # `grading_model` (ai_processor/services.py) and threaded onto the
    # submission via `submission.feedback = grading`. Reading it back here is
    # the only way this emit, which only sees the persisted submission,
    # learns it too.
    # H-279: a held re-grade released nothing, so its before/after (of the
    # released columns) are empty; what it produced is the held result,
    # which is what the model and the label below are read from.
    held = getattr(submission, "_held", False)
    graded = held_view(submission) if held else submission
    grading_model = (
        graded.feedback.get("grading_model")
        if isinstance(graded.feedback, dict)
        else None
    )
    # BE-I-04: when the submission carries a label, the entry says what the
    # label says, and carries the run's lists of models and the
    # classification of its fresh calls. `_grading_run` is set by
    # _populate_and_save_grade on the instance it saved.
    #
    # The fallback above, and an entry without the keys below, exist for
    # OLD entries only: a submission graded by code older than this slice,
    # or one in flight at a deploy. No production caller emits without a
    # run: both callers pass the instance grade_engine returned
    # (students/tests_grading_label_written.py pins the call sites).
    label_metadata = {}
    run = getattr(submission, "_grading_run", None)
    if isinstance(run, GradingRun) and graded.grading_model != UNLABELLED:
        grading_model = graded.grading_model.replace("@", "(at)")[:128]
        label_metadata = {
            "grading_config_version": graded.grading_config_version,
            "strictness": graded.grading_strictness,
            "fresh_backup_used": run.fresh_backup_used(),
            **run.audit_models(),
        }
    changed_before, changed_after = history.grade_change(
        before, history.snapshot(submission)
    )
    return emit(
        AuditAction.GRADING_COMPLETED,
        actor=actor,
        request=None,
        target_type="StudentSubmission",
        target_id=submission.id,
        outcome=AuditOutcome.SUCCESS,
        before=changed_before,
        after=changed_after,
        metadata={
            "assignment_id": str(submission.assignment_id),
            "submission_id": str(submission.id),
            "task_id": str(task_id) if task_id else None,
            "model": grading_model,
            # S5 (NFR-OBS-04): the exact grading prompt behind this grade.
            "prompt_version": (
                run.prompt_version
                if label_metadata
                else GRADING_ASSIGNMENT_PROMPT.version
            ),
            **label_metadata,
            **({"held_for_approval": True} if held else {}),
        },
    )


def _refuse_unreadable_answers(submission):
    """Put a paper whose answers hold nothing readable in the teacher's
    review queue and refuse to grade it (H-165). Before the claim and
    before any paid call. An instance save, not a queryset update: the
    queue is read through caches that a save's signal refreshes."""
    row = StudentSubmission.objects.get(pk=submission.pk)
    kept = [
        reason
        for reason in row.review_reasons or []
        if not (isinstance(reason, dict) and reason.get("type") == ANSWERS_UNREADABLE)
    ]
    row.needs_review = True
    row.review_reasons = kept + [{"type": ANSWERS_UNREADABLE, "left_out": ALL_LEFT_OUT}]
    row.review_severity, row.review_tier = review_state(row.review_reasons)
    row.save(
        update_fields=[
            "needs_review",
            "review_reasons",
            "review_severity",
            "review_tier",
        ]
    )
    logger.warning(*unreadable_answers_log_line(row, ALL_LEFT_OUT))
    raise SubmissionAnswersUnreadableError(ANSWERS_UNREADABLE_FOR_TEACHER)


def grade_engine(
    user,
    submission,
    processing_task_id=None,
    only_if_ungraded=False,
    on_saved=None,
    scheduled_for=None,
    strictness=None,
):
    """Grade one paper and save the result. `on_saved(submission)` runs last in
    the transaction that saves it, with the tracked task's row locked: what it
    writes is saved with the grade, or not at all. `scheduled_for`: the time of
    a scheduled run, which skips a paper graded since."""
    # FR-A-06 #7 (S6d): nothing to grade against -> 409 RUBRIC_MISSING,
    # before the claim, the AI call and any charge. Every grading path
    # comes through here, including scheduled and automatic runs, which
    # re-check at run time because the rubric can be removed meanwhile.
    ensure_gradable(submission.assignment)

    if printable_answers(submission.answers)[1] == ALL_LEFT_OUT:
        _refuse_unreadable_answers(submission)

    if not _claim_submission_for_grading(
        submission.id,
        only_if_ungraded=only_if_ungraded,
        scheduled_for=scheduled_for,
    ):
        # H-215a: an automatic run that lost the claim because the paper
        # was graded meanwhile skips it; otherwise another run holds it.
        if (
            only_if_ungraded
            and StudentSubmission.objects.filter(
                pk=submission.id, graded_at__isnull=False
            ).exists()
        ):
            raise SubmissionGradedMeanwhileError(
                f"Submission {submission.id} was graded after it was queued."
            )
        if (
            scheduled_for
            and StudentSubmission.objects.filter(
                graded_since(scheduled_for), pk=submission.id
            ).exists()
        ):
            raise SubmissionGradedMeanwhileError(
                f"Submission {submission.id} was graded after it was scheduled."
            )
        raise SubmissionGradingInProgressError(
            f"Submission {submission.id} is already being graded."
        )

    # Keep the in-memory instance in sync with the claim we just wrote, so
    # the pipeline's final full save can't clobber the claim fields with
    # stale pre-claim values. graded_at as it is now, not as it was loaded:
    # it decides whether this run is a re-grade.
    submission.refresh_from_db(
        fields=["grading_state", "grading_started_at", "graded_at"]
    )

    try:
        return _run_grading_pipeline(
            user, submission, processing_task_id, on_saved, strictness=strictness
        )
    except BaseException:
        _mark_grading_claim_failed(submission.id)
        raise


def _populate_and_save_grade(
    submission, grading, processing_task_id, run=None, on_saved=None, actor=None
):
    """
    Write an AI grading result onto the submission and persist it,
    together with the grade's label (BE-I-04): what produced this grade.

    THE GRADING RECORD (BE-I-04). Each grade that is later replaced is
    copied whole, label included, into the grade history
    (students.GradeHistoryEntry; Epic I-2, owner Q1 A, 2026-12-23): a
    re-grade copies the result it replaces there first, under the row
    lock, then overwrites the score and the label.

    The label is derived from `run` (ai_processor/grading_run.py): the
    run's one reading of the settings, and the models our code read from
    the provider's kept replies. It is set on the same instance and saved
    by the same UPDATE as the score. It travels beside `grading`, never
    inside it: `grading` is saved whole as the feedback and is sent on to
    another AI call. A caller that hands over no run (nothing in
    production does) gets the label of a run that made no AI call.

    Split out of _run_grading_pipeline so the whole grade-then-persist
    sequence sits inside one billing_refund_scope: everything in here can
    raise (a malformed summary, a ProseMirror conversion failure, the save
    itself), and every one of those failures must refund the run rather
    than charge for a grade that never landed.
    """
    ensure_task_not_cancelled(processing_task_id)
    submission.ai_grading_completed_at = timezone.now()

    # The pipeline recomputes and clamps all arithmetic before returning
    # (AIProcessor._finalize_grading_result), so grading_summary is
    # guaranteed present on any AI-produced result - this guard exists so a
    # malformed result from any other source fails loudly here instead of
    # persisting an unusable grade or raising an opaque KeyError.
    grading_summary = (
        grading.get("grading_summary") if isinstance(grading, dict) else None
    )
    if not isinstance(grading_summary, dict):
        raise ValueError(
            "Grading result has no grading_summary - refusing to persist it."
        )

    try:
        grading_score = round(float(grading_summary["total_score"]), 2)
        max_points = int(float(grading_summary["max_total_points"]))
        percentage = round(float(grading_summary["percentage"]), 2)
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"Grading summary is malformed: {e}") from e

    submission.score = grading_score
    submission.ai_score = grading_score
    submission.max_points = max_points
    submission.score_percentage = percentage

    submission.feedback = grading
    submission.grading_confidence = _coerce_confidence(
        grading.get("grading_confidence")
    )
    submission.graded_at = timezone.now()
    submission.grading_state = GradingState.DONE
    # The formatted grade words the PREVIOUS result, and its first sentence
    # states the previous score. Cleared by the same UPDATE that writes the
    # new score, as the manual grade does (H-144): until the follow-up task
    # has worded this result, and for good if that task fails, a student
    # reads no formatted grade rather than a wrong one. A first grading has
    # nothing to clear. The follow-up is queued only after this save has
    # committed, so its text is never the one cleared here.
    submission.formatted_grade = None

    # Review queue: every source below that applies is filed, accumulated
    # rather than chained (a paper can have a missing answer AND an upload
    # flag). Explicitly RESET on every grading run: a re-grade whose
    # reasons are gone must clear a stale flag from an earlier run.
    #
    # R1 (owner, 2026-11-12): the blind second grader no longer files
    # anything here. Its result - a disagreement, or "unavailable" when it
    # was refused for credits - stays in feedback['second_opinion'] for our
    # own checks (grading_eval, benchmark); a teacher is not shown it.
    # Tier and severity come from the reasons (students/review_state.py).
    reasons: list = []

    # Source 1: we graded a question without having the student's answer.
    # ALWAYS critical, and always sorted to the very top of the queue.
    # Every other review reason is a judgement call about a grade we are
    # confident is at least *about* the right work; this one says we may
    # not have the student's work at all, which is a data-integrity
    # failure, not a marking disagreement. Scoring it 0 may still be
    # correct — but that is a conclusion for a human to reach, not one
    # the system is entitled to reach silently.
    for missing in grading.get("answers_not_found") or []:
        reasons.append(
            {
                "type": "answer_not_found",
                "question_number": missing.get("question_number"),
                "answer_status": missing.get("answer_status"),
                "score_awarded": missing.get("score_awarded"),
                "max_points": missing.get("max_points"),
            }
        )

    # Source 3 (H-154): the AI's reply did not hold exactly one evaluation
    # per question, and the arithmetic authority left a repeat or a stray
    # out of the sum (AIProcessor._finalize_grading_result). The grade is
    # the cautious one, but it was made from a reply that was wrong in
    # shape, so a teacher looks at it. Moderate: nothing measures how far
    # off it may be. Numbers and counts only.
    note = grading.get("score_calculation_verification")
    if isinstance(note, dict) and note.get("verification_status") == REPLY_CORRECTED:
        repeated = [
            item
            for item in note.get("repeated_evaluations_dropped") or []
            if isinstance(item, dict)
        ]
        reasons.append(
            {
                "type": "ai_reply_corrected",
                "repeated_questions": [
                    item.get("question_number") for item in repeated
                ],
                "repeated_dropped": sum(
                    _whole_count(item.get("dropped")) for item in repeated
                ),
                "unmatched_dropped": _whole_count(
                    note.get("unmatched_evaluations_dropped")
                ),
            }
        )

    # Source 4 (H-165): the stored answers were not all readable. What
    # could not be read was not graded and is not in the document, so a
    # teacher looks at the paper. Critical, as an answer that was not
    # found: the grade may not be about all of the student's work.
    left_out = printable_answers(submission.answers)[1]
    if left_out:
        reasons.append({"type": ANSWERS_UNREADABLE, "left_out": left_out})
        logger.warning(*unreadable_answers_log_line(submission, left_out))

    # Source 5 (H-242): what the reader noticed when the paper was read.
    # An answer it could not find or read is already in Source 1, and gets
    # the reader's message there; every other flag is filed as its own.
    key = ai_processor._question_number_key
    flags = [
        flag
        for flag in (
            submission.extraction_flags
            if isinstance(submission.extraction_flags, list)
            else []
        )
        if isinstance(flag, dict)
    ]
    flag_by_question = {
        key(flag.get("question_number")): flag
        for flag in flags
        if flag.get("question_number") is not None
    }
    in_source_1 = set()
    for reason in reasons:
        if reason.get("type") != "answer_not_found":
            continue
        question = key(reason.get("question_number"))
        in_source_1.add(question)
        flag = flag_by_question.get(question)
        if flag is not None:
            reason["message"] = flag.get("message")
            reason["detail"] = flag.get("detail")
    for flag in flags:
        number = flag.get("question_number")
        if number is not None and key(number) in in_source_1:
            continue
        reasons.append(_extraction_flag_reason(flag))

    # Source 6 (owner, 2026-12-13): the total doesn't match the sum of the
    # question scores. The pipeline adds them up itself, so this is never
    # expected here.
    mismatch = score_mismatch.reason_for(submission)
    if mismatch is not None:
        reasons.append(mismatch)

    # Source 7 (Epic I-2 push 2, BE-I-08): the AI said it was not confident,
    # read from the raw value in its reply (most replies carry none, and
    # the stored column turns that into 0). Unknown files nothing.
    confidence = reported_confidence(grading.get("grading_confidence"))
    if confidence is not None and confidence < AI_CONFIDENCE_THRESHOLD:
        reasons.append({"type": LOW_CONFIDENCE, "confidence": round(confidence)})

    if reasons:
        submission.needs_review = True
        submission.review_reasons = reasons
        submission.review_severity, submission.review_tier = review_state(reasons)
    else:
        submission.needs_review = False
        submission.review_reasons = None
        submission.review_severity = None
        submission.review_tier = None

    # update the raw_input
    ensure_task_not_cancelled(processing_task_id)
    answer_html = student_submission_to_html(submission)
    submission.raw_input = AssignmentProcessingService.html_to_prosemirror_text(
        answer_html
    )

    # Epic A S4 (SM note 2): AI grading writes no GRADE_CHANGE. Its
    # before/after go onto the one GRADING_COMPLETED event its caller emits.
    run = run or GradingRun.start()
    for name, value in {**run.label(), **run.strictness_label()}.items():
        setattr(submission, name, value)
    # For emit_grading_completed, which only sees the returned submission:
    # the lists of models are on the run, not on the row. Not a field.
    submission._grading_run = run

    with cancellable_final_save(processing_task_id), history.suppressed():
        # H-279: a re-grade of a released grade is held for the teacher.
        # Epic I-2: who started the grading, for the history entry of the
        # result it replaces. Not a field.
        submission._history_actor = actor
        if not _hold_if_released(submission):
            submission.result_source = GradeSource.AI_GRADING
            submission.save(update_fields=(*GRADING_RESULT_FIELDS, "result_source"))
            # Epic E3 (owner Q6): the new AI words replace the teacher's
            # edits of the old ones, in this same transaction.
            drop_feedback_edits(
                submission, FeedbackWording.RELEASED, cause=CAUSE_REGRADE
            )
        else:
            # A newer held result replaces the held one, and the edits
            # made on it; the released edits stay until approval.
            drop_feedback_edits(submission, FeedbackWording.HELD, cause=CAUSE_REGRADE)
        if on_saved is not None:
            on_saved(submission)


# The formatted-grade follow-up lives in assignments.tasks, which imports
# this module. Dispatching by registered name (a Celery signature) instead
# of importing the function removes the students.services <-> assignments.
# tasks import cycle: nothing here needs the task object, only its name.
FORMATTED_GRADE_TASK_NAME = "assignments.tasks.formatted_grade_async"


def grading_result_stamp(submission) -> str:
    """Which grading result a row holds: its grading time and its regrade
    time. Grading sets the first and a teacher's manual grade the second,
    so the stamp changes whenever the result does. It holds no score.

    The formatting task is queued with the stamp of the result it is asked
    to word and writes only if the row still has that stamp (H-145)."""
    return "|".join(
        moment.isoformat() if moment else ""
        for moment in (submission.graded_at, submission.regraded_at)
    )


def _formatted_grade_task():
    return celery_app.signature(FORMATTED_GRADE_TASK_NAME)


def _run_grading_pipeline(
    user, submission, processing_task_id, on_saved=None, *, strictness=None
):
    ensure_task_not_cancelled(processing_task_id)
    answer_json = submission.get_answer()
    submission.ai_graded_at = timezone.now()

    # The refund scope must cover PERSISTENCE, not just the AI call.
    # ai_processor's own inner billing_refund_scope closes the moment the
    # AI result exists, but everything after it here — the grading_summary
    # shape guard, _coerce_confidence, the HTML/ProseMirror conversion,
    # and the final save() — can still raise. Without this outer scope
    # those failures charged the teacher in full for a grade that was
    # never saved, and because FAILED is a re-claimable state, each retry
    # charged again. billing_refund_scope re-parents: the inner scope
    # hands its committed task_ids up to this one on success (see
    # billing/refunds.py), so a later failure here reclaims them too.
    # BE-I-04: ONE reading of the grading settings for this run, taken
    # here, above the grading service's retry loop, and handed down. The
    # same run then gives the label that is saved with the grade.
    # A paper that already has a grade is marked afresh (owner, 2026-12-13).
    # Epic I-2 push 2: the level, decided once here (students/strictness.py):
    # the request's, else the assignment's, the course's, the teacher's
    # default, or Standard.
    run = GradingRun.start(
        marks_afresh=submission.graded_at is not None,
        strictness=resolve_strictness(submission.assignment, strictness),
    )

    with metered_unit(
        processing_task_id=processing_task_id,
        reason="grading run failed before the grade was persisted",
    ):
        grading = ai_processor.extract_grade_with_retry(
            user,
            submission.assignment.questions,
            answer_json,
            assignment_model=submission.assignment,
            processing_task_id=processing_task_id,
            run=run,
        )

        _populate_and_save_grade(
            submission, grading, processing_task_id, run, on_saved, actor=user
        )

    # H4: follow-up tasks (formatted grade + AI summary refresh) dispatch
    # only after the grade's save has actually COMMITTED - via on_commit,
    # not merely placed after the save - so formatted_grade_async can never
    # finish first and have its formatted_grade write clobbered by this
    # function's own full-row save. In autocommit mode (the normal case)
    # the callback runs immediately; if a future caller wraps grade_engine
    # in an outer transaction, dispatch waits for that commit.
    user_prompt = f"""
    Student Name: {submission.student.get_full_name()}
    Course: {submission.assignment.course}


    Grading Result:

    {grading_result_for_formatter(grading)}

    Return a formatted response
    """

    # Of the result just saved, taken now: by the time the follow-up runs
    # the row may hold a newer one.
    held = getattr(submission, "_held", False)
    result_stamp = (
        held_result_stamp(submission) if held else grading_result_stamp(submission)
    )

    def _dispatch_followups():
        try:
            formatted_processing_task = create_processing_task(
                requested_by=user,
                task_type=BackgroundTaskType.FORMATTED_GRADE,
                assignment=submission.assignment,
                submission=submission,
                meta={"step": "Queued for formatted grade generation"},
            )
            launch_processing_task(
                _formatted_grade_task(),
                formatted_processing_task,
                str(submission.id),
                user_prompt,
                result_stamp=result_stamp,
            )
            # Invalidate ai_summary. H-279 (Q3): not for a held result,
            # which changes nothing the summary reads; its approval does.
            if not held:
                student_summary_async.delay(
                    str(submission.student.id),
                    str(user.id),
                    str(submission.assignment.course.id),
                )
        except Exception as exc:
            # The grade itself is already committed - a follow-up dispatch
            # failure must not fail (or un-claim) the graded run. H-208: the
            # error's class (and frames if it is not a broker outage), never
            # its text: a refused queue arrives as a wrapper `from` the broker
            # error, whose text a chained traceback would print.
            logger.error(
                "Failed to dispatch post-grading follow-up tasks: submission=%s %s",
                submission.id,
                describe_error_for_log(exc),
                extra={"submission_id": str(submission.id)},
            )

    transaction.on_commit(_dispatch_followups)

    try:
        _maybe_notify_admins_grading_complete(submission.assignment)
    except Exception:
        logger.exception(
            "Failed to check/send admin grading-complete notification",
            extra={"assignment_id": str(submission.assignment_id)},
        )

    return submission


def _maybe_notify_admins_grading_complete(assignment):
    """
    Fires the school-admin "grading complete" notification exactly once per
    assignment, the moment every submission on a PUBLISHED assignment has
    been graded (graded_at set).

    Deliberately fires only once ever per assignment (guarded by the
    persisted admin_grading_notified_at timestamp): a late submitter graded
    after the assignment was already marked complete does not re-trigger a
    second email. This avoids needing a second hook on submission creation
    for what would be a rare edge case.
    """
    if assignment.status != AssignmentStatus.PUBLISHED:
        return

    submissions = StudentSubmission.objects.filter(assignment=assignment)
    if not submissions.exists():
        return
    if submissions.filter(graded_at__isnull=True).exists():
        return

    # Atomic claim: if two submissions finish grading concurrently, only one
    # of them will see rowcount == 1 here and proceed to notify.
    claimed = Assignment.objects.filter(
        pk=assignment.pk, admin_grading_notified_at__isnull=True
    ).update(admin_grading_notified_at=timezone.now())
    if not claimed:
        return

    notify_school_admins_of_grading_complete(assignment)


def notify_school_admins_of_grading_complete(assignment):
    course = assignment.course
    teacher = course.teacher if course else None
    school = getattr(teacher, "school", None)

    if not school:
        return

    admins = get_opted_in_school_admins(school, flag="notify_grading_complete")
    if not admins.exists():
        return

    graded_count = StudentSubmission.objects.filter(assignment=assignment).count()

    context = {
        "assignment": assignment,
        "course": course,
        "teacher": teacher,
        "graded_count": graded_count,
    }
    html_message = render_to_string(
        "email/school_admin_grading_complete.html", context=context
    )
    # Deliberate literal double-quotes around the title, not Python repr:
    # this is student/teacher-facing email text, so !r (single-quoted,
    # backslash-escaped repr() output) would read wrong.
    message = (
        f'All {graded_count} submission(s) for "{assignment.title or "Untitled Assignment"}" '  # noqa: B907
        f"in {course.name} have been graded."
    )

    for admin in admins:
        try:
            send_email_task.delay(
                subject=(
                    f"Grading complete: "
                    f"{assignment.title or 'Untitled Assignment'} ({course.name})"
                ),
                message=message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[admin.email],
                html_message=html_message,
            )
        except Exception:
            logger.exception(
                "Failed to queue grading-complete admin email",
                extra={"admin_id": str(admin.id), "assignment_id": str(assignment.id)},
            )


def notify_teacher_of_student_submission(submission):
    teacher = submission.assignment.course.teacher

    if not teacher or not teacher.email:
        return

    try:
        teacher_settings = teacher.settings
    except ObjectDoesNotExist:
        return

    if not teacher_settings.notify_student_submission:
        return

    context = {
        "teacher": teacher,
        "student": submission.student,
        "assignment": submission.assignment,
        "course": submission.assignment.course,
        "submission": submission,
    }

    message = (
        f"{submission.student.get_full_name()} submitted "
        f"{submission.assignment.title or 'an assignment'} "
        f"for {submission.assignment.course.name}."
    )

    try:
        html_content = render_to_string(
            "email/student_submission_notification.html", context=context
        )

        send_email_task.delay(
            subject=(
                f"New student submission: "
                f"{submission.assignment.title or submission.assignment.course.name}"
            ),
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[teacher.email],
            html_message=html_content,
        )
    except Exception:
        logger.exception(
            "Failed to queue student submission notification",
            extra={
                "submission_id": str(submission.id),
                "assignment_id": str(submission.assignment_id),
                "teacher_id": str(teacher.id),
            },
        )


def notify_student_of_graded_submission(submission, *, is_update=False):
    student = submission.student

    if (
        not student
        or not student.email
        or student.email.lower().endswith("@student.local")
        or not submission.is_published
    ):
        return

    try:
        student_settings = student.settings
    except ObjectDoesNotExist:
        return

    if not student_settings.notify_grading_complete:
        return

    assignment = submission.assignment
    course = assignment.course
    grade_details = (
        get_grade_details(submission.score_percentage)
        if submission.score_percentage is not None
        else None
    )
    score_display = (
        f"{submission.score_percentage}%"
        if submission.score_percentage is not None
        else "Grade available"
    )

    context = {
        "student": student,
        "assignment": assignment,
        "course": course,
        "submission": submission,
        "grade_details": grade_details,
        "score_display": score_display,
        "is_update": is_update,
    }
    message = (
        f"Your grade for {assignment.title or 'an assignment'} in "
        f"{course.name} is now available: {score_display}."
    )

    try:
        html_content = render_to_string(
            "email/assignment_graded_notification.html", context=context
        )

        send_email_task.delay(
            subject=(
                f"{'Updated grade' if is_update else 'Assignment graded'}: "
                f"{assignment.title or course.name}"
            ),
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[student.email],
            html_message=html_content,
        )
    except Exception:
        logger.exception(
            "Failed to queue graded assignment notification",
            extra={
                "submission_id": str(submission.id),
                "assignment_id": str(assignment.id),
                "student_id": str(student.id),
            },
        )


def notify_students_of_assignment_edit(assignment):
    """
    Notify every student who has already submitted work on `assignment` that
    the teacher has edited it (via the raw_input/AI re-extraction path in
    AssignmentProcessingService.update_assignment_from_extraction).

    This edit fully replaces `assignment.questions`, and grading links a
    submission's answers/feedback to a question only by question_number
    (see ai_processor.services._question_number_key), which is reassigned
    on every re-extraction - so an edit can in principle change what a
    previously submitted answer is now graded against. This notification
    doesn't attempt to detect whether any specific student's answers were
    actually affected (that would need matching old vs. new questions,
    deliberately deferred - see FUTURE_ROADMAP.md); it's a blanket,
    conservative "this assignment changed after you submitted" notice to
    every submitter.

    Modeled directly on notify_student_of_graded_submission: same opt-in
    guard, same synthetic-account exclusion, same Celery dispatch.
    """
    # student__settings too: the opt-in check below reads it per student,
    # which was one extra query per submitter on an assignment-wide loop.
    submissions = StudentSubmission.objects.filter(
        assignment=assignment
    ).select_related("student", "student__settings")

    for submission in submissions:
        student = submission.student

        if (
            not student
            or not student.email
            or student.email.lower().endswith("@student.local")
        ):
            continue

        try:
            student_settings = student.settings
        except ObjectDoesNotExist:
            continue

        if not student_settings.notify_assignment_edited:
            continue

        course = assignment.course
        context = {
            "student": student,
            "assignment": assignment,
            "course": course,
            "submission": submission,
        }
        message = (
            f"Your teacher updated {assignment.title or 'an assignment'} in "
            f"{course.name} after you submitted your work."
        )

        try:
            html_content = render_to_string(
                "email/assignment_edited_notification.html", context=context
            )

            send_email_task.delay(
                subject=f"Assignment updated: {assignment.title or course.name}",
                message=message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[student.email],
                html_message=html_content,
            )
        except Exception:
            logger.exception(
                "Failed to queue assignment-edited notification",
                extra={
                    "submission_id": str(submission.id),
                    "assignment_id": str(assignment.id),
                    "student_id": str(student.id),
                },
            )


def answer_assignment_context(assignment):
    """The assignment context an answer extraction sends; the upload door
    counts the same text (E2E F1, ai_processor.call_estimates)."""
    return f"""
    This is the Assignment Context to use in properly extracting the student submissions
    {assignment.questions}
    """


def upload_answers_engine(
    assignment,
    content,
    request_user,
    is_proxy_upload=False,
    processing_task_id=None,
    file_name=None,
    upload_outcome=None,
    on_saved=None,
):
    """`file_name` names the file in a coded refusal (S6c). `upload_outcome`,
    when given, receives replaced_existing: whether this upload overwrote an
    existing (ungraded) submission instead of creating one (F3).
    `on_saved(submission)` runs last in the transaction that saves the
    answers: if it raises, they aren't saved."""
    assignment_context = answer_assignment_context(assignment)

    # Refuse BEFORE the billed extraction call when the student is already
    # locked out (graded, or out of attempts). Not the authoritative check
    # - that is under the row lock further down - but a submission that
    # can never be accepted must not cost the student's teacher a credit.
    if request_user.user_type == UserTypes.STUDENT and not is_proxy_upload:
        ensure_student_may_submit(assignment, request_user)

    ensure_task_not_cancelled(processing_task_id)
    # F1 (S6d, 08a §6.0): every credit charged for this extraction (each
    # chunk, on every attempt) is refunded if the upload fails before the
    # submission is persisted, as grading and the raw-text edit already are.
    # Before this, a mid-chunk failure kept the chunks already charged.
    # The notification below stays outside: a failed notice must never
    # refund a submission that was saved.
    with metered_unit(
        processing_task_id=processing_task_id,
        reason="answer upload failed before the submission was persisted",
    ):
        reading_run = ReadingRun()
        student_submission = ai_processor.extract_answer_with_retry(
            request_user,
            content,
            assignment_context,
            assignment_model=assignment,
            max_retries=3,
            processing_task_id=processing_task_id,
            reading_run=reading_run,
        )

        if student_submission is not None:
            # StudentSubmission.answers is NOT nullable, and both write paths
            # below read this key. Before this guard, an extraction that came
            # back without it (or with a non-list under it) reached the DB as
            # SQL NULL and died there with a bare IntegrityError - AFTER the
            # teacher had been billed for the call, and with no indication of
            # what was actually wrong. Validated here, at the boundary, so the
            # failure is legible and the enclosing refund scope can reclaim
            # the charge.
            extracted_answers = student_submission.get("answers")
            if not is_a_list_of_objects(extracted_answers):
                raise ValueError(
                    "Answer extraction returned no usable `answers` list "
                    f"(got {type(extracted_answers).__name__}); refusing to "
                    "persist an unusable submission."
                )

            target_student = request_user

            if is_proxy_upload:
                target_student = _match_enrolled_student(
                    assignment.course,
                    student_submission.get("student_name"),
                    file_name=file_name,
                    teacher=request_user,
                )
            else:
                # Post-extraction re-check. The authoritative check is under
                # the row lock below; this one exists because the extraction
                # above took real time, and a grade can have landed meanwhile.
                ensure_student_may_submit(assignment, request_user)

            # ----------------------------------------------------------------
            # Atomic submission limit enforcement + get-or-create + increment.
            #
            # select_for_update() on the student's row prevents the TOCTOU race
            # where two concurrent uploads from the same student both pass the
            # attempt_count guard, each increment the counter, and together
            # bypass the submission limit. For that to hold, the lock has to
            # stay held until the increment is COMMITTED - so the save is
            # inside this block. (It used to be outside: the block released
            # the lock with the new count only in memory, the second upload
            # then read the old count from the DB, and both passed the guard.)
            # What sits under the lock besides the save is CPU-only HTML
            # rendering, milliseconds, and never a network call.
            #
            # attempt_count tracks *total submissions ever made*, starting at 1
            # on the very first upload and increasing on every subsequent one.
            # ----------------------------------------------------------------
            is_student_self_upload = (
                request_user.user_type == UserTypes.STUDENT and not is_proxy_upload
            )

            with transaction.atomic():
                existing_submission = (
                    StudentSubmission.objects.select_for_update()
                    .filter(assignment=assignment, student=target_student)
                    .first()
                )

                if existing_submission:
                    # Authoritative: the row is locked, so this decision cannot
                    # race a concurrent upload, a grading claim, or a grade
                    # landing on the row. Applies to proxy uploads too.
                    _check_submission_open(
                        existing_submission,
                        student_upload=is_student_self_upload,
                        told_to_student=is_student_self_upload,
                    )

                if existing_submission:
                    # Re-submission - update answers and increment counter.
                    created = False
                    submission = existing_submission
                    ensure_task_not_cancelled(processing_task_id)
                    submission.answers = student_submission.get(
                        "answers", submission.answers
                    )

                    if is_student_self_upload:
                        submission.attempt_count = (submission.attempt_count or 0) + 1
                else:
                    # First submission - create the row and set counter to 1.
                    # submission_date is set explicitly here (rather than left
                    # to auto_now_add) because student_submission_to_html()
                    # below renders this instance before it's ever saved, and
                    # auto_now_add only populates the field on save.
                    created = True
                    submission = StudentSubmission(
                        assignment=assignment,
                        student=target_student,
                        answers=student_submission.get("answers"),
                        attempt_count=1 if is_student_self_upload else 0,
                        submission_date=timezone.now(),
                    )

                # How these answers were read, set before the one save below:
                # the label and the answers are one INSERT or one UPDATE.
                apply_reading_label(submission, reading_run, submission.answers)
                ensure_task_not_cancelled(processing_task_id)
                # Before the document: it prints each answer's flag (H-253).
                apply_extraction_flags(submission, student_submission)
                answer_html = student_submission_to_html(submission)
                submission.raw_input = (
                    AssignmentProcessingService.html_to_prosemirror_text(answer_html)
                )
                # Persist the extractor's confidence - the dashboard
                # threshold-flags low-confidence extractions, which stayed 0
                # forever while this field was silently dropped on the upload
                # path.
                submission.extraction_confidence = _coerce_confidence(
                    student_submission.get("extraction_confidence")
                )
                with cancellable_final_save(processing_task_id):
                    if created:
                        submission.save()
                    else:
                        # Only the columns this path owns. A full-row save here
                        # would write back the stale copy of every other column
                        # (score, feedback, is_published, grading_state...)
                        # from an instance loaded before the AI extraction ran.
                        submission.save(
                            update_fields=[
                                "answers",
                                "attempt_count",
                                "raw_input",
                                "extraction_confidence",
                                *EXTRACTION_REVIEW_FIELDS,
                                *READING_LABEL_FIELDS,
                            ]
                        )
                    if upload_outcome is not None:
                        # F3: the overwrite of an existing ungraded submission
                        # stays, but the item says it happened (informational,
                        # never a failure).
                        upload_outcome["replaced_existing"] = not created
                    if on_saved is not None:
                        on_saved(submission)

    if student_submission is not None:
        if created and request_user.user_type == UserTypes.STUDENT:
            notify_teacher_of_student_submission(submission)

    return submission


def _grading_claim_is_live(submission, now=None):
    """A RUNNING claim younger than the staleness window: a worker is (or
    must be assumed to be) grading this row right now. An older RUNNING
    claim was left by a dead worker and does not count - see
    _claim_submission_for_grading, which uses the same cutoff."""
    now = now or timezone.now()
    return (
        submission.grading_state == GradingState.RUNNING
        and submission.grading_started_at is not None
        and submission.grading_started_at > now - GRADING_CLAIM_STALE_AFTER
    )


def _check_submission_open(existing_submission, *, student_upload, told_to_student):
    """
    The server-side rules that close a submission row to uploads, checked
    in this order. The first two apply to EVERY upload path - the
    student's own and a teacher's proxy upload alike (owner, 2026-09-14:
    a graded row is immutable through the ordinary upload paths; a
    correction after grading needs an explicit replace/re-grade workflow).
    The third is the student's own attempt allowance.

    1. Graded: `graded_at` set - the only path that sets it is the grade
       persisting in _populate_and_save_grade, and it is what publish keys
       on too. Closed for good.
    2. Being graded (H-13, decided 2026-09-14): a live grading claim. The
       upload is refused rather than accepted, so a row can never carry
       answers newer than the grade that closes it.
    3. The attempt limit (MAX_STUDENT_SUBMISSION_ATTEMPTS), students only.
    """
    # H-133: `told_to_student` says who reads the refusal. A student is
    # given a sentence that does not name grading; a teacher (a proxy
    # upload, an edit) the reason in words. It has no default, so every
    # caller of this one check decides.
    if existing_submission.graded_at is not None:
        raise SubmissionAlreadyGradedError(
            SUBMISSION_CLOSED_FOR_STUDENT
            if told_to_student
            else "This assignment has already been graded, so it can no longer "
            "be submitted again."
        )
    if _grading_claim_is_live(existing_submission):
        raise SubmissionBeingGradedError(
            SUBMISSION_BUSY_FOR_STUDENT
            if told_to_student
            else "This submission is being graded right now, so it cannot be "
            "replaced. Please try again once grading has finished."
        )
    if (
        student_upload
        and (existing_submission.attempt_count or 0) >= MAX_STUDENT_SUBMISSION_ATTEMPTS
    ):
        raise SubmissionLimitReachedError(
            "You have reached the maximum of "
            f"{MAX_STUDENT_SUBMISSION_ATTEMPTS} submissions for this assignment"
        )


def remaining_student_attempts(submission):
    """How many more times the student may submit: 0 once graded (product
    rule), otherwise what the attempt limit leaves. None (no submission
    yet) means the full allowance."""
    if submission is None:
        return MAX_STUDENT_SUBMISSION_ATTEMPTS
    if submission.graded_at is not None:
        return 0
    return max(0, MAX_STUDENT_SUBMISSION_ATTEMPTS - (submission.attempt_count or 0))


def ensure_student_may_submit(assignment, student):
    """
    Cheap, lock-free pre-check of _check_submission_open for the
    request path and for the moment before a billed extraction call:
    raises SubmissionAlreadyGradedError / SubmissionLimitReachedError when
    the student is already locked out of `assignment`. Scoped to exactly
    (student, assignment): another student's grade, or this student's
    grade on another assignment, has no effect.
    """
    existing = (
        StudentSubmission.objects.filter(assignment=assignment, student=student)
        .only("graded_at", "attempt_count", "grading_state", "grading_started_at")
        .first()
    )
    if existing is not None:
        _check_submission_open(existing, student_upload=True, told_to_student=True)


def ensure_submission_open(submission, *, told_to_student):
    """Refuse-if-closed for an existing row (the raw-text edit path): graded
    or being graded. The attempt allowance is not consumed by an edit.
    `told_to_student`: whether the one editing is the student (H-133)."""
    _check_submission_open(
        submission, student_upload=False, told_to_student=told_to_student
    )


ACTIVE_TASK_STATUSES = (BackgroundTaskStatus.PENDING, BackgroundTaskStatus.STARTED)

# The prompt the raw-text edit path sends alongside the edited ProseMirror
# text. Kept here (not in the view) so the synchronous and asynchronous
# routes cannot drift.
RAW_TEXT_EXTRACTION_PROMPT = """
Analyze the content of an educational assignment that is sent to you in PROSEMIRROR FORMAT and return a JSON

IMPORTANT: Return only valid JSON matching the required structure.
Do not include any explanatory text before or after the JSON
"""


def ensure_no_active_extraction(
    *, submission=None, assignment=None, student=None, told_to_student
):
    """
    Refuse a second answer-extraction while one is still running for the
    same target. A client that timed out and retried must not queue a
    second billed run: the first task is still going to land. Callers hold
    a row lock (the submission, or the student's user row for a first
    upload) so two simultaneous requests cannot both pass this check.
    """
    active = BackgroundProcessingTask.objects.filter(
        task_type__in=(
            BackgroundTaskType.ANSWER_EXTRACTION,
            BackgroundTaskType.BATCH_ANSWER_UPLOAD,
        ),
        status__in=ACTIVE_TASK_STATUSES,
    )
    if submission is not None:
        active = active.filter(submission=submission)
    else:
        active = active.filter(assignment=assignment, requested_by=student)
    if active.exists():
        # H-133: for a student this is the SAME sentence as "being graded",
        # so the two cannot be told apart.
        raise SubmissionProcessingInProgressError(
            SUBMISSION_BUSY_FOR_STUDENT
            if told_to_student
            else "This submission is still being processed from an earlier "
            "request. Please wait for it to finish before sending it again."
        )


#: How SUBMISSION_EMPTY names a text submission, which has no file name:
#: "The submitted text has no student answers to grade."
SUBMITTED_TEXT = "The submitted text"


def update_submission_from_raw_text(
    user, submission, raw_input, processing_task_id=None, on_saved=None
):
    """
    Re-extract a submission's answers from edited raw (ProseMirror) text and
    persist them. The single implementation behind both the synchronous
    PATCH route and extract_answer_background_task.

    Order matters: the closure rules are checked BEFORE the billed
    extraction (a graded or in-grading row can never accept the edit, so
    it must not cost a credit), then again under the row lock before the
    write, because a grade or a claim can land during the extraction. The
    extraction and the write share one refund scope, so a failure after the
    charge - a malformed result, a refusal under the lock, the save itself -
    reclaims the credit rather than charging for an edit that never landed.

    `on_saved()` runs last in the transaction that saves them: if it raises,
    nothing is saved.
    """
    assignment = submission.assignment
    if assignment.status != AssignmentStatus.PUBLISHED:
        raise AssignmentNotOpenError(
            "This assignment is not currently open for submissions."
        )
    if not raw_input or not str(raw_input).strip():
        # FR-A-06 #6 (S6d): empty text input is SUBMISSION_EMPTY (422),
        # refused before the billed extraction. Blank ANSWERS in real text
        # are not refused in Epic A (08a §6.1).
        raise SubmissionEmptyError(params={"file_name": SUBMITTED_TEXT})

    told_to_student = user.user_type == UserTypes.STUDENT
    ensure_submission_open(submission, told_to_student=told_to_student)
    ensure_task_not_cancelled(processing_task_id)

    assignment_context = answer_assignment_context(assignment)
    content = [
        {"type": "text", "text": RAW_TEXT_EXTRACTION_PROMPT},
        {"type": "text", "text": raw_input},
    ]

    with metered_unit(
        processing_task_id=processing_task_id,
        reason="submission edit failed before the new answers were persisted",
    ):
        reading_run = ReadingRun()
        extracted = ai_processor.extract_answer_with_retry(
            user,
            content,
            assignment_context,
            assignment_model=assignment,
            max_retries=3,
            processing_task_id=processing_task_id,
            reading_run=reading_run,
        )
        answers = extracted.get("answers") if isinstance(extracted, dict) else None
        if not is_a_list_of_objects(answers):
            raise ValueError(
                "Answer extraction returned no usable `answers` list "
                f"(got {type(answers).__name__}); refusing to persist it."
            )

        with transaction.atomic():
            locked = StudentSubmission.objects.select_for_update().get(pk=submission.pk)
            _check_submission_open(
                locked, student_upload=False, told_to_student=told_to_student
            )
            ensure_task_not_cancelled(processing_task_id)
            locked.answers = answers
            # An edit is a new reading: its label replaces the old one in
            # the same save.
            apply_reading_label(locked, reading_run, answers)
            # Before the document: it prints each answer's flag (H-253).
            apply_extraction_flags(locked, extracted)
            locked.raw_input = AssignmentProcessingService.html_to_prosemirror_text(
                student_submission_to_html(locked)
            )
            locked.extraction_confidence = _coerce_confidence(
                extracted.get("extraction_confidence")
            )
            with cancellable_final_save(processing_task_id):
                # Only what this path owns - never a full-row save from an
                # instance that predates the extraction.
                locked.save(
                    update_fields=[
                        "answers",
                        "raw_input",
                        "extraction_confidence",
                        *EXTRACTION_REVIEW_FIELDS,
                        *READING_LABEL_FIELDS,
                    ]
                )
                if on_saved is not None:
                    on_saved()
    return locked


#: Where the message names the file when a caller has none to give.
UNNAMED_PAPER = "the paper"


def _name_matches(candidates, name):
    """Up to two of `candidates` whose name matches `name`: exact
    (case-insensitive) "first last" first, then substring, never loading a
    whole roster. Two rows are enough to know a match is ambiguous."""
    exact = candidates.annotate(
        full_name=Concat("first_name", Value(" "), "last_name")
    ).filter(full_name__iexact=name)
    matches = list(exact[:2])
    if not matches:
        first_name, _, last_name = name.partition(" ")
        fuzzy = candidates.filter(
            first_name__icontains=first_name, last_name__icontains=last_name
        )
        matches = list(fuzzy[:2])
    return matches


def _teachers_own_students(teacher):
    """Every student enrolled, in ANY status, in a course `teacher` owns and
    can still reach (H-38). Never the school's students: a colleague's or
    another school's student is not the uploading teacher's to name (SM)."""
    return CustomUser.objects.filter(
        teacher_course_access_q(teacher, prefix="enrollments__course__"),
        user_type=UserTypes.STUDENT,
    ).distinct()


def _match_enrolled_student(course, identified_name, file_name=None, teacher=None):
    """
    Resolve the student name the extractor read off a teacher-uploaded
    submission to exactly one ENROLLED student on the course.

    Exact (case-insensitive) first+last match wins. Only if there is no
    exact match do we fall back to substring matching, and in either case
    a match is accepted ONLY when it is unique: the previous `.first()`
    silently attributed the upload to an arbitrary student whenever the
    name was ambiguous - "Sam" matched Samuel and Samantha, a single-token
    name matched every student whose first name contained it - so one
    student's work and grade landed on another student's record with no
    error anywhere. Refusing is the only safe answer; the teacher can
    upload for that student directly.

    FR-A-06 (S6c): a refusal is coded. MISSING_STUDENT_NAME for no name, a
    name matching nobody, or an ambiguous one; STUDENT_NOT_ON_ROSTER when the
    name is uniquely one of `teacher`'s own students outside this course's
    roster (`teacher` defaults to the course's teacher). Only the paper's own
    text is ever quoted for an unmatched name.
    """
    unnamed = not file_name
    file_name = file_name or UNNAMED_PAPER
    name = " ".join((identified_name or "").split())

    def unmatched(name_state):
        return StudentNameUnmatchedError(
            params={"file_name": file_name, "name_state": name_state}
        )

    if not name:
        raise unmatched("no name was found on the paper")

    enrolled = CustomUser.objects.filter(
        enrollments__course=course,
        enrollments__enrollment_status="ENROLLED",
    ).distinct()
    matches = _name_matches(enrolled, name)
    if len(matches) > 1:
        # Teacher-facing text: literal double quotes, not !r (see the same
        # choice in notify_school_admins_of_grading_complete).
        raise unmatched(
            f'the name "{name}" matches more than one student'  # noqa: B907
        )
    if matches:
        return matches[0]

    # Nobody on this roster. One of the teacher's own students elsewhere
    # (pending, withdrawn, or in another of their courses) is named, so the
    # teacher knows to enrol them; anything else is only the paper's text.
    elsewhere = _name_matches(_teachers_own_students(teacher or course.teacher), name)
    if len(elsewhere) == 1:
        student = elsewhere[0]
        raise StudentNotOnRosterError(
            params={
                "file_name": file_name,
                "student_display": f"{student.first_name} {student.last_name}".strip(),
            },
            # This template opens with the file name. A real name is shown as
            # given ("scan.png belongs to ..."); only the stand-in is
            # capitalised to start the sentence (v2's S6c N1).
            display=(
                {"file_name": UNNAMED_PAPER[:1].upper() + UNNAMED_PAPER[1:]}
                if unnamed
                else None
            ),
        )
    raise unmatched(
        f'the name "{name}" doesn\'t match anyone on the roster'  # noqa: B907
    )


def get_grade_details(percentage):
    """
    Returns (letter_grade, gpa, remark) for a given percentage score.

    Grading scale:
      A+  97-100  4.0  Excellent
      A   93-96   4.0  Excellent
      A-  90-92   3.7  Very Good
      B+  87-89   3.3  Good
      B   83-86   3.0  Good
      B-  80-82   2.7  Satisfactory
      C+  77-79   2.3  Satisfactory
      C   73-76   2.0  Pass
      C-  70-72   1.7  Pass
      D+  67-69   1.3  Poor
      D   65-66   1.0  Poor
      F   0-64    0.0  Fail
    """
    pct = float(percentage)
    if pct >= 97:
        return {"letter_grade": "A+", "gpa": 4.0, "remark": "Excellent"}
    elif pct >= 93:
        return {"letter_grade": "A", "gpa": 4.0, "remark": "Excellent"}
    elif pct >= 90:
        return {"letter_grade": "A-", "gpa": 3.7, "remark": "Very Good"}
    elif pct >= 87:
        return {"letter_grade": "B+", "gpa": 3.3, "remark": "Good"}
    elif pct >= 83:
        return {"letter_grade": "B", "gpa": 3.0, "remark": "Good"}
    elif pct >= 80:
        return {"letter_grade": "B-", "gpa": 2.7, "remark": "Satisfactory"}
    elif pct >= 77:
        return {"letter_grade": "C+", "gpa": 2.3, "remark": "Satisfactory"}
    elif pct >= 73:
        return {"letter_grade": "C", "gpa": 2.0, "remark": "Pass"}
    elif pct >= 70:
        return {"letter_grade": "C-", "gpa": 1.7, "remark": "Pass"}
    elif pct >= 67:
        return {"letter_grade": "D+", "gpa": 1.3, "remark": "Poor"}
    elif pct >= 65:
        return {"letter_grade": "D", "gpa": 1.0, "remark": "Poor"}
    else:
        return {"letter_grade": "F", "gpa": 0.0, "remark": "Fail"}


# Reverse of the quality-point column above: a cumulative/overall GPA
# (averaged across courses in quality-point space, see
# dashboard.views.StudentAdminDashboardView.overview) mapped back to a
# letter grade and remark. A+ and A share 4.0 quality points in the table
# above - that distinction is percentage-only (97-100 vs 93-96) and isn't
# recoverable from a GPA value alone, so a GPA of 4.0 here reports as "A".
# Ordered highest to lowest; GPA_SCALE[i][0] is the inclusive lower bound.
GPA_SCALE = (
    (4.0, "A", "Excellent"),
    (3.7, "A-", "Very Good"),
    (3.3, "B+", "Good"),
    (3.0, "B", "Good"),
    (2.7, "B-", "Satisfactory"),
    (2.3, "C+", "Satisfactory"),
    (2.0, "C", "Pass"),
    (1.7, "C-", "Pass"),
    (1.3, "D+", "Poor"),
    (1.0, "D", "Poor"),
    (0.0, "F", "Fail"),
)


def get_letter_grade_from_gpa(gpa):
    """
    Returns {letter_grade, remark} for a cumulative GPA value, using the
    same quality-point scale get_grade_details() assigns per percentage
    bracket (see GPA_SCALE above). Use this - not get_grade_details() - to
    label an *overall* GPA that was itself computed by averaging several
    courses' quality points, so the letter grade shown always agrees with
    the GPA number next to it.
    """
    value = float(gpa)
    for threshold, letter, remark in GPA_SCALE:
        if value >= threshold:
            return {"letter_grade": letter, "remark": remark}
    return {"letter_grade": "F", "remark": "Fail"}
