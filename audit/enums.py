"""The fixed vocabularies of the audit trail (FR-A-02, BE-A-05, A6).

`ActorRole`, `AuditOutcome`, `ErrorClass` and `RetentionClass` are closed sets
and are wired into the model as `choices`. `AuditAction` is deliberately NOT
wired into the model: it grows with every epic, and a `choices=` list would
turn each new verb into a migration. The emitter validates against it instead,
so a verb that is not in this file cannot be written.
"""

from django.db import models


class ActorRole(models.TextChoices):
    STUDENT = "STUDENT", "Student"
    TEACHER = "TEACHER", "Teacher"
    SCHOOL_ADMIN = "SCHOOL_ADMIN", "School admin"
    SUPER_ADMIN = "SUPER_ADMIN", "Super admin"
    SYSTEM = "SYSTEM", "System"
    # Epic A S1: someone not signed in (a failed sign-in, a refused code).
    # Distinct from SYSTEM, which is the app's own background work.
    ANONYMOUS = "ANONYMOUS", "Anonymous (not signed in)"


class AuditOutcome(models.TextChoices):
    SUCCESS = "SUCCESS", "Success"
    FAILURE = "FAILURE", "Failure"
    DENIED = "DENIED", "Denied"


class ErrorClass(models.TextChoices):
    """BE-A-05: every non-success outcome falls in exactly one of these."""

    USER = "USER", "User"
    VALIDATION = "VALIDATION", "Validation"
    PROVIDER = "PROVIDER", "Provider"
    MODEL = "MODEL", "Model"
    SYSTEM = "SYSTEM", "System"


class RetentionClass(models.TextChoices):
    """A6: 12 months for general events, 3 years for those touching student
    records, 7 years for financial/credit events. Stored per row so the
    retention sweep has a column to filter on."""

    GENERAL = "GENERAL", "General (12 months)"
    STUDENT_RECORD = "STUDENT_RECORD", "Student record (3 years)"
    FINANCIAL = "FINANCIAL", "Financial (7 years)"


class AuditAction(models.TextChoices):
    """One stable verb per meaningful action (FR-A-01). Success and failure are
    the row's `outcome`, not separate verbs, except where the requirement names
    them as separate events (grading requested / completed / failed)."""

    AUTH_LOGIN = "AUTH_LOGIN", "Sign-in"
    AUTH_LOGOUT = "AUTH_LOGOUT", "Sign-out"
    GRADING_REQUESTED = "GRADING_REQUESTED", "Grading requested"
    GRADING_COMPLETED = "GRADING_COMPLETED", "Grading completed"
    GRADING_FAILED = "GRADING_FAILED", "Grading failed"
    ASSIGNMENT_CREATE = "ASSIGNMENT_CREATE", "Assignment created"
    ASSIGNMENT_UPDATE = "ASSIGNMENT_UPDATE", "Assignment updated"
    ASSIGNMENT_DELETE = "ASSIGNMENT_DELETE", "Assignment deleted"
    ASSIGNMENT_COPY = "ASSIGNMENT_COPY", "Assignment copied"
    LESSON_CREATE = "LESSON_CREATE", "Lesson created"
    LESSON_UPDATE = "LESSON_UPDATE", "Lesson updated"
    LESSON_DELETE = "LESSON_DELETE", "Lesson deleted"
    # D/F2 (BE-D-06): label W16, owner-approved 2026-11-28.
    LESSON_COPY = "LESSON_COPY", "Lesson copied"
    TAG_CREATE = "TAG_CREATE", "Tag created"
    TAG_RENAME = "TAG_RENAME", "Tag renamed"
    TAG_DELETE = "TAG_DELETE", "Tag deleted"
    # D/F2: two tags merged into one (BE-C-05). Label T4 (owner-approved 2026-11-30).
    TAG_MERGE = "TAG_MERGE", "Tag merged"
    # Epic C1: an assignment's tags replaced as one set (plan 11 §3.3).
    ASSIGNMENT_TAGS_SET = "ASSIGNMENT_TAGS_SET", "Assignment tags changed"
    ROSTER_CHANGE = "ROSTER_CHANGE", "Roster changed"
    SUBMISSION_UPLOAD = "SUBMISSION_UPLOAD", "Submission uploaded"
    CREDIT_TRANSACTION = "CREDIT_TRANSACTION", "Credit transaction"
    # Epic B1a credit holds (plan 08 §3.2). Labels approved by the owner
    # (SM 2026-11-06).
    CREDIT_HOLD_RESERVED = "CREDIT_HOLD_RESERVED", "Credits held"
    CREDIT_HOLD_SETTLED = "CREDIT_HOLD_SETTLED", "Credit hold settled"
    CREDIT_HOLD_RELEASED = "CREDIT_HOLD_RELEASED", "Credit hold released"
    CREDIT_HOLD_SWEPT = "CREDIT_HOLD_SWEPT", "Stale credit hold cleared"
    # Epic B1c credit requests (plan 08 §7 item 1). Labels approved by the
    # owner (SM 2026-11-11).
    CREDIT_REQUEST_CREATE = "CREDIT_REQUEST_CREATE", "Credit request made"
    CREDIT_REQUEST_DECIDE = "CREDIT_REQUEST_DECIDE", "Credit request answered"
    # Upload quote: an unconfirmed quote ended by cancel or expiry. A confirm
    # is the existing SUBMISSION_UPLOAD.
    UPLOAD_QUOTE_ENDED = "UPLOAD_QUOTE_ENDED", "Upload quote ended"
    DEPARTMENT_CREATE = "DEPARTMENT_CREATE", "Department created"
    DEPARTMENT_UPDATE = "DEPARTMENT_UPDATE", "Department updated"
    DEPARTMENT_DELETE = "DEPARTMENT_DELETE", "Department deleted"
    DEPARTMENT_MEMBER_ADD = "DEPARTMENT_MEMBER_ADD", "Department member added"
    DEPARTMENT_MEMBER_REMOVE = "DEPARTMENT_MEMBER_REMOVE", "Department member removed"
    LIBRARY_ADD = "LIBRARY_ADD", "Library item added"
    LIBRARY_EDIT = "LIBRARY_EDIT", "Library item edited"
    LIBRARY_COPY = "LIBRARY_COPY", "Library item copied"
    # D/F2 S7 (Q11 B): label W16, owner-approved 2026-11-28.
    LIBRARY_DELETE = "LIBRARY_DELETE", "Library assignment removed"
    ADMIN_ACTION = "ADMIN_ACTION", "Admin action"
    DATA_EXPORT = "DATA_EXPORT", "Data export"
    # NFR-CMP-04: a student's data erased, in full or from a teacher's
    # courses (metadata.scope). Owner-approved label (2026-11-08).
    STUDENT_DATA_ERASE = "STUDENT_DATA_ERASE", "Student data erased"
    PERMISSION_CHANGE = "PERMISSION_CHANGE", "Permission changed"
    # Epic A completion S1: the generic event for a state-changing request
    # that recorded no named event. `metadata.route` says which route.
    STATE_CHANGE = "STATE_CHANGE", "State-changing request"
    # Epic A completion S2: a new account from self-registration
    # (POST /auth/register). Not AUTH_LOGIN - nobody is signed in until the
    # address is verified, and that /auth/verify success is the AUTH_LOGIN.
    ACCOUNT_REGISTER = "ACCOUNT_REGISTER", "Account registered"
    # Epic A completion S3 (D6): a retention sweep's record of its own run,
    # zero-count runs included, so a stopped sweep shows as a gap.
    AUDIT_RETENTION_SWEEP = "AUDIT_RETENTION_SWEEP", "Audit retention sweep"
    # Epic A completion S4 (plan 08 §5, D6): a human or bulk change to a
    # grade - update-grade, publish, publish-all, mark-reviewed, an admin
    # edit, a delete. AI grading is recorded on GRADING_COMPLETED instead.
    GRADE_CHANGE = "GRADE_CHANGE", "Grade changed"
    # Epic E3 (BE-E-08): a teacher saved or reverted edits of the AI
    # feedback, and new AI words (a re-grade, a refresh, an approval)
    # replaced the edits made on the old ones. Ids, section names and
    # counts only, never the text.
    FEEDBACK_EDIT = "FEEDBACK_EDIT", "Feedback edited"
    FEEDBACK_REVERT = "FEEDBACK_REVERT", "Feedback edit reverted"
    FEEDBACK_EDITS_REPLACED = (
        "FEEDBACK_EDITS_REPLACED",
        "Feedback edits replaced by new AI feedback",
    )
    # Epic A completion S4: a plan, status, period or seat change on a
    # subscription or a school licence.
    SUBSCRIPTION_CHANGE = "SUBSCRIPTION_CHANGE", "Subscription changed"
    # H-278: a session marked as, or cleared from being, THE active session
    # of its school or teacher (the previous one is in the metadata).
    SESSION_ACTIVE_CHANGE = "SESSION_ACTIVE_CHANGE", "Active session changed"
    # H-34: a super admin locked or unlocked a user's sign-in (actor the
    # admin, target the user). Unlock also clears the 5-try login lock.
    ACCOUNT_LOCK = "ACCOUNT_LOCK", "Sign-in locked"
    ACCOUNT_UNLOCK = "ACCOUNT_UNLOCK", "Sign-in unlocked"
    # Epic E2: grade categories and excused work. Labels approved by the
    # owner (OWNER_SHEET A1-A4, SM 2026-11-18).
    GRADE_CATEGORIES_CHANGE = "GRADE_CATEGORIES_CHANGE", "Grade categories changed"
    CATEGORY_TEMPLATE_CHANGE = "CATEGORY_TEMPLATE_CHANGE", "Category template changed"
    WORK_EXCUSED = "WORK_EXCUSED", "Work excused"
    EXCUSE_REMOVED = "EXCUSE_REMOVED", "Excuse removed"
    # Owner 2026-11-18: a teacher dismissed a failed batch item ("don't
    # retry"); reason_code is the item's code.
    BATCH_ITEM_DISMISSED = "BATCH_ITEM_DISMISSED", "Batch item dismissed"


# Actions that always touch a student's record, so they are kept 3 years.
# Any other action can be raised to STUDENT_RECORD per event by the caller
# (`touches_student_record=True`); no event can be lowered below its action's
# floor.
STUDENT_RECORD_ACTIONS = frozenset(
    {
        AuditAction.GRADING_REQUESTED,
        AuditAction.GRADING_COMPLETED,
        AuditAction.GRADING_FAILED,
        AuditAction.ROSTER_CHANGE,
        AuditAction.SUBMISSION_UPLOAD,
        AuditAction.GRADE_CHANGE,
        AuditAction.FEEDBACK_EDIT,
        AuditAction.FEEDBACK_REVERT,
        AuditAction.FEEDBACK_EDITS_REPLACED,
    }
)


# Plan 08 §4 (Epic B1a): the who/when/why of every charge is kept 7 years.
# Stored FINANCIAL at emit, and the retention sweep keeps these actions to
# the 7-year cutoff whatever class an older row was stored under.
FINANCIAL_ACTIONS = frozenset(
    {
        AuditAction.CREDIT_TRANSACTION,
        AuditAction.CREDIT_HOLD_RESERVED,
        AuditAction.CREDIT_HOLD_SETTLED,
        AuditAction.CREDIT_HOLD_RELEASED,
        AuditAction.CREDIT_HOLD_SWEPT,
        AuditAction.CREDIT_REQUEST_CREATE,
        AuditAction.CREDIT_REQUEST_DECIDE,
    }
)


class ReasonCode(models.TextChoices):
    """FR-A-06: the stable, machine-readable reason for a non-success outcome.

    One vocabulary for both the wire (a coded error body, see
    `AutoGrader/reason_codes.py`) and the audit trail (the emitter accepts
    only these as `AuditEvent.reason_code`). UPPER_SNAKE, stable: a client
    branches on the value, so a value is never renamed, only added.

    Every member is either user-facing (it has a spec in
    `AutoGrader.reason_codes.REASON_CODES`: status, message, remediation) or
    audit-only (`AutoGrader.reason_codes.AUDIT_ONLY_CODES`: the sign-in and
    session outcomes, whose responses the auth views already shape). A test
    ties the two lists to this enum. Design: 08a §1 and §4.1.
    """

    # The FR-A-06 / QA-ERR-02 catalogue (08a §1).
    MISSING_STUDENT_NAME = "MISSING_STUDENT_NAME", "Missing or unmatched student name"
    STUDENT_NOT_ON_ROSTER = "STUDENT_NOT_ON_ROSTER", "Student not on the roster"
    FILE_UNREADABLE = "FILE_UNREADABLE", "File unreadable"
    FILE_TYPE_UNSUPPORTED = "FILE_TYPE_UNSUPPORTED", "File type not supported"
    FILE_TOO_LARGE = "FILE_TOO_LARGE", "File too large"
    FILE_EMPTY = "FILE_EMPTY", "File is empty"
    SUBMISSION_EMPTY = "SUBMISSION_EMPTY", "Submission empty"
    RUBRIC_MISSING = "RUBRIC_MISSING", "Rubric missing"
    DUPLICATE_SUBMISSION = "DUPLICATE_SUBMISSION", "Duplicate submission"
    PROVIDER_FAILURE = "PROVIDER_FAILURE", "Grading service failure"
    INSUFFICIENT_CREDITS_MID_BATCH = (
        "INSUFFICIENT_CREDITS_MID_BATCH",
        "Credits ran out during a batch",
    )

    # Request-level refusals kept alongside the catalogue (08a §1, §4.4).
    INSUFFICIENT_CREDITS = "INSUFFICIENT_CREDITS", "Insufficient credits"
    AI_FEATURE_NOT_AVAILABLE = "AI_FEATURE_NOT_AVAILABLE", "AI feature not available"
    NOT_RETRYABLE = "NOT_RETRYABLE", "Not retryable"
    # An individual teacher's overage purchase would exceed their plan's
    # per-cycle cap (billing.stripe_service.StripeOverageService). Was a bare
    # ValueError (detail only, no reason_code); wired into the catalogue
    # alongside INSUFFICIENT_CREDITS and LICENCE_SEATS_EXCEEDED.
    OVERAGE_CAP_EXCEEDED = "OVERAGE_CAP_EXCEEDED", "Overage cap exceeded"
    # The generic per-IP/per-user throttle (AnonRateThrottle/ScopedRateThrottle/
    # UserRateThrottle, DRF's DEFAULT_THROTTLE_CLASSES and the named buckets in
    # users/throttling.py + dashboard/throttling.py) raises a bare DRF
    # `Throttled` with no reason code. The three NAMED sign-in locks
    # (RESET_LOCKED/VERIFY_LOCKED/ACCOUNT_LOCKED) already have their own codes
    # and keep taking priority; this is the catch-all for every other 429.
    RATE_LIMITED = "RATE_LIMITED", "Rate limited"

    # QA catalogue additions (docs/phase2/qa/catalogue_additions_proposal.md,
    # approved as written by the founder acting as QA, 2026-09-30), built in
    # Epic A S7d. B: student registration paused.
    # DEAD since H-152 closed the old student door (nothing raises it); kept in this merge-down; removal is H-207.
    REGISTRATION_PAUSED = "REGISTRATION_PAUSED", "Student registration paused"
    # C: a photo or scan uploaded as a PDF.
    FILE_NOT_A_PDF = "FILE_NOT_A_PDF", "File is not a PDF"
    # D/F2 S2: an uploaded lesson file with no readable text (a scan).
    LESSON_FILE_NO_TEXT = "LESSON_FILE_NO_TEXT", "Lesson file has no text"
    # D1: roster import, whole request.
    ROSTER_NO_INPUT = "ROSTER_NO_INPUT", "Roster: no input"
    ROSTER_EMPTY = "ROSTER_EMPTY", "Roster: no student rows"
    NOTHING_TO_GRADE = "NOTHING_TO_GRADE", "Grading: no ungraded submissions"
    ROSTER_FILE_UNREADABLE = "ROSTER_FILE_UNREADABLE", "Roster: file unreadable"
    ROSTER_TOO_MANY_ROWS = "ROSTER_TOO_MANY_ROWS", "Roster: too many rows"
    # D2: roster import, per row.
    ROW_NAME_MISSING = "ROW_NAME_MISSING", "Row: name missing"
    ROW_NAME_INVALID = "ROW_NAME_INVALID", "Row: name invalid"
    ROW_ALREADY_ENROLLED = "ROW_ALREADY_ENROLLED", "Row: already enrolled"
    ROW_NAME_CLASH = "ROW_NAME_CLASH", "Row: name clash"
    ROW_STAFF_EMAIL = "ROW_STAFF_EMAIL", "Row: email can't be added as a student"
    ROW_OTHER_SCHOOL = "ROW_OTHER_SCHOOL", "Row: account in another school"
    ROW_NAME_MISMATCH = (
        "ROW_NAME_MISMATCH",
        "Row: email belongs to a differently named student",
    )
    ROW_ACCOUNT_DISABLED = "ROW_ACCOUNT_DISABLED", "Row: account disabled"
    ROW_EMAIL_INVALID = "ROW_EMAIL_INVALID", "Row: email invalid"
    ROW_DUPLICATE = "ROW_DUPLICATE", "Row: repeats an earlier row"
    ROW_FAILED = "ROW_FAILED", "Row: failed"
    # E1: licence teacher management, whole request.
    TEACHER_LIST_EMPTY = "TEACHER_LIST_EMPTY", "No teachers given"
    LICENCE_INACTIVE = "LICENCE_INACTIVE", "License inactive"
    LICENCE_SEATS_EXCEEDED = "LICENCE_SEATS_EXCEEDED", "License seats exceeded"
    # E2: licence teacher management, per teacher.
    TEACHER_EMAIL_NOT_BUSINESS = (
        "TEACHER_EMAIL_NOT_BUSINESS",
        "Teacher: not a school or work email",
    )
    TEACHER_EMAIL_OTHER_ROLE = (
        "TEACHER_EMAIL_OTHER_ROLE",
        "Teacher: email can't be added as a teacher",
    )
    # H-85: neutral in name and label. A school admin reads reason codes.
    TEACHER_CANNOT_JOIN_YET = "TEACHER_CANNOT_JOIN_YET", "Teacher: can't join yet"
    TEACHER_IN_OTHER_SCHOOL = "TEACHER_IN_OTHER_SCHOOL", "Teacher: in another school"
    TEACHER_ALREADY_ON_LICENCE = (
        "TEACHER_ALREADY_ON_LICENCE",
        "Teacher: already on the license",
    )
    TEACHER_NOT_ON_LICENCE = "TEACHER_NOT_ON_LICENCE", "Teacher: not on the license"
    TEACHER_ADD_FAILED = "TEACHER_ADD_FAILED", "Teacher: add failed"
    TEACHER_REMOVE_FAILED = "TEACHER_REMOVE_FAILED", "Teacher: remove failed"
    # F: publishing grades.
    SUBMISSION_NOT_GRADED = "SUBMISSION_NOT_GRADED", "Submission not graded"
    # Owner 2026-12-02 (Q3 = A2): an assignment with no questions yet.
    ASSIGNMENT_NOT_PROCESSED = "ASSIGNMENT_NOT_PROCESSED", "Assignment not processed"
    # Owner 2026-12-03: typed assignments (bug 2 and "proper format").
    ASSIGNMENT_ALREADY_EXISTS = "ASSIGNMENT_ALREADY_EXISTS", "Assignment already exists"
    # Owner 2026-12-13: the same typed create is still being processed.
    ASSIGNMENT_STILL_PROCESSING = (
        "ASSIGNMENT_STILL_PROCESSING",
        "Assignment still processing",
    )
    ASSIGNMENT_EXTRACTION_FAILED = (
        "ASSIGNMENT_EXTRACTION_FAILED",
        "Assignment extraction failed",
    )
    # Owner 2026-12-12: AI generation gave no usable assignment.
    ASSIGNMENT_GENERATION_FAILED = (
        "ASSIGNMENT_GENERATION_FAILED",
        "Assignment generation failed",
    )
    # Owner 2026-12-13: every try of a dashboard assistant question failed.
    ASSISTANT_ANSWER_FAILED = "ASSISTANT_ANSWER_FAILED", "Assistant answer failed"
    REGRADE_AWAITING_APPROVAL = (
        "REGRADE_AWAITING_APPROVAL",
        "Re-grade waiting for approval",
    )
    # Epic I-2: discard-held-result with nothing held. Wording approved by
    # the owner (2026-12-23).
    NO_HELD_REGRADE = "NO_HELD_REGRADE", "No re-grade waiting for approval"
    # Epic I-2 push 2: a strictness value that is not one of the three
    # levels. Wording approved by the owner (W1, 2026-12-27).
    INVALID_STRICTNESS = "INVALID_STRICTNESS", "Invalid strictness level"
    # Owner 4B (2026-12-03): update-grade's own refusals. Labels owner-approved (2026-12-03).
    GRADE_EDIT_INVALID = "GRADE_EDIT_INVALID", "Grade edit invalid"
    GRADE_EDIT_NEEDS_REGRADE = (
        "GRADE_EDIT_NEEDS_REGRADE",
        "Grade edit needs a re-grade",
    )

    # Sign-in and session outcomes (audit-only; FR-A-01, Epic A S1).
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED", "Account locked"
    ACCOUNT_DEACTIVATED = "ACCOUNT_DEACTIVATED", "Account deactivated"
    # H-34: a sign-in refused because a super admin locked the account.
    ACCOUNT_LOCKED_BY_ADMIN = "ACCOUNT_LOCKED_BY_ADMIN", "Account locked by an admin"
    WRONG_PASSWORD = "WRONG_PASSWORD", "Wrong password"  # pragma: allowlist secret
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS", "Invalid credentials"
    INVALID_CODE = "INVALID_CODE", "Invalid code"
    CODE_EXPIRED = "CODE_EXPIRED", "Code expired"
    CODE_MISSING = "CODE_MISSING", "Code missing"
    CODE_NOT_REQUESTED = "CODE_NOT_REQUESTED", "Code not requested"
    RESET_LOCKED = "RESET_LOCKED", "Password reset locked"
    # /auth/verify refused while the address is locked (beta H-53, merged
    # into Epic A: one DENIED event per locked attempt).
    VERIFY_LOCKED = "VERIFY_LOCKED", "Email verification locked"
    REFRESH_TOKEN_MISSING = "REFRESH_TOKEN_MISSING", "Refresh token missing"
    REFRESH_TOKEN_INVALID = "REFRESH_TOKEN_INVALID", "Refresh token invalid"
    SESSION_REVOKE_FAILED = "SESSION_REVOKE_FAILED", "Session revoke failed"
    GOOGLE_SIGN_IN_REFUSED = "GOOGLE_SIGN_IN_REFUSED", "Google sign-in refused"
    GOOGLE_CODE_MISSING = "GOOGLE_CODE_MISSING", "Google code missing"
    GOOGLE_EXCHANGE_FAILED = "GOOGLE_EXCHANGE_FAILED", "Google code exchange failed"
    GOOGLE_TOKEN_INVALID = "GOOGLE_TOKEN_INVALID", "Google token invalid"
    GOOGLE_EMAIL_UNVERIFIED = "GOOGLE_EMAIL_UNVERIFIED", "Google email unverified"
    # A malformed body on an anonymous door (Epic A S2, task/epic-a-s2:
    # audit.request_audit.INVALID_REQUEST). Listed ahead of S2 landing so
    # the emitter does not reject it.
    INVALID_REQUEST = "INVALID_REQUEST", "Invalid request"
    # An anonymous, non-excluded write that crashed (5xx) - one FAILURE, so a
    # crash never leaves zero trace (Epic A S2, the SM's ruling on v2's N1).
    SERVER_ERROR = "SERVER_ERROR", "Server error"
    # The summary written in place of capped failed sign-ins (Epic A S1b).
    FAILED_AUTH_CAPPED = "FAILED_AUTH_CAPPED", "Failed sign-ins capped"
    # A grading run refused because its course is no longer reachable by the
    # teacher it would run as (H-38 tasks N3; SM ruling, 2026-10-02).
    # Audit-only: the refusal itself stays uncoded, and a client is told only
    # "This course wasn't found."
    COURSE_NOT_REACHABLE = "COURSE_NOT_REACHABLE", "Course not reachable"
    # Epic C1 tags (plan 11 D6; owner-approved wording in reason_codes.py).
    TAG_NAME_TAKEN = "TAG_NAME_TAKEN", "Tag name taken"
    TAG_CHANGED_SINCE_CHECK = "TAG_CHANGED_SINCE_CHECK", "Tag changed since check"
    # C3 lesson tags (W1, W2 owner-approved 2026-12-03).
    LESSON_IN_USE = "LESSON_IN_USE", "Lesson in use as a Lesson tag"
    LESSON_TAG_RENAME_NOT_ALLOWED = (
        "LESSON_TAG_RENAME_NOT_ALLOWED",
        "Lesson tag rename refused",
    )
    # NFR-CMP-04 erasure refusals (owner-approved labels, 2026-11-08).
    STUDENT_ERASE_NOT_ONLY_A_STUDENT = (
        "STUDENT_ERASE_NOT_ONLY_A_STUDENT",
        "Erase refused: not only a student",
    )
    STUDENT_ERASE_WALLET_NOT_EMPTY = (
        "STUDENT_ERASE_WALLET_NOT_EMPTY",
        "Erase refused: credit wallet",
    )
    STUDENT_ERASE_BILLING_RECORDS = (
        "STUDENT_ERASE_BILLING_RECORDS",
        "Erase refused: billing records",
    )
    TAG_NAME_MISSING = "TAG_NAME_MISSING", "Tag name missing"
    TAG_NAME_TOO_LONG = "TAG_NAME_TOO_LONG", "Tag name too long"
    TOO_MANY_TAGS = "TOO_MANY_TAGS", "Too many tags"
    # Epic F1: departments.
    DEPARTMENT_NAME_TAKEN = "DEPARTMENT_NAME_TAKEN", "Department name taken"
    DEPARTMENT_NAME_INVALID = "DEPARTMENT_NAME_INVALID", "Department name invalid"
    DEPARTMENT_ALREADY_MEMBER = "DEPARTMENT_ALREADY_MEMBER", "Already in department"
    DEPARTMENT_CONTENT_CHOICE_REQUIRED = (
        "DEPARTMENT_CONTENT_CHOICE_REQUIRED",
        "Department delete needs a choice",
    )
    DEPARTMENT_REASSIGN_TARGET_INVALID = (
        "DEPARTMENT_REASSIGN_TARGET_INVALID",
        "Department move target invalid",
    )
    DEPARTMENT_TOO_MANY_TEACHERS = (
        "DEPARTMENT_TOO_MANY_TEACHERS",
        "Too many teachers in department",
    )
    DEPARTMENT_BATCH_TOO_LARGE = (
        "DEPARTMENT_BATCH_TOO_LARGE",
        "Too many teachers in one add",
    )
    # D/F2: a member with editing off (F1 W10), department tags and merge.
    DEPARTMENT_EDIT_RESTRICTED = (
        "DEPARTMENT_EDIT_RESTRICTED",
        "Department editing turned off",
    )
    DEPARTMENT_TAG_NAME_TAKEN = (
        "DEPARTMENT_TAG_NAME_TAKEN",
        "Department tag name taken",
    )
    TAG_MERGE_SAME = "TAG_MERGE_SAME", "Tag merge: same tag"
    TAG_MERGE_TYPE_MISMATCH = "TAG_MERGE_TYPE_MISMATCH", "Tag merge: types differ"
    # D/F2 S1: the lesson core (Q9 A, Q18).
    # Epic E3: editing the AI feedback (PLAN §4.6).
    FEEDBACK_NOT_READY = "FEEDBACK_NOT_READY", "Feedback not ready to edit"
    FEEDBACK_BEING_REWRITTEN = (
        "FEEDBACK_BEING_REWRITTEN",
        "Feedback edit while new feedback is written",
    )
    FEEDBACK_VERSION_REQUIRED = (
        "FEEDBACK_VERSION_REQUIRED",
        "Feedback edit without a version",
    )
    FEEDBACK_EDIT_CONFLICT = (
        "FEEDBACK_EDIT_CONFLICT",
        "Feedback edited from an old version",
    )
    FEEDBACK_SECTION_NOT_EDITABLE = (
        "FEEDBACK_SECTION_NOT_EDITABLE",
        "Feedback section not editable",
    )
    FEEDBACK_EDIT_TOO_LONG = "FEEDBACK_EDIT_TOO_LONG", "Feedback edit too long"
    FEEDBACK_HAS_EDITS = "FEEDBACK_HAS_EDITS", "Refresh of edited feedback"
    LESSON_EDIT_CONFLICT = "LESSON_EDIT_CONFLICT", "Lesson saved from an old version"
    LESSON_VERSION_REQUIRED = (
        "LESSON_VERSION_REQUIRED",
        "Lesson save without a version",
    )
    LESSON_LIMIT_REACHED = "LESSON_LIMIT_REACHED", "Lesson limit reached"
    LESSON_TOO_LARGE = "LESSON_TOO_LARGE", "Lesson too long"
    LESSON_TOO_MANY_TAGS = "LESSON_TOO_MANY_TAGS", "Too many tags on a lesson"
    LESSON_DELETE_NOT_ALLOWED = (
        "LESSON_DELETE_NOT_ALLOWED",
        "Department lesson delete by someone who did not add it",
    )
    # D/F2 S7: the shared library (Q11 B, Q12 A, Q18).
    LIBRARY_EDIT_CONFLICT = (
        "LIBRARY_EDIT_CONFLICT",
        "Library assignment saved from an old version",
    )
    LIBRARY_VERSION_REQUIRED = (
        "LIBRARY_VERSION_REQUIRED",
        "Library assignment save without a version",
    )
    LIBRARY_DELETE_NOT_ALLOWED = (
        "LIBRARY_DELETE_NOT_ALLOWED",
        "Library assignment removal not allowed",
    )
    LIBRARY_ADMIN_MAY_NOT_ADD = (
        "LIBRARY_ADMIN_MAY_NOT_ADD",
        "School admin may not add to the library",
    )
    LIBRARY_ADMIN_MAY_NOT_EDIT = (
        "LIBRARY_ADMIN_MAY_NOT_EDIT",
        "School admin may not edit the library",
    )
    LIBRARY_LIMIT_REACHED = "LIBRARY_LIMIT_REACHED", "Library limit reached"
    ASSIGNMENT_NOT_READY_TO_COPY = (
        "ASSIGNMENT_NOT_READY_TO_COPY",
        "Assignment not ready to copy into the library",
    )
    # Upload quote (plan rev 3 section 3): what an upload will cost, asked
    # before anything is processed. Wording approved by the owner, 2026-11-20
    # (docs/evidence/upload-quotes/WORDING.md).
    QUOTE_NOT_READY = "QUOTE_NOT_READY", "Quote: cost not worked out yet"
    QUOTE_EXPIRED = "QUOTE_EXPIRED", "Quote: expired"
    QUOTE_CLOSED = "QUOTE_CLOSED", "Quote: already started or cancelled"
    QUOTE_STORAGE_FULL = "QUOTE_STORAGE_FULL", "Quote: no room to hold more files"
    QUOTE_TOO_MANY_OPEN = "QUOTE_TOO_MANY_OPEN", "Quote: too many open"
    QUOTE_FILE_NOT_KEPT = "QUOTE_FILE_NOT_KEPT", "Quote: a file could not be kept"


# The ten FR-A-06 conditions, as QA-ERR-02 lists them.
FR_A_06_CODES = frozenset(
    {
        ReasonCode.MISSING_STUDENT_NAME,
        ReasonCode.STUDENT_NOT_ON_ROSTER,
        ReasonCode.FILE_UNREADABLE,
        ReasonCode.FILE_TYPE_UNSUPPORTED,
        ReasonCode.FILE_TOO_LARGE,
        ReasonCode.SUBMISSION_EMPTY,
        ReasonCode.RUBRIC_MISSING,
        ReasonCode.DUPLICATE_SUBMISSION,
        ReasonCode.PROVIDER_FAILURE,
        ReasonCode.INSUFFICIENT_CREDITS_MID_BATCH,
    }
)
