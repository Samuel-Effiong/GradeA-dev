"""NFR-CMP-04: every column that can point at a user, and what student export
and erasure do with it.

The guard test (`students/tests_student_data_map.py`) fails when a model gains
a link to a user that is not listed here, so new student data cannot be
missed by export or erasure.

Roles, from the owner's rulings of 2026-11-06:

* ``DELETE``: the student's own data. Erased. ``export`` says whether it goes
  into the student's export (sign-in and security data does not).
* ``KEEP_RECORD``: the activity log and credit records. Never changed by an
  erasure. The student's name and email stay attached to them through the
  erased-student record, kept 7 years (D1, D4).
* ``NOT_A_STUDENT``: a column only a teacher or an admin can hold (course
  owner, license admin, ...). Erasure refuses to run if one of these points
  at the student, because that means the account isn't only a student.
* ``FINANCIAL_ACCOUNT``: the student's credit wallet. Deleted only when it
  holds nothing; otherwise erasure refuses.

``match`` says how a row is found for a student: ``USER`` (the column is
the student, as a foreign key or a bare id), ``EMAIL`` (the column equals
the student's email address, ignoring case), ``OWN_ROW`` (a column on the
student's own user row) or ``PROCESSING_TASK`` (the column is a processing
task, and the row is the student's when that task's ``requested_by`` is;
Epic B1b-5, the kept upload files). ``stored_file`` marks a column that names a file in
storage, deleted after the erasure commits.

``course_scoped`` marks rows that a teacher's erasure (D3: removes the
student from that teacher's courses only) also removes. Everything else is
removed only by a full erasure (school admin or super admin).
"""

from dataclasses import dataclass
from enum import Enum


class Role(str, Enum):
    DELETE = "DELETE"
    KEEP_RECORD = "KEEP_RECORD"
    NOT_A_STUDENT = "NOT_A_STUDENT"
    FINANCIAL_ACCOUNT = "FINANCIAL_ACCOUNT"


ROLES = frozenset(Role)


class Match(str, Enum):
    USER = "USER"
    EMAIL = "EMAIL"
    OWN_ROW = "OWN_ROW"
    PROCESSING_TASK = "PROCESSING_TASK"


@dataclass(frozen=True)
class Entry:
    role: Role
    why: str
    export: bool = False
    course_scoped: bool = False
    match: Match = Match.USER
    stored_file: bool = False


def _own(why, *, export=True, course_scoped=False):
    return Entry(Role.DELETE, why, export=export, course_scoped=course_scoped)


def _security(why):
    return Entry(Role.DELETE, why, export=False)


def _keep(why):
    return Entry(Role.KEEP_RECORD, why)


def _staff(why):
    return Entry(Role.NOT_A_STUDENT, why)


STUDENT_DATA_MAP = {
    # The student's own work and app data: exported, then deleted.
    ("classrooms.StudentCourse", "student"): _own(
        "Enrollments, final grade and the AI-written progress summary",
        course_scoped=True,
    ),
    ("students.StudentSubmission", "student"): _own(
        "Answers, extracted text, scores, feedback and AI grading results",
        course_scoped=True,
    ),
    # SM R3: no course column, so removed by a full erasure only.
    ("dashboard.StudentRiskAlertState", "student"): _own(
        "The at-risk flags teachers see"
    ),
    # Epic B1b-5, owner 2026-11-09 (08b §9 Q10; SM Q7a): the kept copy of a
    # file the student uploaded, found through its processing task. Deleted
    # with the student (its stored file after commit), purged after
    # QUEUE_LIFETIME_DAYS. Exported nested in each file-uploads row, never
    # the bytes. Listed before the processing task so erasure counts it.
    ("students.KeptUpload", "processing_task"): Entry(
        Role.DELETE,
        "Kept copies of files the student uploaded (deleted after "
        "QUEUE_LIFETIME_DAYS days, or when the item succeeds)",
        export=True,
        course_scoped=True,
        match=Match.PROCESSING_TASK,
    ),
    # SM E-Q2: through its assignment, a teacher's erasure removes it.
    ("students.BackgroundProcessingTask", "requested_by"): _own(
        "Processing records for files the student uploaded (file names only)",
        course_scoped=True,
    ),
    # SM R4: a chat belongs to a course, so a teacher's erasure removes it.
    ("ai_processor.ChatSession", "user"): _own(
        "Conversations with the in-app assistant", course_scoped=True
    ),
    # SM R8: exported, then deleted from storage after the erasure commits.
    ("users.CustomUser", "profile_image"): Entry(
        Role.DELETE,
        "The student's profile picture",
        export=True,
        match=Match.OWN_ROW,
        stored_file=True,
    ),
    ("users.UserActivity", "user"): _own("Last seen and activity counts"),
    ("users.Settings", "user"): _own("The student's app settings"),
    # Sign-in and security data: deleted, never exported.
    ("authtoken.Token", "user"): _security("API sign-in token"),
    ("authtoken.TokenProxy", "user"): _security(
        "Proxy of authtoken.Token (same table)"
    ),
    ("token_blacklist.OutstandingToken", "user"): _security("Issued sign-in tokens"),
    ("users.PasswordResetOTP", "user"): _security("Password-reset code"),
    ("users.PasswordChangeOTP", "user"): _security("Password-change code"),
    ("users.RevokedSession", "user"): _security("Signed-out sessions"),
    ("users.SignInDay", "user"): _security("Teacher sign-in days"),
    ("users.UserGoogleCredentials", "user"): _security("Google sign-in link"),
    # SM R7: kept by email address, not by user id; matched ignoring case.
    ("users.BetaWhitelist", "email"): Entry(
        Role.DELETE, "Beta access list entry", match=Match.EMAIL
    ),
    ("users.Waitlist", "email"): Entry(
        Role.DELETE, "Waitlist entry", match=Match.EMAIL
    ),
    # Activity log and credit records: kept, with name and email (D1, D4).
    ("audit.AuditEvent", "actor_id"): _keep("Activity log: who did it"),
    ("audit.AuditEvent", "target_id"): _keep("Activity log: what it was done to"),
    ("billing.CreditLedger", "user_id"): _keep("Credit records (7 years)"),
    ("billing.CreditUsageLog", "user_id"): _keep("Credit usage records (7 years)"),
    # Epic B1a, SM R2 (2026-11-08): a credit-hold job is a credit record.
    ("billing.AIJob", "requested_by"): _keep("Credit hold records (SET_NULL)"),
    ("ai_processor.AICallRecord", "billed_user_id"): _keep(
        "AI call cost records, tied to credit records"
    ),
    ("billing.BillingTransaction", "user"): _keep("Billing records (SET_NULL)"),
    ("billing.BillingTransaction", "performed_by"): _keep("Billing records (SET_NULL)"),
    ("billing.PaymentDispute", "user"): _keep("Payment disputes (SET_NULL)"),
    # The erased-student record itself: kept 7 years (NFR-CMP-04 step 3).
    ("students.ErasedStudentRecord", "original_user_id"): _keep(
        "Who an erased student was (7 years)"
    ),
    # The student's wallet: deleted only when empty.
    ("billing.CreditWallet", "user"): Entry(
        Role.FINANCIAL_ACCOUNT, "Credit wallet: erasure refuses if it holds credits"
    ),
    # Columns only a teacher or an admin can hold.
    ("admin.LogEntry", "user"): _staff("Django admin history: staff only"),
    ("assignments.Assignment", "teacher"): _staff("Assignment owner"),
    # Epic E3: the edit itself is deleted with the paper (CASCADE).
    ("students.FeedbackEdit", "edited_by"): _staff(
        "Teacher who edited the AI feedback"
    ),
    # Epic I-2: the entry itself is deleted with the paper (CASCADE).
    ("students.GradeHistoryEntry", "replaced_by_user"): _staff(
        "Teacher or admin who replaced a grade"
    ),
    ("assignments.AssignmentGenerationHistory", "user"): _staff(
        "Teacher's AI assignment generation"
    ),
    ("assignments.AssignmentGenerationSession", "user"): _staff(
        "Teacher's AI assignment generation"
    ),
    ("billing.BetaProfile", "user"): _staff("Teacher beta sign-up"),
    # Epic B1c: a teacher's credit request, and who answered it.
    ("billing.CreditRequest", "teacher"): _staff("Teacher credit request"),
    ("billing.CreditRequest", "decided_by"): _staff("License admin or super admin"),
    ("billing.LicenseBillingRecord", "performed_by"): _staff("License admin"),
    ("billing.LicenseOverageOfflineRequest", "requested_by"): _staff("License admin"),
    ("billing.LicenseOverageOfflineRequest", "reviewed_by"): _staff("Super admin"),
    ("billing.LicenseOveragePurchaseIntent", "initiated_by"): _staff("License admin"),
    ("billing.LicenseStripeMutationIntent", "performed_by"): _staff("License admin"),
    ("billing.LicenseStripeMutationIntent", "resolved_by"): _staff("Super admin"),
    ("billing.LicenseSubscription", "admin_user"): _staff("License admin"),
    ("billing.LiveQARun", "triggered_by"): _staff("Super admin QA run"),
    ("billing.SchoolCreditAllocation", "user"): _staff("Teacher on a license"),
    ("billing.UserSubscription", "user"): _staff("Teacher subscription"),
    ("classrooms.Course", "teacher"): _staff("Course owner"),
    ("departments.Department", "created_by_id"): _staff("School admin who created it"),
    ("departments.DepartmentMembership", "teacher"): _staff("Teacher in a department"),
    ("departments.DepartmentMembership", "added_by_id"): _staff(
        "School admin who placed the teacher"
    ),
    ("classrooms.Session", "teacher"): _staff("Session owner"),
    ("classrooms.Session", "created_by"): _staff("Session creator"),
    ("dashboard.TeacherInactivityAlertState", "teacher"): _staff(
        "Teacher inactivity alert"
    ),
    ("students.BatchUploadSession", "teacher"): _staff("Teacher batch upload"),
    # Upload quote: a teacher's files kept while the cost is asked. Not linked
    # to a student until extraction, so a student's export or erasure cannot
    # find them; removed with the teacher or the course (cascade) and by the
    # expiry (UPLOAD_QUOTE_LIFETIME_MINUTES, then the purge).
    ("students.UploadQuote", "teacher"): _staff("Teacher upload quote"),
    ("students.ErasedStudentRecord", "erased_by_id"): _staff(
        "The admin or teacher who erased a student"
    ),
    # Epic E2: a teacher's excuse of one student from one assignment.
    # Deleted with the student (a teacher's erasure: in their courses). Not
    # exported: an export file name is owner-approved wording, and the
    # excuse's effect is already in the exported final grade (NOTES §E2).
    ("students.ExcusedWork", "student"): Entry(
        Role.DELETE,
        "Assignments a teacher excused the student from",
        # Owner 2026-11-19: exported as excused-work.json.
        export=True,
        course_scoped=True,
    ),
    ("students.ExcusedWork", "excused_by"): _staff("Teacher who excused the work"),
    # Epic E2: category templates belong to a teacher or a school.
    ("classrooms.CategoryTemplate", "teacher"): _staff("Category template owner"),
    ("classrooms.CategoryTemplate", "created_by_id"): _staff(
        "Teacher or school admin who made the category template"
    ),
    # SM R1: tags are teacher-only (Epic C1).
    ("tags.Tag", "teacher"): _staff("Tag owner"),
    ("tags.Tag", "created_by_id"): _staff(
        "Teacher who made the tag (empty for backfilled tags)"
    ),
    # D/F2: lessons belong to a teacher or a department, never a student.
    ("lessons.Lesson", "teacher"): _staff("Lesson owner"),
    ("lessons.Lesson", "created_by_id"): _staff("Teacher who made the lesson"),
    ("lessons.Lesson", "last_edited_by_id"): _staff(
        "Teacher who last edited the lesson"
    ),
    ("lessons.LessonVersion", "editor"): _staff(
        "Teacher who saved a kept lesson version"
    ),
    # D/F2 S7: the shared library belongs to a department.
    ("library.LibraryEntry", "added_by_id"): _staff(
        "Teacher or school admin who added the library assignment"
    ),
    ("library.LibraryEntry", "last_edited_by_id"): _staff(
        "Teacher or school admin who last edited the library assignment"
    ),
}


def entries_with_role(role):
    return [
        (key, entry) for key, entry in STUDENT_DATA_MAP.items() if entry.role is role
    ]
