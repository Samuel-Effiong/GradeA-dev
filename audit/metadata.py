"""What may be written into an audit event's `metadata`, `before` and `after`.

FR-A-04 / NFR-CMP-02: no student name, email or answer text in any log. The
data model requires that be "enforced by the emitter's allow-list, not by
convention", so this module is that allow-list.

Only these keys, only identifiers, counters, codes and short labels as values.
No nesting (one exception: a key in NUMBER_MAP_KEYS holds a flat map of
short labels to numbers), no long strings, nothing shaped like an email
address. To record a new kind of fact, add its key HERE, in a reviewed
change: the allow-list is the review point. `tests_metadata.py` refuses any key that names a person or their
work (name, email, answer, text, title ...).

`ALLOWED_KEYS` is the full pool a key must belong to before it is even
considered - `sanitise()` checks a value against it and against the generic
shape rules (size, nesting, email-shaped strings) below, independent of which
action produced it. `METADATA_ALLOWLIST` (bottom of this file) is a second,
narrower gate: per FR-A-02 / 03a_data_model.md 2.1, `metadata` is scoped to
"the emitter's allow-list" PER ACTION, not just any key from the shared pool -
a key that is fine for one action (e.g. `credits` on a credit transaction) is
not automatically fine on an unrelated one. `emitter.py` applies both: a key
must be in `ALLOWED_KEYS` (this file's shape/PII rules) AND in the calling
action's own `METADATA_ALLOWLIST` entry.
"""

import json
import math
import re
from collections.abc import Mapping

from .enums import AuditAction

ALLOWED_KEYS = frozenset(
    {
        # how many
        "item_count",
        # C3: links removed with a lesson's LESSON tags; tags a copy dropped
        "tag_links_removed",
        "lesson_tags_dropped",
        # Library entry tags (2026-12-18): how many tags a save or an add set
        "tag_count",
        # A course's subject added by the app, not by the teacher (true)
        "automatic",
        "succeeded_count",
        "failed_count",
        "skipped_count",
        "file_count",
        "page_count",
        "attempt",
        "count",
        # Epic E3: edits saved and reverted in one save, and the words
        # they were made on ("released" or "held").
        "reverted_count",
        "wording",
        # how big / how long
        "file_size_bytes",
        "duration_ms",
        # credits
        "credits",
        "credits_estimated",
        "credits_actual",
        "ledger_type",
        # S3: the retention sweeps' own record (counts only)
        "deleted_general",
        "deleted_student_record",
        # Epic B1a (plan 08 §4): the FINANCIAL class's sweep count
        "deleted_financial",
        # Upload quote: the quote's id and why it ended (a fixed word:
        # cancelled or expired), never a file name.
        "quote_id",
        "reason",
        # Epic B1a credit holds: the job's type, the task row it held for
        # (an id), and what a settlement returned.
        "job_type",
        "item_id",
        "credits_released",
        "scrubbed",
        # D1: "held" or "restored", a removed teacher's overage.
        "overage_hold",
        # identifiers of the things involved (ids, never names)
        "ledger_id",
        "bucket_id",
        "batch_id",
        "job_id",
        "task_id",
        "assignment_id",
        "course_id",
        "lesson_id",
        "tag_id",
        # Epic C1: a tag's type (a label, never its name), the links a tag
        # delete removed, and an assignment's tag ids before and after a set.
        "tag_type",
        "affected_count",
        "tag_ids",
        "session_id",
        # H-278: the scope's active session before the change
        "previous_active_session_id",
        "submission_id",
        "student_id",
        # NFR-CMP-04: how much of a student's data an export covered
        # ("all", "school" or "courses"), never whose
        "scope",
        # short labels and versions
        "http_status",
        "auth_method",
        "lock_triggered",
        # S1b failed-auth summaries (counts and settings, never identities)
        "cap",
        "suppressed_so_far",
        "limit",
        "window_seconds",
        "model",
        "prompt_version",
        "grading_config_version",
        "strictness",
        # BE-I-04 slice C (GRADING_COMPLETED only; see METADATA_ALLOWLIST)
        "models_served",
        "models_reused",
        "models_second_opinion",
        "fresh_backup_used",
        # H-279: an AI re-grade of a released grade, held for the teacher
        # (GRADING_COMPLETED only).
        "held_for_approval",
        "feature",
        "task_type",
        "file_type",
        "source",
        "changed_fields",
        # H-69: the management command that wrote the event. Set by the
        # emitter from `audit.context.command_actor`, never by a call site:
        # it is in no action's METADATA_ALLOWLIST entry.
        "command",
        # S1 generic event: the URL name and HTTP method, never the path or body
        "route",
        "method",
        # S4 before/after values: ids, statuses, flags, numbers and times of
        # the tracked fields only (BEFORE_AFTER_ALLOWLIST below narrows them
        # per action). Never a name, an email or any text a person wrote.
        "score",
        "score_percentage",
        "max_points",
        "graded_at",
        "is_published",
        "needs_review",
        # Owner 2026-12-02 (Q4 = B): a teacher's per-question edit, on
        # GRADE_CHANGE only. The one key whose value is an object: question
        # number -> score, flat, numbers only (NUMBER_MAP_KEYS below).
        "question_scores",
        "enrollment_status",
        "user_type",
        "is_active",
        "is_staff",
        "is_superuser",
        "school_id",
        "plan_id",
        "is_trial",
        "stripe_status",
        "billing_cycle_end",
        "cancelled_at",
        "auto_renew",
        "max_seats",
        "license_id",
        # The status of a licence's Stripe-change intent (H-28), on the
        # events for an escalation and for a manual close. A status, never
        # the free-text reason or note.
        "intent_status",
        # Epic B1b-4: BillingSettings' editable fields, numbers only, on the
        # `billing_settings --set` STATE_CHANGE before/after.
        "cold_start_cost_factor",
        "unstarted_backstop_hours",
        "hold_sweep_margin_minutes",
        # Epic B1c: a credit request's size (how many blocks) and how it was
        # answered (approve, decline or withdraw).
        "blocks",
        "decision",
        # Epic E2: a recomputed stored final grade, a course's category ids
        # and weights (never names), and a category template's id, owner
        # type and what happened to it.
        "final_grade",
        "category_ids",
        "weight_percents",
        "template_id",
        "owner_type",
        "change",
        # On a credit request's "granted" event `blocks` is what the teacher
        # was given; this keeps what they asked for (beta, 2026-11-30).
        "requested_blocks",
        # H-273: reason label derived from exception class or status code
        "reason_label",
        # H-273: failing field names on ValidationError (names only, never messages)
        "fields",
        # H-273: true when the fields list was truncated at 20 entries
        "fields_truncated",
        # H-34: what an unlock cleared (two flags and a count)
        "had_admin_lock",
        "had_login_lock",
        "cleared_failed_attempts",
        # Epic F1: departments. Ids, counts and a switch only, never names.
        "member_count",
        "member_ids",
        "member_ids_truncated",
        "delete_choice",
        "target_department_id",
        "teacher_id",
        "can_edit",
        # D/F2: the tag a merge kept (an id).
        "kept_tag_id",
        # D/F2 S1: a lesson's version and the lesson it was copied from.
        "version",
        "source_lesson_id",
        # D/F2 S9: the version number a restore took (a number).
        "restored_from",
        # D/F2 S7: which way a library copy went (a fixed word: IN or OUT).
        "direction",
    }
)

MAX_KEYS = 20
MAX_STRING = 128
MAX_LIST_ITEMS = 50
MAX_ITEM_STRING = 64
MAX_BYTES = 4096
MAX_MAP_LABEL = 32

# Keys whose value is a flat object of short labels -> numbers (no text, no
# nesting), at most MAX_LIST_ITEMS entries. Every other key stays scalar or
# a short list.
NUMBER_MAP_KEYS = frozenset({"question_scores"})

_SAFE_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")
_EMAIL_SHAPED = re.compile(r"\S+@\S+")


def _report_key(key) -> str:
    """A key name that is safe to write to an operational log. A key is chosen
    by the calling code, so a careless caller can make it a person's name."""
    if isinstance(key, str) and _SAFE_KEY.fullmatch(key):
        return key
    return "<invalid-key>"


def _scalar_problem(value, limit):
    """Why `value` may not be stored as a scalar, or None if it may."""
    if value is None or isinstance(value, (bool, int)):
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else "not a finite number"
    if isinstance(value, str):
        if len(value) > limit:
            return "string too long"
        if "\x00" in value:
            return "string contains a NUL byte"
        if _EMAIL_SHAPED.search(value):
            return "looks like an email address"
        return None
    return "value is not a scalar or short list"


def _value_problem(value):
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_LIST_ITEMS:
            return "list too long"
        for item in value:
            problem = _scalar_problem(item, MAX_ITEM_STRING)
            if problem:
                return problem
        return None
    return _scalar_problem(value, MAX_STRING)


def _number_map_problem(value):
    """Why `value` may not be stored as a label -> number map, or None."""
    if not isinstance(value, Mapping):
        return "not a map of numbers"
    if len(value) > MAX_LIST_ITEMS:
        return "map too long"
    for label, number in value.items():
        if not isinstance(label, str) or not label:
            return "map label is not a string"
        problem = _scalar_problem(label, MAX_MAP_LABEL)
        if problem:
            return f"map label: {problem}"
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return "map value is not a number"
        if isinstance(number, float) and not math.isfinite(number):
            return "map value is not a finite number"
    return None


def sanitise(value):
    """Return `(clean, problems)`.

    `clean` holds only what is allowed; `problems` is a list of
    `(key, reason)` for everything that was dropped, with key names made safe
    to log. The input is never modified. Anything wrong with the whole object
    empties it: a partial write of an over-size or malformed object would
    record something nobody reviewed.
    """
    if value is None:
        return {}, []
    if not isinstance(value, Mapping):
        return {}, [("*", "not an object")]
    if len(value) > MAX_KEYS:
        return {}, [("*", "too many keys")]

    clean: dict[str, object] = {}
    problems: list[tuple[str, str]] = []
    for key, item in value.items():
        if not isinstance(key, str) or key not in ALLOWED_KEYS:
            problems.append((_report_key(key), "not on the allow-list"))
            continue
        if key in NUMBER_MAP_KEYS:
            problem = _number_map_problem(item)
            if problem:
                problems.append((key, problem))
                continue
            clean[key] = dict(item)
            continue
        problem = _value_problem(item)
        if problem:
            problems.append((key, problem))
            continue
        clean[key] = list(item) if isinstance(item, tuple) else item

    if len(json.dumps(clean, separators=(",", ":")).encode("utf-8")) > MAX_BYTES:
        return {}, [("*", "too large")]
    return clean, problems


# ---------------------------------------------------------------------------
# Per-action metadata allow-list (03a_data_model.md 2.1: "bounded, PII-free
# context, enforced by the emitter's allow-list"). Every key here must also be
# in ALLOWED_KEYS above - `tests_metadata.py` checks that, so a key cannot be
# opened up for one action without first passing the generic shape/PII rules.
#
# An action absent from this dict, or mapped to an empty set, accepts no
# metadata at all - the safe default for an action with no call site yet
# (Lesson/Tag/Department/Library, Epics C/D/F). Widen an entry only when the
# call site that needs the extra key is actually being built, in the same
# reviewed change - not ahead of time "in case it's useful".
# S1b: the summary written in place of capped failed sign-ins.
_FAILED_AUTH_SUMMARY_KEYS = frozenset(
    {"cap", "suppressed_so_far", "limit", "window_seconds"}
)

METADATA_ALLOWLIST = {
    # lock_triggered: the password-reset guess that spent the budget and set
    # the lock (L2), recorded as the failure it was plus this flag.
    AuditAction.AUTH_LOGIN: frozenset(
        {
            "auth_method",
            "http_status",
            "lock_triggered",
            "reason_label",
            "fields",
            "fields_truncated",
        }
        | _FAILED_AUTH_SUMMARY_KEYS
    ),
    AuditAction.AUTH_LOGOUT: frozenset(),
    AuditAction.GRADING_REQUESTED: frozenset(
        {"assignment_id", "submission_id", "task_id", "task_type"}
    ),
    AuditAction.GRADING_COMPLETED: frozenset(
        {
            "assignment_id",
            "submission_id",
            "task_id",
            "duration_ms",
            "model",
            "prompt_version",
            "grading_config_version",
            "strictness",
            # BE-I-04 slice C. Three lists for a person to read (each name
            # cut to an item's length), and ONE word for the fresh calls,
            # classified on the exact names, which the backup measurement
            # reads: yes, no, unknown, no_fresh_call.
            "models_served",
            "models_reused",
            "models_second_opinion",
            "fresh_backup_used",
            "held_for_approval",
        }
    ),
    AuditAction.GRADING_FAILED: frozenset(
        {
            "assignment_id",
            "submission_id",
            "task_id",
            "attempt",
            "model",
            "prompt_version",
            "feature",
            "http_status",
        }
    ),
    AuditAction.ASSIGNMENT_CREATE: frozenset({"course_id", "session_id"}),
    AuditAction.ASSIGNMENT_UPDATE: frozenset({"course_id", "changed_fields"}),
    AuditAction.ASSIGNMENT_DELETE: frozenset({"course_id"}),
    # Epic E2: assignment_id is the SOURCE (the target is the copy).
    AuditAction.ASSIGNMENT_COPY: frozenset(
        {
            "course_id",
            "session_id",
            "source",
            "item_count",
            "assignment_id",
            "lesson_tags_dropped",
        }
    ),
    AuditAction.LESSON_CREATE: frozenset({"source", "version"}),
    AuditAction.LESSON_UPDATE: frozenset({"version", "fields", "restored_from"}),
    AuditAction.LESSON_DELETE: frozenset({"version", "tag_links_removed"}),
    AuditAction.LESSON_COPY: frozenset({"source_lesson_id"}),
    # Epic C1: ids, counts and the type label only. A tag's name is text a
    # teacher wrote, so neither a create nor a rename records it.
    AuditAction.TAG_CREATE: frozenset({"tag_type", "lesson_id"}),
    AuditAction.TAG_RENAME: frozenset({"tag_type"}),
    AuditAction.TAG_DELETE: frozenset({"tag_type", "affected_count"}),
    AuditAction.TAG_MERGE: frozenset({"tag_type", "affected_count", "kept_tag_id"}),
    # `automatic` (owner 2026-12-13): true when the app added the course's
    # subject to a new assignment, not the teacher by hand.
    AuditAction.ASSIGNMENT_TAGS_SET: frozenset({"course_id", "automatic"}),
    AuditAction.ROSTER_CHANGE: frozenset(
        {
            "course_id",
            "item_count",
            "succeeded_count",
            "failed_count",
            "student_id",
            # S4 history: which tracked fields changed, and how (save, bulk,
            # delete).
            "changed_fields",
            "source",
        }
    ),
    AuditAction.SUBMISSION_UPLOAD: frozenset(
        {"assignment_id", "file_type", "file_size_bytes", "file_count", "quote_id"}
    ),
    AuditAction.UPLOAD_QUOTE_ENDED: frozenset({"quote_id", "reason", "file_count"}),
    AuditAction.CREDIT_TRANSACTION: frozenset(
        {
            "credits",
            "credits_estimated",
            "credits_actual",
            "ledger_type",
            "ledger_id",
            # D1: a removed teacher's overage held / restored (no ledger row).
            "bucket_id",
            "overage_hold",
        }
    ),
    AuditAction.CREDIT_HOLD_RESERVED: frozenset({"credits", "job_type", "item_id"}),
    AuditAction.CREDIT_HOLD_SETTLED: frozenset(
        {"credits", "credits_actual", "credits_released", "job_type", "item_id"}
    ),
    AuditAction.CREDIT_HOLD_RELEASED: frozenset(
        {"credits", "job_type", "item_id", "reason_label"}
    ),
    AuditAction.CREDIT_HOLD_SWEPT: frozenset(
        {"credits", "job_type", "item_id", "reason_label"}
    ),
    AuditAction.CREDIT_REQUEST_CREATE: frozenset({"blocks", "license_id"}),
    AuditAction.CREDIT_REQUEST_DECIDE: frozenset(
        {"blocks", "requested_blocks", "license_id", "decision", "reason_label"}
    ),
    AuditAction.DEPARTMENT_CREATE: frozenset(),
    AuditAction.DEPARTMENT_UPDATE: frozenset({"changed_fields"}),
    # Epic F1: one event for the whole delete (FR-A-01); member_ids is capped
    # at 50 by the caller and member_ids_truncated says so.
    AuditAction.DEPARTMENT_DELETE: frozenset(
        {
            "member_count",
            "member_ids",
            "member_ids_truncated",
            "item_count",
            "delete_choice",
            "target_department_id",
            "tag_links_removed",
        }
    ),
    AuditAction.DEPARTMENT_MEMBER_ADD: frozenset({"teacher_id", "source"}),
    AuditAction.DEPARTMENT_MEMBER_REMOVE: frozenset({"teacher_id", "source"}),
    # D/F2 S7: ids, the version and changed field names; never a title or text.
    AuditAction.LIBRARY_ADD: frozenset(
        {"assignment_id", "version", "lesson_tags_dropped", "tag_count"}
    ),
    AuditAction.LIBRARY_EDIT: frozenset({"version", "fields", "tag_count"}),
    AuditAction.LIBRARY_COPY: frozenset(
        {"direction", "assignment_id", "course_id", "lesson_tags_dropped"}
    ),
    AuditAction.LIBRARY_DELETE: frozenset({"version"}),
    # H-194: plus the summary keys, for the summary an anonymous admin-route
    # flood leaves when the global cap suppresses its refusals.
    AuditAction.ADMIN_ACTION: frozenset(
        {
            "source",
            "method",
            "http_status",
            "route",
            "reason_label",
            "fields",
            "fields_truncated",
        }
        | _FAILED_AUTH_SUMMARY_KEYS
    ),
    # NFR-CMP-04: a student's data erased (students/data_erase.py).
    AuditAction.STUDENT_DATA_ERASE: frozenset({"scope", "item_count"}),
    # NFR-CMP-04: a student's data export (students/data_export.py).
    AuditAction.DATA_EXPORT: frozenset(
        {"file_count", "file_size_bytes", "item_count", "scope"}
    ),
    AuditAction.PERMISSION_CHANGE: frozenset({"changed_fields", "source"}),
    # H-34: who and whom are the actor and target; a lock carries nothing
    # more, an unlock says what it cleared.
    AuditAction.ACCOUNT_LOCK: frozenset(),
    AuditAction.ACCOUNT_UNLOCK: frozenset(
        {"had_admin_lock", "had_login_lock", "cleared_failed_attempts"}
    ),
    # Owner 2026-11-18: a dismissed batch item; the item's code is the
    # event's own reason_code column.
    AuditAction.BATCH_ITEM_DISMISSED: frozenset({"session_id", "item_id", "task_type"}),
    # Plus S1b's summary keys: a capped anonymous crash (SERVER_ERROR) is
    # summarised under its own action.
    AuditAction.STATE_CHANGE: frozenset(
        {"route", "method", "http_status", "reason_label", "fields", "fields_truncated"}
        | _FAILED_AUTH_SUMMARY_KEYS
    ),
    AuditAction.ACCOUNT_REGISTER: frozenset(
        {
            "auth_method",
            "http_status",
            "reason_label",
            "fields",
            "fields_truncated",
        }
        | _FAILED_AUTH_SUMMARY_KEYS
    ),
    AuditAction.AUDIT_RETENTION_SWEEP: frozenset(
        {"deleted_general", "deleted_student_record", "deleted_financial", "scrubbed"}
    ),
    AuditAction.GRADE_CHANGE: frozenset(
        {"assignment_id", "student_id", "changed_fields", "source", "course_id"}
    ),
    # Epic E3: ids, section names (changed_fields), counts and why, never
    # the text of an edit.
    AuditAction.FEEDBACK_EDIT: frozenset(
        {"assignment_id", "changed_fields", "count", "reverted_count", "wording"}
    ),
    AuditAction.FEEDBACK_REVERT: frozenset(
        {"assignment_id", "changed_fields", "count", "wording"}
    ),
    AuditAction.FEEDBACK_EDITS_REPLACED: frozenset(
        {"assignment_id", "count", "reason", "wording"}
    ),
    # Epic E2 (A1-A4): ids and counts only; category and template names
    # never reach the trail.
    AuditAction.GRADE_CATEGORIES_CHANGE: frozenset({"course_id", "item_count"}),
    AuditAction.CATEGORY_TEMPLATE_CHANGE: frozenset(
        {"template_id", "owner_type", "item_count", "change"}
    ),
    AuditAction.WORK_EXCUSED: frozenset({"assignment_id", "student_id", "course_id"}),
    AuditAction.EXCUSE_REMOVED: frozenset({"assignment_id", "student_id", "course_id"}),
    # license_id: the licence an escalated or manually closed Stripe-change
    # intent belongs to (the event's target is the intent).
    AuditAction.SUBSCRIPTION_CHANGE: frozenset(
        {"changed_fields", "source", "license_id"}
    ),
    AuditAction.SESSION_ACTIVE_CHANGE: frozenset(
        {"changed_fields", "is_active", "previous_active_session_id", "source"}
    ),
}


# ---------------------------------------------------------------------------
# Per-action allow-list for `before` / `after` (Epic A S4, plan 08 §5). An
# action absent here carries no before/after at all. `audit.history` builds its
# registry of tracked fields FROM this dict, so a field cannot be tracked
# without being listed here: this is the review point for what a change
# record may show. IDs, statuses, flags, numbers and times only - never
# answer text, feedback, names or emails (FR-A-04).
_GRADE_FIELDS = frozenset(
    {
        "score",
        "score_percentage",
        "max_points",
        "graded_at",
        "is_published",
        "needs_review",
    }
)

BEFORE_AFTER_ALLOWLIST = {
    # Epic B1b-4: `manage.py billing_settings --set` records the one field it
    # changed, old and new (08b §1.3 item 5). Exactly BillingSettings'
    # editable fields; numbers only.
    AuditAction.STATE_CHANGE: frozenset(
        {
            "cold_start_cost_factor",
            "unstarted_backstop_hours",
            "hold_sweep_margin_minutes",
        }
    ),
    # Epic E2: a recomputed final grade (classrooms.grade_categories
    # .recalculate_course) records its stored value before and after.
    # Plus a teacher's per-question edit (owner 2026-12-02, Q4 = B): the
    # changed questions only, number -> score (`history.add_change`).
    AuditAction.GRADE_CHANGE: _GRADE_FIELDS | {"final_grade", "question_scores"},
    # Epic E2 (A1): a course's category ids and weights, in order.
    AuditAction.GRADE_CATEGORIES_CHANGE: frozenset({"category_ids", "weight_percents"}),
    # AI grading's own before/after (SM note 2): the same grade fields, on
    # the one GRADING_COMPLETED event, with no GRADE_CHANGE beside it. Not
    # question_scores: a grading run writes every question at once, and its
    # result is the record of them; only a teacher changes them one by one.
    AuditAction.GRADING_COMPLETED: _GRADE_FIELDS,
    AuditAction.ROSTER_CHANGE: frozenset({"enrollment_status", "course_id"}),
    # Epic C1: the tag ids before and after (at most 50, the per-assignment
    # cap, which is also MAX_LIST_ITEMS).
    AuditAction.ASSIGNMENT_TAGS_SET: frozenset({"tag_ids"}),
    # Not token_epoch (SM note 1): logout, password change and reset have
    # their own events, and it would add a second event to each of them.
    AuditAction.PERMISSION_CHANGE: frozenset(
        {
            "user_type",
            "is_active",
            "is_staff",
            "is_superuser",
            "school_id",
            # Epic F1: a department member's edit switch.
            "can_edit",
        }
    ),
    AuditAction.SUBSCRIPTION_CHANGE: frozenset(
        {
            "plan_id",
            "is_active",
            "is_trial",
            "stripe_status",
            "billing_cycle_end",
            "cancelled_at",
            "auto_renew",
            "max_seats",
            "license_id",
            "intent_status",
        }
    ),
}


def sanitise_before_after_for_action(action, value):
    """`sanitise` for a `before` or `after` object, narrowed to the action's
    BEFORE_AFTER_ALLOWLIST entry. None stays None (a create has no `before`,
    a delete no `after`)."""
    if value is None:
        return None, []
    clean, problems = sanitise(value)
    permitted = BEFORE_AFTER_ALLOWLIST.get(action, frozenset())
    narrowed = {}
    for key, item in clean.items():
        if key in permitted:
            narrowed[key] = item
        else:
            problems.append((key, "not allowed in before/after for this action"))
    return narrowed, problems


def metadata_allowlist_for(action) -> frozenset:
    """The metadata keys `action` may carry. Unknown/unmapped actions get
    none - see the module note above."""
    return METADATA_ALLOWLIST.get(action, frozenset())


def sanitise_metadata_for_action(action, value):
    """Like `sanitise`, plus the per-action narrowing this module exists to
    enforce. A key that passes the generic `ALLOWED_KEYS` shape/PII rules but
    is not in this action's own allow-list is still dropped and reported -
    the per-action gate is a restriction on top of `sanitise`, never a way
    to admit a key `sanitise` would otherwise refuse.
    """
    clean, problems = sanitise(value)
    if not clean:
        return clean, problems
    permitted = metadata_allowlist_for(action)
    narrowed = {}
    for key, item in clean.items():
        if key in permitted:
            narrowed[key] = item
        else:
            problems.append((key, "not allowed for this action"))
    return narrowed, problems
