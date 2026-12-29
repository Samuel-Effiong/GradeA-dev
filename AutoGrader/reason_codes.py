"""FR-A-06: the reason-code catalogue and its error envelope (08a §1, §4.1-4.2).

`audit.enums.ReasonCode` is the vocabulary. This module is the user-facing
layer on top of it:

* `REASON_CODES`: one `ReasonSpec` per user-facing code, with its error class,
  HTTP status, display message, remediation and whether it is retryable
  as-is. `AUDIT_ONLY_CODES` are the sign-in and session outcomes, recorded in
  the audit trail but answered by the auth views' own responses. A test ties
  both lists to the enum.
* `CodedError`: the one base type for a coded failure. Existing exceptions
  are re-parented onto it slice by slice (S6b-S6d) rather than replaced, so
  their `except` clauses keep working.
* `coded_response(error)`: the one builder of a coded error body. It also
  answers the two existing refusals (credits, plan), which
  `billing.refusals.refusal_response` now delegates here.

The body, which the renderer wraps in `error.field_errors` (F7):

    {"error": <display message>,         # the one sentence the renderer shows
     "reason_code": "FILE_TOO_LARGE",    # UPPER_SNAKE, stable
     "error_class": "USER",
     "remediation": <what to do next>,
     "retryable": false,
     "params": {<whitelisted scalars>},
     "reference": <the server's X-Request-ID>,    # QA-ERR-04; never an inbound id (X-5)
     "code": "insufficient_credits"}      # legacy, the two refusals only (F8)

QA-ERR-03: the message comes from the spec template and whitelisted scalar
params only. An exception's own text (`detail`) stays server-side.
"""

from __future__ import annotations

import string
from collections.abc import Callable
from dataclasses import dataclass, field

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from audit.enums import ErrorClass, ReasonCode
from AutoGrader.request_context import get_request_id
from billing.errors import (
    INSUFFICIENT_CREDITS_INDIVIDUAL_MESSAGE,
    INSUFFICIENT_CREDITS_MESSAGE,
)
from departments import wording as dept_wording
from lessons import wording as lesson_wording
from library import wording as library_wording
from students import feedback_edit_wording as feedback_wording
from students import grade_edit_wording
from tags import wording as tag_wording

#: The keys a coded body adds next to "error". The renderer hides them from
#: the display message (users/renderers.py).
ENVELOPE_KEYS = (
    "reason_code",
    "error_class",
    "remediation",
    "retryable",
    "params",
    "reference",
    "code",
)

#: The accepted upload types, as the owner approved them with Word uploads
#: (2026-12-17). Before Word, and while WORD_UPLOADS_ENABLED is off, the list
#: is ACCEPTED_FILE_TYPES_WITHOUT_WORD (also without the sandbox).
ACCEPTED_FILE_TYPES = "PDF, Word (.docx), JPEG, PNG, GIF, WebP"
ACCEPTED_FILE_TYPES_WITHOUT_WORD = "PDF, JPEG, PNG, GIF, WebP"


def accepted_file_types() -> str:
    """The list FILE_TYPE_UNSUPPORTED shows, read when the message is made,
    so it names Word only while Word uploads work (switch and sandbox)."""
    from AutoGrader import word_files

    if word_files.available():
        return ACCEPTED_FILE_TYPES
    return ACCEPTED_FILE_TYPES_WITHOUT_WORD


@dataclass(frozen=True)
class ReasonSpec:
    error_class: ErrorClass
    http_status: int
    message: str
    remediation: str
    retryable: bool
    #: Params a raiser may pass. Anything else is refused (QA-ERR-03).
    params: frozenset[str] = field(default_factory=frozenset)
    #: Values used when a raiser does not pass that param.
    defaults: dict = field(default_factory=dict)
    #: Seconds for a `Retry-After` header, when the status asks for one.
    retry_after: int | None = None
    #: Other approved remediations a raiser may choose instead (one code,
    #: two routes: TEACHER_LIST_EMPTY on add and on remove). An empty
    #: `remediation` means "nothing to do" and reaches the body as null.
    alternative_remediations: tuple[str, ...] = ()
    #: Other approved message templates, by name, that a raiser picks with
    #: `CodedError(variant=)` (INSUFFICIENT_CREDITS_MID_BATCH when nothing
    #: had finished yet). Each takes its placeholders from `params`.
    alternative_messages: dict = field(default_factory=dict)
    #: H-268: picks a key of `alternative_messages` from the params when
    #: the raiser names no variant (OVERAGE_CAP_EXCEEDED at 0 blocks left).
    #: A raiser's own `variant=` still wins, so "none_finished" is unchanged.
    variant_from_params: Callable[[dict], str | None] | None = None

    def template(self, variant=None):
        return self.message if variant is None else self.alternative_messages[variant]

    def placeholders(self, variant=None):
        return {
            name
            for _, name, _, _ in string.Formatter().parse(self.template(variant))
            if name is not None
        }

    def render(self, params, display=None, variant=None):
        # A default may be a function, read now (accepted_file_types).
        defaults = {
            name: value() if callable(value) else value
            for name, value in self.defaults.items()
        }
        return self.template(variant).format(
            **{**defaults, **params, **(display or {})}
        )


_FILE = frozenset({"file_name"})


def _item_spec(
    message, remediation, *, params=(), retryable=False, alternative_remediations=()
):
    """A per-item code of a sync batch route (S7d): USER, reported in the
    route's result list, 422 if one is ever answered directly."""
    return ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        message,
        remediation,
        retryable=retryable,
        params=frozenset(params),
        alternative_remediations=tuple(alternative_remediations),
    )


def _row_spec(
    message, remediation, *, params=(), retryable=False, alternative_remediations=()
):
    """A roster-import row's code: every one carries its `row` number."""
    return _item_spec(
        message,
        remediation,
        params={"row", *params},
        retryable=retryable,
        alternative_remediations=alternative_remediations,
    )


def _overage_cap_variant(params):
    return "cap_reached" if params.get("remaining") == 0 else None


def _one_minute_variant(params):
    return "one_minute" if params.get("lifetime_minutes") == 1 else None


def _mid_batch_variant(params):
    return "none_finished" if params.get("completed") == 0 else None


def mid_batch_remediation(days=None):
    """Owner-approved text 1 (team/approved_wording_2026-11-08.md), with the
    days filled in from QUEUE_LIFETIME_DAYS (08b §4; SM 2026-11-08: built
    once when the catalogue loads, so the stored remediation has no `{`)."""
    days = settings.QUEUE_LIFETIME_DAYS if days is None else days
    return (
        "Top up credits, then resume the remaining items. Your files are kept "
        f"for {days} days, so you won't need to upload them again."
    )


#: Owner-approved 2026-11-12 (team/approved_wording_b1b_handson_2026-11-12.md
#: #1): text 1 on a GRADING paper. Grading keeps no file, so only the first
#: sentence applies; upload items keep the full text 1 above.
MID_BATCH_GRADING_REMEDIATION = "Top up credits, then resume the remaining items."
#: N3 (owner-approved, 2026-11-19): NOT_RETRYABLE's remediation for an upload
#: whose kept file the lifetime purge removed.
UPLOAD_FILE_AGAIN_REMEDIATION = "Upload the file again."
#: N4 (SM ruling, 2026-11-19): a CodedError's remediation when there is
#: nothing more to say than its message. Renders null, never falling back
#: to the spec's.
NO_REMEDIATION = ""
#: Owner Q5 A (2026-11-19), wording owner-approved 2026-11-20 (Q8): one
#: upload request over UPLOAD_REQUEST_MAX_MB is FILE_TOO_LARGE with this
#: message variant (no file name) and, on the teacher batch routes, this
#: remediation. The student route keeps the spec's remediation. The upload
#: quote routes reuse both names, so keep them stable.
REQUEST_VARIANT = "request"
#: D/F2 S2: FILE_TYPE_UNSUPPORTED on a lesson upload (W3).
LESSON_VARIANT = "lesson"
REQUEST_TOO_LARGE_REMEDIATION = "Upload fewer files at a time, then try again."


#: Epic I-2: what to do when a restore meets a held re-grade.
RESTORE_HELD_NEXT = "Publish it or discard it, then restore the earlier grade."

#: What to do when a refresh of the feedback meets a held re-grade (owner,
#: 2026-12-23: a hand edit no longer releases it).
REGRADE_AWAITING_APPROVAL_NEXT = "Publish it or discard it, then refresh the feedback."

REASON_CODES: dict[ReasonCode, ReasonSpec] = {
    ReasonCode.MISSING_STUDENT_NAME: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "We couldn't match {file_name} to a student: {name_state}.",
        "Choose the student this paper belongs to, or add them to the course.",
        retryable=False,
        params=_FILE | {"name_state"},
    ),
    ReasonCode.STUDENT_NOT_ON_ROSTER: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "{file_name} belongs to {student_display}, who isn't enrolled in this "
        "course.",
        "Add the student to the course roster, then retry this paper.",
        retryable=False,
        params=_FILE | {"student_display"},
    ),
    ReasonCode.FILE_UNREADABLE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "We couldn't read {file_name}. It may be damaged, password-protected "
        "or incomplete.",
        "Re-export or re-scan the file and upload it again.",
        retryable=False,
        params=_FILE,
    ),
    ReasonCode.FILE_TYPE_UNSUPPORTED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        "{file_name} is a {detected_type} file, which isn't supported. "
        "Accepted types: {accepted_types}.",
        "Save or export the file as a PDF or an image, and upload it again.",
        retryable=False,
        params=_FILE | {"detected_type", "accepted_types"},
        defaults={"accepted_types": accepted_file_types},
        # D/F2 S2: a lesson upload takes PDF and Word, not images. W3
        # (owner-approved 2026-11-28) says it whole, so the raiser passes
        # remediation=NO_REMEDIATION with this variant.
        alternative_messages={LESSON_VARIANT: lesson_wording.FILE_TYPE_UNSUPPORTED},
    ),
    ReasonCode.FILE_TOO_LARGE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        "{file_name} is {actual} and the limit is {limit}.",
        "Split the file, remove blank pages or scan at a lower resolution, "
        "then upload again.",
        retryable=False,
        # The client contract (SM ruling on S6b N1, 08a §4.2):
        #   dimension: always present, one of "bytes" | "pages" | "pixels";
        #   limit:     always present, an int in that unit (bytes as integer
        #              bytes, pixels as a pixel count);
        #   actual:    OPTIONAL, an int in that unit when the size is known;
        #              absent when it is genuinely unknown (Pillow refusing a
        #              decompression bomb before it reports dimensions), never
        #              a made-up number.
        # The message shows them formatted, through `display` ("63.2 MB").
        params=_FILE | {"actual", "limit", "dimension"},
        alternative_messages={
            REQUEST_VARIANT: "This upload is {actual} and the limit is {limit} "
            "for one upload.",
        },
        alternative_remediations=(REQUEST_TOO_LARGE_REMEDIATION,),
    ),
    ReasonCode.FILE_EMPTY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "'{file_name}' is empty. Choose another file.",
        "Select a file that has content, then upload it again.",
        retryable=False,
        params=_FILE,
    ),
    ReasonCode.SUBMISSION_EMPTY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "{file_name} has no student answers to grade.",
        "Check that the right file was uploaded, then upload it again or mark "
        "the submission as missing.",
        retryable=False,
        params=_FILE,
    ),
    ReasonCode.RUBRIC_MISSING: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        "This assignment has no rubric to grade against, so grading hasn't "
        "started. No credits were used.",
        "Add questions and a rubric to the assignment, then grade again.",
        retryable=False,
    ),
    ReasonCode.DUPLICATE_SUBMISSION: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "{file_name} is a second submission for {student_display}. The "
        "existing submission ({existing_ref}) was kept.",
        "Choose which submission to keep.",
        retryable=False,
        params=_FILE | {"student_display", "existing_ref"},
    ),
    ReasonCode.PROVIDER_FAILURE: ReasonSpec(
        ErrorClass.PROVIDER,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "The grading service couldn't finish this item. {credit_clause}",
        "Try again in a few minutes. If it keeps happening, contact support "
        "and quote the reference.",
        retryable=True,
        # F1: "The credits were refunded." whenever anything was charged.
        params=frozenset({"credit_clause"}),
        defaults={"credit_clause": "No credits were charged."},
        retry_after=30,
    ),
    ReasonCode.INSUFFICIENT_CREDITS_MID_BATCH: ReasonSpec(
        ErrorClass.USER,
        # Item-level only today (the batch already answered 202); 402 if it
        # is ever answered synchronously.
        status.HTTP_402_PAYMENT_REQUIRED,
        "Credits ran out after {completed} of {total} items. The finished "
        "items are saved.",
        # Owner-approved text 1 (team/approved_wording_2026-11-08.md, B1b-8):
        # the files are kept (F4); built once from the setting.
        mid_batch_remediation(),
        retryable=True,
        params=frozenset({"completed", "total"}),
        alternative_remediations=(MID_BATCH_GRADING_REMEDIATION,),
        # Approved by QA (the founder), 2026-10-01: when not one item had
        # finished, "after 0 of N" read wrong. H-269: the spec picks the
        # variant from completed, not the raiser.
        alternative_messages={
            "none_finished": (
                "Credits ran out before any of the {total} items were finished."
            )
        },
        variant_from_params=_mid_batch_variant,
    ),
    ReasonCode.INSUFFICIENT_CREDITS: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_402_PAYMENT_REQUIRED,
        # Fixed for every InsufficientCreditsError: the exception's own text
        # can carry balance or deficit detail (billing/errors.py).
        INSUFFICIENT_CREDITS_MESSAGE,
        "Top up credits, or ask your school administrator, then try again.",
        retryable=False,
        # H-281 (owner-approved 2026-11-03): an individual teacher has no
        # school administrator to ask. Picked by credit_refusal_variant
        # from the refusal's `individual` flag.
        alternative_messages={
            "individual": INSUFFICIENT_CREDITS_INDIVIDUAL_MESSAGE,
        },
        alternative_remediations=("Top up credits, then try again.",),
    ),
    ReasonCode.AI_FEATURE_NOT_AVAILABLE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_403_FORBIDDEN,
        # Shown when the refusal carries no text of its own; see
        # _refusal_reason.
        "This feature isn't included in your plan.",
        "Upgrade your plan, or ask your school administrator to enable it.",
        retryable=False,
    ),
    # An individual teacher's overage purchase would exceed their plan's
    # per-cycle cap (billing.stripe_service.StripeOverageService). Mirrors
    # LICENCE_SEATS_EXCEEDED's shape: the cap and what's left stay
    # machine-readable in params, same as the message.
    ReasonCode.OVERAGE_CAP_EXCEEDED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        # H-268 (the owner's wording, via the SM 2026-10-27). Two
        # sentences, picked from the params by variant_from_params:
        # remaining > 0 gets the default; remaining == 0 gets
        # "cap_reached". H-233's rule holds: the zero sentence never says
        # "reduce the quantity to 0 or fewer". H-296: owner reworded both
        # sentences 2026-11-05 ("credit packs", "billing period").
        "You can buy up to {max_blocks} credit packs per billing period. "
        "Reduce the quantity to {remaining} or fewer.",
        "Choose fewer credit packs, or wait until your next billing period.",
        retryable=False,
        params=frozenset({"max_blocks", "remaining"}),
        alternative_messages={
            "cap_reached": (
                "You've bought the maximum of {max_blocks} credit packs "
                "for this billing period. You can buy more when your next "
                "period starts."
            ),
        },
        variant_from_params=_overage_cap_variant,
    ),
    # The generic throttle catch-all (custom_exception_handler, users/
    # exceptions.py): any DRF `Throttled` without its own `.envelope`
    # (i.e. not one of the three named sign-in locks) gets this code.
    # `wait_seconds` comes straight from the exception's own `wait`
    # attribute, the same number DRF already puts in `detail` and the
    # `Retry-After` header - this only makes it machine-readable too.
    ReasonCode.RATE_LIMITED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_429_TOO_MANY_REQUESTS,
        "Too many requests. Please wait {wait_seconds} second(s) and try " "again.",
        "Wait, then try again.",
        retryable=True,
        params=frozenset({"wait_seconds"}),
    ),
    ReasonCode.NOT_RETRYABLE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        # S7b: `why` is a server constant, given through `display` (an upload
        # item: its file isn't kept, F4); the default is the general case.
        "{why}",
        "Fix what its failure message describes first, then try again.",
        retryable=False,
        # resolution: "replace_file" for an upload item (re-upload it).
        params=frozenset({"why", "resolution"}),
        defaults={"why": "This item can't be retried as it is."},
        alternative_remediations=(UPLOAD_FILE_AGAIN_REMEDIATION,),
    ),
    # The three sign-in locks (v2's S6a N3, SM ruling). Approved by QA
    # (the founder) on 2026-09-30, catalogue section A. Their responses keep
    # every field the auth docs promise; the envelope is ADDED beside them
    # (`add_coded_envelope`), and each keeps its own display text - these
    # messages are what a raised CodedError would show.
    ReasonCode.RESET_LOCKED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_429_TOO_MANY_REQUESTS,
        "Password reset is paused on this account for a while, because the "
        "code was entered incorrectly too many times.",
        "Wait until the time shown, then request a new code. Your password "
        "has not been changed.",
        retryable=True,
    ),
    ReasonCode.VERIFY_LOCKED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_429_TOO_MANY_REQUESTS,
        "Too many incorrect codes for this email address.",
        "Wait, then request a new verification email.",
        retryable=True,
    ),
    ReasonCode.ACCOUNT_LOCKED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_401_UNAUTHORIZED,
        "Too many failed sign-in attempts. Please try again later.",
        "Wait a few minutes and try again, or reset your password.",
        retryable=True,
    ),
    # H-34: the owner's two approved sentences, verbatim (team/
    # approved_wording_h34_admin_lock_2026-11-11.md #1 and #2). The sign-in
    # doors pick "no_school" for a user with no school (users.sign_in_lock).
    # No remediation: each sentence already says what to do (SM R2).
    ReasonCode.ACCOUNT_LOCKED_BY_ADMIN: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_401_UNAUTHORIZED,
        "An administrator has locked your account. "
        "Please contact your school administrator to unlock it.",
        "",
        retryable=False,
        alternative_messages={
            "no_school": "An administrator has locked your account. "
            "Please contact the Grade A Plus team to unlock it."
        },
    ),
    ReasonCode.INVALID_CREDENTIALS: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_401_UNAUTHORIZED,
        "That email and password don't match. "
        "Check them and try again, or reset your password.",
        "Check your email and password, or reset your password.",
        retryable=False,
    ),
    # ------------------------------------------------------------------
    # QA catalogue additions, sections B-F (Epic A S7d). Approved AS WRITTEN
    # by the founder acting as QA, 2026-09-30:
    # docs/phase2/qa/catalogue_additions_proposal.md. Every text below is
    # the approved text; change one only through QA.
    #
    # B. Student registration paused (H-68: register_student's budget).
    # The message is today's text; DRF appends "Expected available in N
    # seconds." to the body's `detail` and sets Retry-After itself.
    # DEAD since H-152 closed the old student door (nothing raises it); kept in this merge-down; removal is H-207.
    ReasonCode.REGISTRATION_PAUSED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_429_TOO_MANY_REQUESTS,
        "Student registration is paused for a short while because of too "
        "many invalid activation codes. Please try again later; if your code "
        "has expired by then, ask for a new one.",
        "Try again in a few minutes. If your code has expired, ask your "
        "teacher for a new one.",
        retryable=True,
    ),
    # C. A photo or scan uploaded as a PDF (it was FILE_UNREADABLE).
    ReasonCode.FILE_NOT_A_PDF: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "{file_name} is not a PDF. If it is a photo or scan, upload it as an "
        "image instead.",
        "Upload the photo or scan as an image (JPEG, PNG, GIF or WebP).",
        retryable=False,
        params=_FILE,
    ),
    # D/F2 S2: a lesson file with no readable text, a scan or a photo (W5,
    # owner-approved 2026-11-28). Lesson upload never reads with AI
    # (BE-D-03), so there is nothing else to try; the message says what to do.
    ReasonCode.LESSON_FILE_NO_TEXT: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        lesson_wording.FILE_NO_TEXT,
        "",
        retryable=False,
    ),
    # D1. Roster import: the whole request (the import doesn't start).
    ReasonCode.ROSTER_NO_INPUT: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "Upload a roster file or paste your student list.",
        "Choose a CSV file, or paste rows copied from your spreadsheet.",
        retryable=False,
    ),
    # H-292: "Grade all" with nothing left to grade (was a ParseError,
    # logged as PARSE_ERROR). Owner-approved text; no remediation.
    ReasonCode.NOTHING_TO_GRADE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "No ungraded submissions to process.",
        "",
        retryable=False,
    ),
    ReasonCode.ROSTER_EMPTY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "This roster has no student rows.",
        "Check that the file has one student per row, then try again.",
        retryable=False,
    ),
    ReasonCode.ROSTER_FILE_UNREADABLE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "{file_name} isn't readable as text.",
        "Export your roster as a CSV file (UTF-8) and try again.",
        retryable=False,
        params=_FILE,
    ),
    ReasonCode.ROSTER_TOO_MANY_ROWS: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "This roster has {row_count} rows. Upload at most {max_rows} rows at a "
        "time.",
        "Split the roster into smaller files.",
        retryable=False,
        params=frozenset({"row_count", "max_rows"}),
    ),
    # D2. Roster import: one row. Item-level only (the import answers 200);
    # 422 if one is ever answered directly.
    ReasonCode.ROW_NAME_MISSING: _row_spec(
        "Row {row}: a first and a last name are required.",
        "Add the missing name and import the row again.",
    ),
    ReasonCode.ROW_NAME_INVALID: _row_spec(
        "Row {row}: each name needs between 2 and 150 characters.",
        "Correct the name and import the row again.",
    ),
    ReasonCode.ROW_ALREADY_ENROLLED: _row_spec(
        "Row {row}: {student_display} is already in this course.",
        "",
        params={"student_display"},
    ),
    ReasonCode.ROW_NAME_CLASH: _row_spec(
        "Row {row}: a student named {student_display} is already in this course.",
        "Add an email address to tell the two students apart.",
        params={"student_display"},
        # A row that already HAS an email (approved by QA, the founder,
        # 2026-10-01): one course can't hold two students of exactly the
        # same name, email or not.
        alternative_remediations=(
            "Two students in one course can't have exactly the same name, "
            "because papers are matched to students by name. Add a middle "
            "name or initial to tell them apart.",
        ),
    ),
    # Neutral on purpose (H-71): no role, no `account_type` param. Naming
    # the role let a teacher learn who on the platform is staff.
    ReasonCode.ROW_STAFF_EMAIL: _row_spec(
        "Row {row}: this email can't be added as a student.",
        "Use the student's own email address.",
    ),
    # Generic on purpose: never names the other school. The remediation is
    # in the message itself.
    ReasonCode.ROW_OTHER_SCHOOL: _row_spec(
        "Row {row}: this account can't be added to this school. If you "
        "believe this is a mistake, contact your school administrator.",
        "",
    ),
    # H-247: one email is one student with one name. Neutral on purpose:
    # never prints the stored name, so the import can't look one up.
    ReasonCode.ROW_NAME_MISMATCH: _row_spec(
        "Row {row}: this email already belongs to a student with a different " "name.",
        "Use the name on the student's account, or check the email address.",
    ),
    ReasonCode.ROW_ACCOUNT_DISABLED: _row_spec(
        "Row {row}: this student's account is disabled.",
        "Contact support if they should have access.",
    ),
    ReasonCode.ROW_EMAIL_INVALID: _row_spec(
        'Row {row}: "{email}" isn\'t a valid email address.',
        "Correct the email and import the row again.",
        params={"email"},
    ),
    ReasonCode.ROW_DUPLICATE: _row_spec(
        "Row {row} repeats row {first_row}.",
        "",
        params={"first_row"},
    ),
    ReasonCode.ROW_FAILED: _row_spec(
        "Row {row}: this student couldn't be added.",
        "Check the row and try again. If it keeps failing, contact support "
        "and quote the reference.",
        retryable=True,
    ),
    # E1. Licence teacher management: the whole request.
    ReasonCode.TEACHER_LIST_EMPTY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "Add at least one teacher.",
        "Enter the teachers' email addresses.",
        retryable=False,
        alternative_remediations=("Choose the teachers to remove.",),
    ),
    ReasonCode.LICENCE_INACTIVE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "This license isn't active, so teachers can't be added to it.",
        "Renew the license, or contact us.",
        retryable=False,
    ),
    # The approved text has two forms: "{remaining} seats left, but you're
    # adding {adding} teachers" and, with none left, "no seats left".
    # `availability` is that clause, given through `display`; the numbers
    # stay machine-readable in `params`.
    ReasonCode.LICENCE_SEATS_EXCEEDED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "Your license has {availability} ({in_use} of {max_seats} in use).",
        "Add fewer teachers, remove a teacher, or ask us to add seats.",
        retryable=False,
        params=frozenset(
            {"availability", "remaining", "adding", "in_use", "max_seats"}
        ),
    ),
    # E2. Licence teacher management: one teacher. Item-level only.
    ReasonCode.TEACHER_EMAIL_NOT_BUSINESS: _item_spec(
        "{email} isn't a school or work email address.",
        "Use the teacher's school or work email.",
        params={"email"},
    ),
    # Neutral on purpose: never names the account's role.
    ReasonCode.TEACHER_EMAIL_OTHER_ROLE: _item_spec(
        "This email can't be added as a teacher.",
        "Use the teacher's own account email.",
    ),
    # Neutral on purpose (H-85): the teacher has a subscription of their
    # own, and nothing here - the code's name, the text, a param - may say
    # so. The text is billing.license_service's H-85 sentence.
    ReasonCode.TEACHER_CANNOT_JOIN_YET: _item_spec(
        "This teacher can't be added to your school yet. "
        "Please ask them to contact support.",
        "Ask the teacher to contact support.",
    ),
    # Generic on purpose: never names the other school.
    ReasonCode.TEACHER_IN_OTHER_SCHOOL: _item_spec(
        "This teacher already belongs to another school.",
        "Contact support if the teacher has moved schools.",
    ),
    ReasonCode.TEACHER_ALREADY_ON_LICENCE: _item_spec(
        "{email} is already on this license.",
        "",
        params={"email"},
    ),
    ReasonCode.TEACHER_NOT_ON_LICENCE: _item_spec(
        "This teacher isn't an active teacher on this license.",
        "",
    ),
    ReasonCode.TEACHER_ADD_FAILED: _item_spec(
        "We couldn't add this teacher.",
        "Try again. If it keeps failing, contact support and quote the " "reference.",
        retryable=True,
    ),
    ReasonCode.TEACHER_REMOVE_FAILED: _item_spec(
        "We couldn't remove this teacher.",
        "Try again. If it keeps failing, contact support and quote the " "reference.",
        retryable=True,
    ),
    # F. Publishing grades: the single publish (400) and, per item, the
    # skipped list of publish-all.
    ReasonCode.SUBMISSION_NOT_GRADED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "This submission hasn't been graded yet, so it can't be published.",
        "Grade it first, then publish.",
        retryable=False,
        # POST submissions/{id}/refresh-feedback (SM review 2026-12-03) and
        # PATCH update-grade (owner 4B): each route's existing sentence.
        # update-grade answers with no remediation (NO_REMEDIATION).
        alternative_messages={
            "refresh_feedback": grade_edit_wording.NOT_GRADED,
            "update_grade": grade_edit_wording.NOT_GRADED,
            # Epic E3, W1 (owner-approved 2026-12-22): no remediation.
            "feedback_edits": feedback_wording.NOT_GRADED,
        },
        alternative_remediations=("Grade it first, then refresh the feedback.",),
    ),
    # POST submissions/{id}/refresh-feedback with a re-grade waiting for the
    # teacher's approval (owner-approved D1, 2026-12-03, word for word: the
    # sentence, then what to do; what to do changed by the owner 2026-12-23,
    # since a hand edit no longer releases a held re-grade).
    ReasonCode.REGRADE_AWAITING_APPROVAL: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "This submission has a re-grade waiting for your approval.",
        REGRADE_AWAITING_APPROVAL_NEXT,
        retryable=False,
        # Epic I-2: POST submissions/{id}/grade-history/{entry}/restore with
        # a re-grade held. Approved by the owner (2026-12-23).
        alternative_remediations=(RESTORE_HELD_NEXT,),
    ),
    # Epic I-2: POST submissions/{id}/discard-held-result with nothing held.
    # Approved by the owner (2026-12-23). No remediation.
    ReasonCode.NO_HELD_REGRADE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "This submission has no re-grade waiting for your approval.",
        "",
        retryable=False,
    ),
    # Epic I-2 push 2: a strictness that is not lenient, standard or strict,
    # on a grade route or a setting. Approved by the owner
    # (W1, 2026-12-27). No remediation: the message says it.
    ReasonCode.INVALID_STRICTNESS: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        "Choose Lenient, Standard or Strict.",
        "",
        retryable=False,
    ),
    # PATCH submissions/{id}/update-grade (owner 4B, 2026-12-03): each
    # refusal the route gives itself, its existing sentence word for word
    # (students/grade_edit_wording.py). No remediation: each sentence says
    # what to send. A number param reads in the sentence as :g.
    ReasonCode.GRADE_EDIT_INVALID: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        grade_edit_wording.NOTHING_TO_UPDATE,
        "",
        retryable=False,
        params=frozenset({"question", "max", "total", "sent"}),
        alternative_messages={
            "score_not_a_number": grade_edit_wording.SCORE_NOT_A_NUMBER,
            "score_out_of_range": grade_edit_wording.SCORE_OUT_OF_RANGE,
            "empty_question_scores": grade_edit_wording.EMPTY_QUESTION_SCORES,
            "duplicate_question": grade_edit_wording.DUPLICATE_QUESTION,
            "question_not_a_number": grade_edit_wording.NOT_A_NUMBER,
            "too_many_decimals": grade_edit_wording.TOO_MANY_DECIMALS,
            "unknown_question": grade_edit_wording.UNKNOWN_QUESTION,
            "question_out_of_range": grade_edit_wording.OUT_OF_RANGE,
            "total_over_maximum": grade_edit_wording.TOTAL_OVER_MAXIMUM,
            "total_disagrees": grade_edit_wording.TOTAL_DISAGREES,
        },
    ),
    # The grade on record cannot take a hand edit until it is graded again
    # (no question breakdown to edit, or no maximum to work a percentage
    # from). Each sentence already says to re-grade.
    ReasonCode.GRADE_EDIT_NEEDS_REGRADE: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        grade_edit_wording.UNREADABLE_BREAKDOWN,
        "",
        retryable=False,
        alternative_messages={"no_maximum": grade_edit_wording.NO_RECORDED_MAXIMUM},
    ),
    # Owner 2026-12-02 (Q3 = A2): publishing an assignment that has no
    # questions yet (assignments.publishing). Text approved by the owner.
    ReasonCode.ASSIGNMENT_NOT_PROCESSED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_400_BAD_REQUEST,
        "This assignment hasn't been processed yet, so it can't be published.",
        "Save it again to retry.",
        retryable=False,
    ),
    # Owner 2026-12-03, approved word for word: a typed create with the
    # course, title and text of an existing assignment (the database's
    # unique_assignment_per_course), refused before anything is processed.
    ReasonCode.ASSIGNMENT_ALREADY_EXISTS: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "This course already has an assignment with this title and text.",
        "Open that assignment, or change the title.",
        retryable=False,
    ),
    # Owner 2026-12-13, approved word for word: a typed create that repeats
    # one the AI is still reading. `task_id` is
    # that one's task, sent only to the teacher who started it.
    ReasonCode.ASSIGNMENT_STILL_PROCESSING: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "We're still working on an assignment with this title and text.",
        "Wait for it to finish, or change the title.",
        retryable=False,
        params=frozenset({"task_id"}),
    ),
    # Owner 2026-12-03, approved word for word: the AI could not turn a
    # teacher's typed text into an assignment, or the save refused what it
    # returned. Typed paths only; uploads keep their own codes.
    ReasonCode.ASSIGNMENT_EXTRACTION_FAILED: ReasonSpec(
        ErrorClass.PROVIDER,
        status.HTTP_502_BAD_GATEWAY,
        "We couldn't turn this text into an assignment.",
        "Try again. If it keeps happening, contact support and quote the " "reference.",
        retryable=True,
    ),
    # Owner 2026-12-12, approved word for word: "Create with AI" got no
    # usable assignment (an empty, broken or cut-off reply, or too many tool
    # rounds). Not retryable as-is: the same prompt has already had its
    # tries. Raise it only where no charge is left standing.
    ReasonCode.ASSIGNMENT_GENERATION_FAILED: ReasonSpec(
        ErrorClass.MODEL,
        status.HTTP_502_BAD_GATEWAY,
        "The AI didn't return an assignment. You weren't charged.",
        "Change your request, then try again.",
        retryable=False,
    ),
    # Owner 2026-12-13, approved word for word: a dashboard assistant question
    # whose every try failed because of the AI. The server has already had its
    # tries. Raise it only where no charge is left standing.
    ReasonCode.ASSISTANT_ANSWER_FAILED: ReasonSpec(
        ErrorClass.MODEL,
        status.HTTP_502_BAD_GATEWAY,
        "The AI didn't return an answer. You weren't charged.",
        "Try again. If it keeps happening, contact support and quote the " "reference.",
        retryable=False,
    ),
    # Epic C1 tags (plan 11 D6). No remediation: each message already says
    # what to do (SM ruling 3). TAG_NAME_TAKEN names the existing tag's type
    # label and its stored spelling, not what the requester typed.
    ReasonCode.TAG_NAME_TAKEN: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        'You already have a {tag_type} tag named "{name}".',
        "",
        retryable=False,
        params=frozenset({"tag_type", "name"}),
    ),
    ReasonCode.TAG_CHANGED_SINCE_CHECK: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        "The items with this tag changed since you checked. Review the new "
        "count and try again.",
        "",
        retryable=True,
    ),
    # C3 lesson tags, W1 and W2 owner-approved 2026-12-03 (tags/wording.py).
    ReasonCode.LESSON_IN_USE: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        tag_wording.LESSON_IN_USE,
        tag_wording.LESSON_IN_USE_REMEDIATION,
        retryable=True,
        params=frozenset({"affected_count"}),
    ),
    ReasonCode.LESSON_TAG_RENAME_NOT_ALLOWED: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        tag_wording.LESSON_TAG_RENAME_NOT_ALLOWED,
        tag_wording.LESSON_TAG_RENAME_NOT_ALLOWED_REMEDIATION,
        retryable=False,
    ),
    ReasonCode.TAG_NAME_MISSING: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        "Enter a tag name.",
        "",
        retryable=False,
    ),
    ReasonCode.TAG_NAME_TOO_LONG: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        "Tag names can be up to 100 characters.",
        "",
        retryable=False,
    ),
    ReasonCode.TOO_MANY_TAGS: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        "An assignment can have up to 50 tags.",
        "",
        retryable=False,
    ),
    # Epic F1 departments (owner-approved wording W1-W6, W13, 2026-11-19; the
    # texts live in departments/wording.py). Remediation stays empty: each
    # message already says what to do.
    ReasonCode.DEPARTMENT_NAME_TAKEN: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        dept_wording.NAME_TAKEN,
        "",
        retryable=False,
        params=frozenset({"name"}),
    ),
    ReasonCode.DEPARTMENT_NAME_INVALID: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        dept_wording.NAME_INVALID,
        "",
        retryable=False,
    ),
    ReasonCode.DEPARTMENT_ALREADY_MEMBER: _item_spec(dept_wording.ALREADY_MEMBER, ""),
    ReasonCode.DEPARTMENT_CONTENT_CHOICE_REQUIRED: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        dept_wording.CONTENT_CHOICE_REQUIRED,
        "",
        retryable=False,
        params=frozenset({"item_count"}),
    ),
    ReasonCode.DEPARTMENT_REASSIGN_TARGET_INVALID: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        dept_wording.REASSIGN_TARGET_INVALID,
        "",
        retryable=False,
    ),
    ReasonCode.DEPARTMENT_TOO_MANY_TEACHERS: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        dept_wording.TOO_MANY_TEACHERS,
        "",
        retryable=False,
    ),
    ReasonCode.DEPARTMENT_BATCH_TOO_LARGE: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        dept_wording.BATCH_TOO_LARGE,
        "",
        retryable=False,
    ),
    # D/F2. W10 was approved with F1 (departments/wording.py); T1-T3
    # owner-approved 2026-11-30 (tags/wording.py).
    ReasonCode.DEPARTMENT_EDIT_RESTRICTED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_403_FORBIDDEN,
        dept_wording.EDITING_OFF,
        "",
        retryable=False,
    ),
    ReasonCode.DEPARTMENT_TAG_NAME_TAKEN: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        tag_wording.DEPARTMENT_NAME_TAKEN,
        "",
        retryable=False,
        params=frozenset({"tag_type", "name"}),
    ),
    ReasonCode.TAG_MERGE_SAME: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        tag_wording.MERGE_SAME,
        "",
        retryable=False,
    ),
    ReasonCode.TAG_MERGE_TYPE_MISMATCH: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        tag_wording.MERGE_TYPE_MISMATCH,
        "",
        retryable=False,
    ),
    # Epic E3: editing the AI feedback (PLAN §4.6). W2-W9 owner-approved
    # 2026-12-22, word for word (students/feedback_edit_wording.py). No
    # remediation: each sentence says what to do.
    ReasonCode.FEEDBACK_NOT_READY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        feedback_wording.NOT_READY,
        "",
        retryable=True,
    ),
    ReasonCode.FEEDBACK_BEING_REWRITTEN: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        feedback_wording.BEING_REWRITTEN,
        "",
        retryable=True,
    ),
    ReasonCode.FEEDBACK_EDIT_CONFLICT: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_412_PRECONDITION_FAILED,
        feedback_wording.EDIT_CONFLICT,
        "",
        retryable=False,
    ),
    ReasonCode.FEEDBACK_VERSION_REQUIRED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_428_PRECONDITION_REQUIRED,
        feedback_wording.VERSION_REQUIRED,
        "",
        retryable=False,
    ),
    ReasonCode.FEEDBACK_SECTION_NOT_EDITABLE: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        feedback_wording.SECTION_NOT_EDITABLE,
        "",
        retryable=False,
        params=frozenset({"section"}),
    ),
    # W7, and W8 for a list with too many lines (variant "lines").
    ReasonCode.FEEDBACK_EDIT_TOO_LONG: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        feedback_wording.TOO_LONG,
        "",
        retryable=False,
        params=frozenset({"section", "limit"}),
        alternative_messages={"lines": feedback_wording.TOO_MANY_LINES},
    ),
    ReasonCode.FEEDBACK_HAS_EDITS: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        feedback_wording.HAS_EDITS,
        "",
        retryable=False,
    ),
    # D/F2 S1, the lesson core. W6, W7 and W15 owner-approved 2026-11-28;
    # L1 (too large) and L2 (too many tags) approved 2026-11-30 (lessons/wording.py).
    ReasonCode.LESSON_EDIT_CONFLICT: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_412_PRECONDITION_FAILED,
        lesson_wording.EDIT_CONFLICT,
        "",
        retryable=False,
        params=frozenset({"name", "time", "version"}),
    ),
    ReasonCode.LESSON_VERSION_REQUIRED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_428_PRECONDITION_REQUIRED,
        lesson_wording.VERSION_REQUIRED,
        "",
        retryable=False,
    ),
    ReasonCode.LESSON_LIMIT_REACHED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        lesson_wording.LIMIT_REACHED,
        "",
        retryable=False,
        params=frozenset({"limit"}),
    ),
    ReasonCode.LESSON_TOO_LARGE: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        lesson_wording.TOO_LARGE,
        "",
        retryable=False,
    ),
    ReasonCode.LESSON_TOO_MANY_TAGS: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_400_BAD_REQUEST,
        lesson_wording.TOO_MANY_TAGS,
        "",
        retryable=False,
    ),
    # S6, Q11 B: L3, owner-approved 2026-11-30.
    ReasonCode.LESSON_DELETE_NOT_ALLOWED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_403_FORBIDDEN,
        lesson_wording.DELETE_NOT_ALLOWED,
        "",
        retryable=False,
    ),
    # D/F2 S7, the shared library. W8 and W15 owner-approved 2026-11-28,
    # LB1-LB4 on 2026-11-30 (library/wording.py).
    ReasonCode.LIBRARY_EDIT_CONFLICT: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_412_PRECONDITION_FAILED,
        library_wording.EDIT_CONFLICT,
        "",
        retryable=False,
        params=frozenset({"name", "time", "version"}),
    ),
    ReasonCode.LIBRARY_VERSION_REQUIRED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_428_PRECONDITION_REQUIRED,
        library_wording.VERSION_REQUIRED,
        "",
        retryable=False,
    ),
    ReasonCode.LIBRARY_DELETE_NOT_ALLOWED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_403_FORBIDDEN,
        library_wording.DELETE_NOT_ALLOWED,
        "",
        retryable=False,
    ),
    ReasonCode.LIBRARY_ADMIN_MAY_NOT_ADD: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_403_FORBIDDEN,
        library_wording.ADMIN_MAY_NOT_ADD,
        "",
        retryable=False,
    ),
    ReasonCode.LIBRARY_ADMIN_MAY_NOT_EDIT: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_403_FORBIDDEN,
        library_wording.ADMIN_MAY_NOT_EDIT,
        "",
        retryable=False,
    ),
    ReasonCode.LIBRARY_LIMIT_REACHED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        library_wording.LIMIT_REACHED,
        "",
        retryable=False,
        params=frozenset({"limit"}),
    ),
    # Copy-in of an assignment with no questions yet: that item fails, the
    # rest of the batch goes on (owner B, 2026-12-18).
    ReasonCode.ASSIGNMENT_NOT_READY_TO_COPY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        library_wording.NOT_READY_TO_COPY,
        "",
        retryable=False,
    ),
    # Upload quote (plan rev 3 section 3). Wording APPROVED by the owner,
    # 2026-11-20 (docs/evidence/upload-quotes/WORDING.md). None names a file.
    ReasonCode.QUOTE_NOT_READY: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "We're still working out what these files will cost.",
        "Wait a moment, then try again.",
        retryable=True,
    ),
    ReasonCode.QUOTE_EXPIRED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_410_GONE,
        "This upload waited more than {lifetime_minutes} minutes, so we removed"
        " the files.",
        "Upload the files again.",
        retryable=False,
        params=frozenset({"lifetime_minutes", "expires_at"}),
        # Owner Q19 A, 2026-11-23: singular when the lifetime is 1.
        alternative_messages={
            "one_minute": (
                "This upload waited more than 1 minute, so we removed the files."
            ),
        },
        variant_from_params=_one_minute_variant,
    ),
    ReasonCode.QUOTE_CLOSED: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_409_CONFLICT,
        "This upload has already been started or cancelled.",
        "",
        retryable=False,
    ),
    ReasonCode.QUOTE_STORAGE_FULL: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        "We can't hold more files for you right now.",
        "Start or cancel your waiting uploads, then try again.",
        retryable=False,
    ),
    ReasonCode.QUOTE_TOO_MANY_OPEN: ReasonSpec(
        ErrorClass.USER,
        status.HTTP_429_TOO_MANY_REQUESTS,
        "You have too many uploads waiting for you to start them.",
        "Start or cancel one of them, then try again.",
        retryable=False,
    ),
    ReasonCode.QUOTE_FILE_NOT_KEPT: ReasonSpec(
        ErrorClass.SYSTEM,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "We couldn't keep one of the files.",
        "Add that file again.",
        retryable=True,
        retry_after=10,
    ),
    # NFR-CMP-04 erasure refusals (owner-approved wording, 2026-11-08).
    # Remediation stays empty.
    ReasonCode.STUDENT_ERASE_NOT_ONLY_A_STUDENT: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        "We can't erase this account because it is also used as a teacher or"
        " administrator account.",
        "",
        retryable=False,
    ),
    ReasonCode.STUDENT_ERASE_WALLET_NOT_EMPTY: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        "We can't erase this account because its credit wallet has credits or a"
        " credit history.",
        "",
        retryable=False,
    ),
    ReasonCode.STUDENT_ERASE_BILLING_RECORDS: ReasonSpec(
        ErrorClass.VALIDATION,
        status.HTTP_409_CONFLICT,
        "We can't erase this account because it has billing records.",
        "",
        retryable=False,
    ),
}

#: Recorded in the audit trail only; the auth views shape their responses.
AUDIT_ONLY_CODES = frozenset(
    {
        ReasonCode.ACCOUNT_DEACTIVATED,
        ReasonCode.WRONG_PASSWORD,
        ReasonCode.INVALID_CODE,
        ReasonCode.CODE_EXPIRED,
        ReasonCode.CODE_MISSING,
        ReasonCode.CODE_NOT_REQUESTED,
        ReasonCode.REFRESH_TOKEN_MISSING,
        ReasonCode.REFRESH_TOKEN_INVALID,
        ReasonCode.SESSION_REVOKE_FAILED,
        ReasonCode.GOOGLE_SIGN_IN_REFUSED,
        ReasonCode.GOOGLE_CODE_MISSING,
        ReasonCode.GOOGLE_EXCHANGE_FAILED,
        ReasonCode.GOOGLE_TOKEN_INVALID,
        ReasonCode.GOOGLE_EMAIL_UNVERIFIED,
        ReasonCode.INVALID_REQUEST,
        ReasonCode.SERVER_ERROR,
        ReasonCode.FAILED_AUTH_CAPPED,
        ReasonCode.COURSE_NOT_REACHABLE,
    }
)

#: F8: the lowercase codes clients already read, kept for one release beside
#: `reason_code`. Remove in the release after S6 ships.
LEGACY_CODES = {
    ReasonCode.INSUFFICIENT_CREDITS: "insufficient_credits",
    ReasonCode.AI_FEATURE_NOT_AVAILABLE: "ai_feature_not_available",
}

_SCALARS = (str, int, float, bool)


class CodedError(Exception):
    """A failure with a stable reason code.

    `str(error)` is the display message, rendered from the spec and the
    whitelisted scalar `params`. `display` optionally says how a placeholder
    reads in the message when its param is machine-readable (an int byte
    count shown as "63.2 MB"): message only, never in the body's `params`.
    `detail` is for logs only and never reaches a response. A subclass fixes
    its code with the `reason_code` attribute. `remediation` optionally picks
    one of the spec's `alternative_remediations` (S7d).

    It survives being serialized, as Celery does to a task's failure: its
    `args` are `(reason_code, params, None, display)`, which is exactly what
    the constructor takes, so both `cls(*args)` (Celery's json result
    backend, production's serializer) and pickle's default reduce rebuild it
    with the same code, params and message. `detail` is deliberately left
    out of `args`: it is for logs, not for a result backend. Pickle keeps it
    (it restores `__dict__`); json does not.
    """

    reason_code: ReasonCode | None = None

    def __init__(
        self,
        reason_code=None,
        params=None,
        detail=None,
        display=None,
        remediation=None,
        variant=None,
    ):
        code = reason_code or type(self).reason_code
        if code is None:
            raise TypeError("CodedError needs a reason_code")
        code = ReasonCode(code)
        if code not in REASON_CODES:
            raise ValueError(f"{code} is audit-only and has no error body")
        spec = REASON_CODES[code]
        params = dict(params or {})
        unknown = set(params) - spec.params
        if unknown:
            raise ValueError(f"{code}: params not allowed: {sorted(unknown)}")
        not_scalar = [k for k, v in params.items() if not isinstance(v, _SCALARS)]
        if not_scalar:
            raise TypeError(f"{code}: params must be scalars: {sorted(not_scalar)}")
        if variant is not None and variant not in spec.alternative_messages:
            raise ValueError(f"{code}: not an approved message variant: {variant!r}")
        # H-268: when the raiser names no variant, the spec may pick one
        # from the params (OVERAGE_CAP_EXCEEDED at 0 blocks left). The
        # raiser's own variant= still wins, and the spec-chosen one does
        # NOT ride in args (it is re-derived from the same params).
        chosen = variant
        if chosen is None and spec.variant_from_params is not None:
            chosen = spec.variant_from_params(params)
        display = dict(display or {})
        stray = set(display) - spec.placeholders(chosen)
        if stray:
            raise ValueError(f"{code}: display for no placeholder: {sorted(stray)}")
        not_text = [k for k, v in display.items() if not isinstance(v, str)]
        if not_text:
            raise TypeError(f"{code}: display values must be text: {sorted(not_text)}")
        missing = (
            spec.placeholders(chosen) - set(params) - set(spec.defaults) - set(display)
        )
        if missing:
            raise ValueError(f"{code}: params missing: {sorted(missing)}")
        if remediation is not None and remediation not in (
            NO_REMEDIATION,
            *spec.alternative_remediations,
        ):
            raise ValueError(f"{code}: not an approved remediation: {remediation!r}")
        self.reason_code = code
        self.params = params
        self.detail = detail
        self._spec = spec
        self._message = spec.render(params, display, chosen)
        self._remediation = remediation
        self._variant = variant
        super().__init__(self._message)
        # After super().__init__: Exception.__init__ would set args to the
        # message, and a DRF APIException base sets none at all. A chosen
        # remediation (5th) and message variant (6th) ride only when there
        # is one, so every existing error keeps its 4-tuple.
        extra: tuple = ()
        if variant is not None:
            extra = (remediation, variant)
        elif remediation is not None:
            extra = (remediation,)
        self.args = (code.value, params, None, display or None) + extra

    def __str__(self):
        return self._message

    @property
    def spec(self):
        return self._spec

    @property
    def message(self):
        return str(self)

    @property
    def remediation(self):
        """What to do next: the chosen alternative, else the spec's (None
        when the spec has nothing to suggest)."""
        if self._remediation is not None:
            # NO_REMEDIATION ("") is null: nothing more to do.
            return self._remediation or None
        return self._spec.remediation or None


INDIVIDUAL_CREDITS_VARIANT = "individual"


def credit_refusal_variant(error):
    """H-281: "individual" for a plain credit refusal whose billed user is
    an individual teacher (InsufficientCreditsError.individual), else None.
    A coded refusal (the mid-batch one) carries its own message."""
    from billing.errors import InsufficientCreditsError

    if (
        isinstance(error, InsufficientCreditsError)
        and not isinstance(error, CodedError)
        and getattr(error, "individual", False)
    ):
        return INDIVIDUAL_CREDITS_VARIANT
    return None


def credit_refusal_message(error):
    """The fixed sentence a client reads for a plain credit refusal."""
    spec = REASON_CODES[ReasonCode.INSUFFICIENT_CREDITS]
    return spec.template(credit_refusal_variant(error))


def credit_refusal_remediation(variant):
    """The remediation for a credit refusal of `variant`; None for the
    spec's own (the school sentence)."""
    if variant == INDIVIDUAL_CREDITS_VARIANT:
        return REASON_CODES[ReasonCode.INSUFFICIENT_CREDITS].alternative_remediations[0]
    return None


def _refusal_reason(error):
    """(code, message) for the two refusals that predate CodedError, or
    None. Their shown message is unchanged (describe_user_error)."""
    from AutoGrader.error_messages import describe_user_error
    from billing.access_control import AIFeatureNotAvailableError
    from billing.errors import InsufficientCreditsError

    if isinstance(error, InsufficientCreditsError):
        return ReasonCode.INSUFFICIENT_CREDITS, describe_user_error(error)
    if isinstance(error, AIFeatureNotAvailableError):
        code = ReasonCode.AI_FEATURE_NOT_AVAILABLE
        return code, describe_user_error(
            error, fallback_message=REASON_CODES[code].message
        )
    return None


def reason_of(error):
    """(code, params, message) for a coded failure, or None."""
    if isinstance(error, CodedError):
        return error.reason_code, dict(error.params), error.message
    refusal = _refusal_reason(error)
    if refusal is not None:
        code, message = refusal
        return code, {}, message
    return None


def is_user_error(error):
    """E2E F8: True for a failure whose catalogue class is USER (an
    unreadable or unsupported file, a credit refusal and the like): an
    expected outcome, logged as a warning, not a fault."""
    if isinstance(error, CodedError):
        code = error.reason_code
    else:
        refusal = _refusal_reason(error)
        if refusal is None:
            return False
        code = refusal[0]
    if code is None:
        return False
    spec = REASON_CODES.get(ReasonCode(code))
    return spec is not None and spec.error_class == ErrorClass.USER


class _UserErrorMeta(type):
    def __instancecheck__(cls, instance):
        return is_user_error(instance)


class ExpectedUserError(metaclass=_UserErrorMeta):
    """E2E F8: `isinstance(error, ExpectedUserError)` is is_user_error. A
    Celery task lists it in `throws`, which Celery reads only to log such a
    failure at INFO without a traceback ("expected") instead of ERROR
    "raised unexpected"; it changes nothing else about the failure."""


def coded_body(code, params, message, remediation=None):
    """The envelope for `code`, as the view payload. `remediation` is a
    CodedError's chosen one; by default the spec's (null for "nothing to
    do"). NO_REMEDIATION is null too, never the spec's."""
    code = ReasonCode(code)
    spec = REASON_CODES[code]
    body = {
        "error": message,
        "reason_code": code.value,
        "error_class": spec.error_class.value,
        "remediation": (
            None
            if remediation == NO_REMEDIATION
            else remediation or spec.remediation or None
        ),
        "retryable": spec.retryable,
        "params": params,
        "reference": get_request_id(),
    }
    if code in LEGACY_CODES:
        body["code"] = LEGACY_CODES[code]
    return body


def add_coded_envelope(data, code, message, *, code_value=None, params=None):
    """ADD the coded envelope to a body a view or DRF already built (the F8
    pattern): every key the body has - the fields its docs promise - stays
    exactly as it was. `code_value` sets `code` only if the body has none.
    `params` defaults to empty (the three named locks have none).

    `error` (the envelope's display sentence) is NOT added: these bodies
    already carry their text as `message` or `detail`, and a second text key
    would change what the renderer shows."""
    body = coded_body(code, dict(params or {}), message)
    for key in ENVELOPE_KEYS:
        if key in body and key not in data:
            data[key] = body[key]
    if code_value is not None and "code" not in data:
        data["code"] = code_value
    return data


def coded_response(error):
    """The HTTP answer to a coded failure: its spec's status and the
    envelope. None for anything else, so a caller can fall through."""
    reason = reason_of(error)
    if reason is None:
        return None
    code, params, message = reason
    spec = REASON_CODES[code]
    if isinstance(error, CodedError):
        # NO_REMEDIATION passes through as itself, so coded_body keeps it null.
        remediation = (
            NO_REMEDIATION
            if error._remediation == NO_REMEDIATION
            else error.remediation
        )
    else:
        remediation = credit_refusal_remediation(credit_refusal_variant(error))
    response = Response(
        coded_body(code, params, message, remediation), status=spec.http_status
    )
    if spec.retry_after is not None:
        response["Retry-After"] = str(spec.retry_after)
    return response


def coded_entry(error, **fields):
    """One item of a sync batch route's result list (S7d: roster rows,
    licence teachers, publish-all's skipped list), for a coded failure or
    skip. `fields` are the route's own keys (row, name, status, ...), kept
    first. The coded keys match session-results' items
    (students.item_results) and a request's envelope; `error` is the legacy
    key, the same text as `message` (QA-ERR-03: never an exception's own
    text)."""
    spec = error.spec
    return {
        **fields,
        "error": error.message,
        "reason_code": error.reason_code.value,
        "error_class": spec.error_class.value,
        "message": error.message,
        "remediation": error.remediation,
        "retryable": spec.retryable,
        "params": dict(error.params),
        "reference": get_request_id(),
    }
