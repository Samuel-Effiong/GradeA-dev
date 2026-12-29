import uuid

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ai_processor.strictness import UNRECORDED
from students.grading_label import FIRST_FORM_NOTE, UNLABELLED


class GradingState(models.TextChoices):
    """
    Idempotency guard for the grading pipeline (students.services.grade_engine).

    Celery is configured with acks_late=True and a Redis broker visibility
    timeout — if a grading run (several sequential AI calls, each with its
    own retries) takes longer than that timeout, Redis will redeliver the
    same task message to a second worker while the first is still running.
    Without a claim, both workers run the full (billed) pipeline
    concurrently on the same submission. RUNNING with a fresh
    grading_started_at is the claim; a second worker/request sees RUNNING
    and backs off instead of re-running the pipeline. See
    students.services._claim_submission_for_grading.
    """

    IDLE = "IDLE", _("Idle")
    RUNNING = "RUNNING", _("Running")
    DONE = "DONE", _("Done")
    FAILED = "FAILED", _("Failed")


class GradeSource(models.TextChoices):
    """What produced a grade (Epic I-2, owner Q1 A and H7, 2026-12-23): the
    current one (`StudentSubmission.result_source`) and each replaced one
    (`GradeHistoryEntry.source`). `was_regraded` is kept as it is."""

    AI_GRADING = "ai_grading", _("AI grading")
    AI_REGRADE_APPROVED = "ai_regrade_approved", _("Approved AI re-grade")
    TEACHER_EDIT = "teacher_edit", _("Teacher edit")
    ADMIN_EDIT = "admin_edit", _("Admin edit")
    RESTORED = "restored", _("Restored earlier grade")
    #: Made before the grade history existed: nothing recorded what.
    UNRECORDED = "unrecorded", _("Before history")


class StudentSubmission(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    assignment = models.ForeignKey(
        "assignments.Assignment", on_delete=models.CASCADE, related_name="submissions"
    )
    student = models.ForeignKey(
        "users.CustomUser", on_delete=models.CASCADE, related_name="submissions"
    )
    submission_date = models.DateTimeField(auto_now_add=True)

    answers = models.JSONField(
        help_text=_(
            "Student answers in JSON format, structured to match assignment questions"
        )
    )

    raw_input = models.TextField(
        null=True,
        blank=True,
        help_text=_("Raw student input, as submitted in the form"),
    )

    score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text=_("Final score awarded to the submission"),
    )
    score_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        db_index=True,
        help_text=_(
            "Score as a percentage of total possible points (calculated from score and assignment max_points)"
        ),
    )

    max_points = models.IntegerField(
        null=True,
        blank=True,
        help_text=_("Maximum points available for this assignment"),
    )

    feedback = models.JSONField(
        null=True, blank=True, help_text=_("Feedback provided for each question")
    )
    graded_at = models.DateTimeField(
        null=True, blank=True, help_text=_("The time student submission was graded")
    )
    grading_state = models.CharField(
        max_length=20,
        choices=GradingState.choices,
        default=GradingState.IDLE,
        db_index=True,
        help_text=_(
            "Idempotency claim for the grading pipeline. RUNNING means a "
            "worker currently holds the claim; see GradingState's docstring."
        ),
    )
    grading_started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When the current (or most recent) grading claim was acquired. "
            "Used to detect and reclaim a stale RUNNING claim left behind "
            "by a crashed worker."
        ),
    )
    grading_confidence = models.IntegerField(null=False, blank=True, default=0)
    extraction_confidence = models.IntegerField(null=False, blank=True, default=0)

    # ------------------------------------------------------------------
    # The grade's label (BE-I-04): what produced this grade.
    #
    # THE GRADING RECORD (BE-I-04). Each grade that is later replaced is
    # copied whole, label included, into the grade history
    # (students.GradeHistoryEntry; Epic I-2, owner Q1 A, 2026-12-23). That
    # history replaces the table of grading runs first planned; the
    # current grade and its label stay here.
    #
    # Written by students.services._populate_and_save_grade in the same
    # UPDATE as the score, and by nothing else: a teacher changing a grade
    # by hand does not touch them, because they describe the AI's marking.
    # The words they can hold are in students/grading_label.py.
    #
    # NOT NULL with a database default (rule 11, H-56), so a code-only
    # rollback still inserts, and every row made before the label existed
    # reads "unlabelled" without any copying job.
    # ------------------------------------------------------------------
    grading_prompt_version = models.CharField(
        max_length=128,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "Version of the grading instructions the AI was given: the "
            "prompt file's stem, a colon, and a hash of its text. " + FIRST_FORM_NOTE
        ),
    )
    grading_config_version = models.CharField(
        max_length=128,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "Version of the grading settings in force, read once at the "
            "start of the run (ai_processor/grading_config.py). " + FIRST_FORM_NOTE
        ),
    )
    grading_strictness = models.CharField(
        max_length=32,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "How strictly the work was marked: lenient, standard or strict "
            "(Epic I-2 push 2); 'not_yet_set' on grades made before the scale "
            "existed. " + FIRST_FORM_NOTE
        ),
    )
    grading_model = models.CharField(
        max_length=255,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "The AI model that marked the most answers, as the provider "
            "named it; 'deterministic' when no AI was involved; 'unknown' "
            "when the provider did not say. " + FIRST_FORM_NOTE
        ),
    )
    grading_fallback_used = models.CharField(
        max_length=16,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "Whether a backup model produced any part of the grade: 'yes', "
            "'no', 'unknown', or 'not_applicable' when no AI call was made "
            "and no saved answer was reused. " + FIRST_FORM_NOTE
        ),
    )
    grading_release = models.CharField(
        max_length=64,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "The release of the system that did the grading, or 'none' "
            "when the host does not say. Covers what the settings version "
            "cannot: text and rules written directly in the code. " + FIRST_FORM_NOTE
        ),
    )
    # Epic I-2 push 2 (BE-I-03): where the level came from and its text's
    # version. 'unrecorded' on rows graded before push 2.
    grading_strictness_source = models.CharField(
        max_length=32,
        default=UNRECORDED,
        db_default=UNRECORDED,
        help_text=(
            "Where the strictness level came from: request, assignment, "
            "course, teacher_default or system_default. " + FIRST_FORM_NOTE
        ),
    )
    grading_strictness_version = models.CharField(
        max_length=64,
        default=UNRECORDED,
        db_default=UNRECORDED,
        help_text=(
            "The level's text version (ai_processor/strictness.py), "
            "'<level>:<hash>'. " + FIRST_FORM_NOTE
        ),
    )

    # ------------------------------------------------------------------
    # How the answers were read (AI-call record, slice 2): the label of
    # the reading, written in the same save as `answers` by
    # students.reading_label and by nothing else. An edit of the typed
    # text is a new reading and replaces it. Answers changed in the admin
    # screen keep the old label (the columns are read-only there).
    # NOT NULL with a database default, like the grade's label above.
    # ------------------------------------------------------------------
    answers_model = models.CharField(
        max_length=255,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "The AI model that supplied most of the saved answers, as the "
            "provider named it; 'unknown' when the provider did not say."
        ),
    )
    answers_prompt_version = models.CharField(
        max_length=128,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text="Version of the instructions the reading was given.",
    )
    answers_config_version = models.CharField(
        max_length=128,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "Version of the settings that shape a reading, taken once at "
            "the start of the extraction (ai_processor/reading_config.py)."
        ),
    )
    answers_release = models.CharField(
        max_length=64,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text="The release that did the reading, or 'none'.",
    )
    answers_recheck_model = models.CharField(
        max_length=255,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "The model that answered the blank-answer re-check, as the "
            "provider named it; 'unknown'; or 'not_run' when no call was made."
        ),
    )
    answers_recheck_result = models.CharField(
        max_length=32,
        default=UNLABELLED,
        db_default=UNLABELLED,
        help_text=(
            "What became of the blank-answer re-check: 'not_run', 'failed', "
            "'confirmed_blank' or 'found_writing'."
        ),
    )

    needs_review = models.BooleanField(
        default=False,
        db_index=True,
        help_text=_(
            "The two independent AI graders disagreed on at least one "
            "question (see feedback['second_opinion']) — the teacher's "
            "review queue filters on this. Cleared by mark-reviewed or a "
            "manual grade override."
        ),
    )
    review_reasons = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Why this submission needs (or needed) review — per-question "
            "grader-disagreement entries, and the teacher's resolution "
            "once reviewed."
        ),
    )
    review_severity = models.FloatField(
        null=True,
        blank=True,
        db_index=True,
        help_text=_(
            "0-1 tier-weighted sort key for the review queue: the tier "
            "picks the band (critical 0.67-1.0, moderate 0.33-0.67, "
            "borderline 0-0.33) and the disagreement's point gap orders "
            "within it. Weighted rather than the raw gap fraction because "
            "a disagreement is also 'critical' when the graders are 2+ "
            "rubric levels apart, which can happen at a small gap - "
            "ordering on the raw fraction buried those below milder ones. "
            "?needs_review=true&ordering=-review_severity."
        ),
    )
    review_tier = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        db_index=True,
        help_text=_(
            "Worst disagreement severity on this submission (critical / "
            "moderate / borderline), denormalised from review_reasons so "
            "the queue can filter on it - review_reasons is a JSONField "
            "and cannot be filtered. ?needs_review=true&review_tier=critical."
        ),
    )

    extraction_flags = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "H-242: what the answer reader noticed about this upload, as "
            "plain-language flags: the upload not being for this assignment, "
            "an answer off topic or in the wrong form for its question, an "
            "answer that could not be read or found. Written with the "
            "answers on every upload and edit; shown to the teacher and the "
            "student. Each: kind, question_number, message, detail."
        ),
    )

    ai_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text=_("AI score awarded to the submission"),
    )

    ai_feedback = models.JSONField(
        null=True, blank=True, help_text=_("AI feedback provided for each question")
    )

    ai_graded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("The time student submission was graded by AI"),
    )
    # DateTimeField, paired with ai_graded_at above: the superadmin AI
    # performance dashboard reports their difference as the average grading
    # duration. This was a DateField until migration 0027 - a date minus a
    # timestamp is (midnight - the real time), so every reported duration
    # was negative garbage. 0028 backfills historical rows from graded_at,
    # which the same save sets milliseconds later.
    ai_grading_completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("The time the ai finished grading the student submission"),
    )

    was_regraded = models.BooleanField(
        default=False,
        db_index=True,
        help_text=_("Whether the AI grade was modified by a human"),
    )
    regraded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("The time the AI grade was modified by a human"),
    )

    # Epic I-2 (owner 2026-12-23): what produced the current result. Kept
    # OUT of services.GRADING_RESULT_FIELDS, so it is never part of a held
    # payload: each writer names it in its own save. NOT NULL with a
    # database default (rule 11): a code-only rollback still inserts, and
    # every row made before it reads "unrecorded".
    result_source = models.CharField(
        max_length=24,
        choices=GradeSource.choices,
        default=GradeSource.UNRECORDED,
        db_default=GradeSource.UNRECORDED,
    )
    formatted_grade = models.TextField(null=True, blank=True)
    is_published = models.BooleanField(
        default=False, help_text=_("Whether the grade has been released to the student")
    )
    # H-279: an AI re-grade of a released grade, held for the teacher. The
    # whole result, keyed by the column names it would have written
    # (students.services.HELD_RESULT_FIELDS); the released columns are
    # untouched until the teacher approves it (students.services.
    # promote_pending). Staff only: no student serializer reads these.
    pending_result = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    # The held result's grading time: its stamp, and the "has a held
    # result" filter (?has_pending_result).
    pending_graded_at = models.DateTimeField(null=True, blank=True, db_index=True)
    scheduled_grading_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("The time this submission is scheduled to be graded"),
    )
    grading_task_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text=_("The name of the Celery task handling the scheduled grading"),
    )

    attempt_count = models.PositiveSmallIntegerField(
        default=0,
        null=True,
        blank=True,
        help_text="Number of times the student has submitted this assignment.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["student", "assignment"],
                name="unique_student_submission_per_assignment",
            ),
            # The re-check's pair (students.step_label.pair_is_allowed, held
            # twice): the result column holds one of the five result words,
            # and "unlabelled" and "not_run" stand in the model column only
            # beside the same word in the result column.
            models.CheckConstraint(
                condition=models.Q(
                    answers_recheck_result__in=[
                        "unlabelled",
                        "not_run",
                        "failed",
                        "confirmed_blank",
                        "found_writing",
                    ]
                )
                & (
                    (
                        models.Q(answers_recheck_result="unlabelled")
                        & models.Q(answers_recheck_model="unlabelled")
                    )
                    | (
                        models.Q(answers_recheck_result="not_run")
                        & models.Q(answers_recheck_model="not_run")
                    )
                    | (
                        ~models.Q(answers_recheck_result__in=["unlabelled", "not_run"])
                        & ~models.Q(answers_recheck_model__in=["unlabelled", "not_run"])
                    )
                ),
                name="answers_recheck_pair_allowed",
            ),
        ]

        ordering = ["-submission_date"]

        indexes = [
            # Backs assignment.submissions / assignment__course__teacher=user
            # queries that then sort by the default ordering above -
            # Meta.ordering alone does not create a DB index, so without
            # this the sort had nothing to use once a teacher had enough
            # submissions for it to matter.
            models.Index(
                fields=["assignment", "-submission_date"],
                name="submission_assignment_date_idx",
            ),
            # graded_at had no index at all despite being the filter column
            # for "ungraded submissions" checks (assignments/views.py,
            # assignments/tasks.py, dashboard/views.py,
            # students/services.py) and range queries in the grading
            # benchmark eval command.
            models.Index(fields=["graded_at"], name="submission_graded_at_idx"),
        ]

    def get_answer(self):
        return self.answers


class ExcusedWork(models.Model):
    """A teacher excused one student from one assignment (Epic E2, FR-E-08):
    it counts neither for nor against that student's grade.

    A row of its own, not a submission status: a student who never handed
    the work in has no submission row, and a placeholder row would change
    every submission count. Missing work is never stored; it is derived
    (published, past a due date, no submission, not excused).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    student = models.ForeignKey(
        "users.CustomUser", on_delete=models.CASCADE, related_name="excused_work"
    )
    assignment = models.ForeignKey(
        "assignments.Assignment", on_delete=models.CASCADE, related_name="excused_work"
    )
    excused_by = models.ForeignKey(
        "users.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    excused_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["student", "assignment"], name="unique_excused_work"
            )
        ]


class BatchUploadType(models.TextChoices):
    SUBMISSION = "submission"
    ASSIGNMENT = "assignment"
    GRADE = "grade"


class BatchUploadSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    teacher = models.ForeignKey(
        "users.CustomUser",
        on_delete=models.CASCADE,
        related_name="batch_upload_sessions",
    )
    task_type = models.CharField(
        max_length=255,
        choices=BatchUploadType.choices,
        default=BatchUploadType.SUBMISSION,
    )

    assignment = models.ForeignKey(
        "assignments.Assignment",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="batch_upload_sessions",
    )

    course = models.ForeignKey(
        "classrooms.Course",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="batch_upload_sessions",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    total_files = models.IntegerField(default=0)
    # FR-A-07 (S7c, 08a §4.5): set when credits run out mid-batch. Items
    # still to run check it before any provider call and stop, uncharged,
    # with INSUFFICIENT_CREDITS_MID_BATCH; a resume (S7b retry) clears it.
    # Nullable, so a code-only rollback still inserts sessions (H-56).
    credits_exhausted_at = models.DateTimeField(null=True, blank=True)

    results = models.JSONField(default=list)

    def update_result(
        self,
        file_name,
        status,
        error=None,
        batch_type=None,
        submission_id=None,
        assignment_id=None,
        note=None,
    ):
        new_entry = {
            "file_name": file_name,
            "status": status,
            "error": error,
        }
        # H-215a: why a SUCCESS needed no work ("already graded"). The
        # status stays a word every reader of results already knows.
        if note:
            new_entry["note"] = note
        if batch_type == BatchUploadType.SUBMISSION:
            new_entry.update(
                {
                    "submission_id": str(submission_id) if submission_id else None,
                }
            )

        elif batch_type == BatchUploadType.ASSIGNMENT:
            new_entry.update(
                {
                    "assignment_id": str(assignment_id) if assignment_id else None,
                }
            )

        # Read-modify-write on a JSON list, called concurrently by every task
        # a "Grade All" / batch upload fans out. Without the row lock two
        # workers read the same list, each append their own entry, and the
        # second save silently drops the first worker's result - the batch
        # then reports fewer results than files and the frontend polls a
        # session that can never complete. select_for_update serialises
        # the appends on the row (the surrounding atomic() is what makes
        # the lock hold until the save commits).
        with transaction.atomic():
            session = BatchUploadSession.objects.select_for_update().get(id=self.id)
            session.results.append(new_entry)
            session.save(update_fields=["results"])


class BackgroundTaskType(models.TextChoices):
    ASSIGNMENT_EXTRACTION = "assignment_extraction", _("Assignment Extraction")
    ASSIGNMENT_REEXTRACTION = "assignment_reextraction", _("Assignment Re-extraction")
    BATCH_ASSIGNMENT_UPLOAD = "batch_assignment_upload", _("Batch Assignment Upload")
    ANSWER_EXTRACTION = "answer_extraction", _("Answer Extraction")
    BATCH_ANSWER_UPLOAD = "batch_answer_upload", _("Batch Answer Upload")
    SUBMISSION_GRADING = "submission_grading", _("Submission Grading")
    BATCH_SUBMISSION_GRADING = "batch_submission_grading", _("Batch Submission Grading")
    FORMATTED_GRADE = "formatted_grade", _("Formatted Grade")
    # Unlike every type above, this one has no assignment/submission/batch FK
    # to hang off - a student summary is scoped to a (student, course) pair,
    # which BackgroundProcessingTask has no column for. Those two ids live in
    # `meta` instead, and students.task_context.get_task_context reads them
    # back from there.
    STUDENT_SUMMARY = "student_summary", _("Student Summary")
    # D/F2 S4: create a lesson with AI. No FK either: the form, the target
    # department and, once made, the lesson id live in `meta`.
    LESSON_GENERATION = "lesson_generation", _("Lesson Generation")


class BackgroundTaskStatus(models.TextChoices):
    PENDING = "PENDING", _("Pending")
    STARTED = "STARTED", _("Started")
    CANCELLED = "CANCELLED", _("Cancelled")
    SUCCESS = "SUCCESS", _("Success")
    FAILURE = "FAILURE", _("Failure")


class BackgroundProcessingTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    celery_task_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        help_text=_("The Celery task id for the running background process."),
    )
    requested_by = models.ForeignKey(
        "users.CustomUser",
        on_delete=models.CASCADE,
        related_name="background_processing_tasks",
    )
    batch_session = models.ForeignKey(
        "students.BatchUploadSession",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="processing_tasks",
    )
    assignment = models.ForeignKey(
        "assignments.Assignment",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="processing_tasks",
    )
    submission = models.ForeignKey(
        "students.StudentSubmission",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="processing_tasks",
    )
    task_type = models.CharField(max_length=64, choices=BackgroundTaskType.choices)
    status = models.CharField(
        max_length=20,
        choices=BackgroundTaskStatus.choices,
        default=BackgroundTaskStatus.PENDING,
        db_index=True,
    )
    file_name = models.CharField(max_length=255, null=True, blank=True)
    meta = models.JSONField(default=dict, blank=True)
    error = models.TextField(null=True, blank=True)
    # FR-A-07 (S7a, 08a §4.3; 03a §4.5 minus the Epic B `job` FK). NOT NULL
    # columns carry a db_default, so a code-only rollback still inserts
    # (H-56); item_index and trace_id are nullable, since rows made before
    # S7a have neither.
    reason_code = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The failure's FR-A-06 reason code, or empty for a success or an "
            "unclassified fault (shown as error_class SYSTEM)."
        ),
    )
    retry_count = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text=_("How many times this item was retried in place (S7b)."),
    )
    # Owner 2026-11-18: the teacher dismissed this failed item ("don't
    # retry"). It stays FAILURE with its code and error; who dismissed it is
    # meta["dismissed_by"] and the audit event.
    dismissed_at = models.DateTimeField(null=True, blank=True)
    item_index = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("The item's 1-based position in its batch, in upload order."),
    )
    trace_id = models.UUIDField(
        null=True,
        blank=True,
        help_text=_(
            "The dispatching request's server trace id, the item's reference "
            "(QA-ERR-04); it resolves to the item's audit events."
        ),
    )
    cancel_requested_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # --- Credit holds (Epic B1) ---
    job = models.ForeignKey(
        "billing.AIJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="items",
        db_index=False,
    )
    hold_state = models.CharField(
        max_length=10,
        # Same values and labels as billing.models.HoldState (plan 08 §3.2):
        # "credit" so it never reads as an H-279 held re-grade.
        choices=[("HELD", _("Credit held")), ("RETURNED", _("Credit returned"))],
        null=True,
        blank=True,
    )
    hold_credits = models.IntegerField(
        default=0,
        db_default=0,
        help_text="Credits held for this item (held_per_item plus extensions).",
    )
    hold_drawn = models.IntegerField(
        default=0,
        db_default=0,
        help_text="Credits taken off wallet.reserved_credits by this item's settlement.",
    )
    released_credits = models.IntegerField(
        default=0,
        db_default=0,
        help_text="Credits returned to the wallet counter for this item.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # Plan 08 §4: built CONCURRENTLY (students 0039); job is
            # db_index=False so the FK adds no inline index.
            models.Index(fields=["job"], name="students_bpt_job_id_ix"),
        ]

    def __str__(self):
        label = self.file_name or self.celery_task_id or str(self.id)
        return f"{self.task_type}::{label}"


class ErasedStudentRecord(models.Model):
    """NFR-CMP-04 (owner, 2026-11-06): who a fully erased student was.

    Written by a full erasure, just before the account is deleted, so the
    rows kept with the student's id alone (the activity log and the credit
    records, D1/D4) still resolve to a name and an email. Kept 7 years
    (`keep_until`). No purge is built yet (R9, an open follow-up). Not in
    the Django admin (no new wording).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    original_user_id = models.UUIDField(unique=True)
    first_name = models.CharField(max_length=150, blank=True, default="")
    middle_name = models.CharField(max_length=255, blank=True, default="")
    last_name = models.CharField(max_length=150, blank=True, default="")
    email = models.EmailField()
    erased_at = models.DateTimeField()
    #: The super admin or school admin who erased the account (a bare id:
    #: the erasure must not depend on that account staying).
    erased_by_id = models.UUIDField(null=True, blank=True)
    keep_until = models.DateTimeField()


class KeptUpload(models.Model):
    """An uploaded file kept for its item (Epic B1b-5, 08b §3.2), so a stopped
    upload item can be retried without a re-upload. The bytes are a private
    Cloudinary asset (`students.kept_files`); this row says where, what, and
    until when. Kept after purge (`purged_at` set) so a refused retry can say
    the file was deleted. See students/kept_uploads.py."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    processing_task = models.OneToOneField(
        BackgroundProcessingTask,
        on_delete=models.CASCADE,
        related_name="kept_upload",
    )
    #: The asset's random public id, `kept_uploads/<deployment>/<hex>`
    #: (`kept_uploads/<hex>` before 2026-11-19); never a file name.
    storage_key = models.CharField(max_length=255, unique=True)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=255, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    #: The ids a retry relaunches with (SM Q2): `{"category_id": ...}` for an
    #: assignment upload with a category. Ids only, never names or bytes.
    relaunch = models.JSONField(default=dict, blank=True)
    #: created_at + QUEUE_LIFETIME_DAYS (08b §2.1); moved to now when the
    #: item succeeds or is cancelled.
    kept_until = models.DateTimeField()
    #: Set only once the asset's delete succeeded.
    purged_at = models.DateTimeField(null=True, blank=True)

    class PurgeReason(models.TextChoices):
        LIFETIME = "lifetime", "Reached the end of its lifetime"
        DISCARDED = "discarded", "Discarded: the item ended"
        DISMISSED = "dismissed", "Dismissed: the teacher won't retry the item"

    #: Why the file went. "discarded" is written when discard() makes the row
    #: due (cancel, refusal, success), so a failed delete the hourly purge
    #: retries later is still a discard; "lifetime" when the purge deletes a
    #: row nobody discarded. Blank: lost or corrupt file, or an older row.
    #: Only "lifetime" lets a refused retry say the file was deleted after N
    #: days (students.item_retry).
    purge_reason = models.CharField(
        max_length=16,
        choices=PurgeReason.choices,
        blank=True,
        default="",
        db_default="",
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(
                fields=["kept_until"],
                name="keptupload_due",
                condition=models.Q(purged_at__isnull=True),
            )
        ]

    def __str__(self):
        return f"KeptUpload {self.pk}"


class UploadQuote(models.Model):
    """What an upload will cost, asked before anything is processed (upload
    quote, plan rev 3; BE-B-04). The teacher uploads once: the files are kept
    here (private storage, `students.kept_files`), measured by a zero-credit
    task, and either confirmed (the files move to the upload door's own kept
    store and run or park, BE-B-05/06) or dropped. Its own tables, not task
    rows: nothing in the task machinery (retry, retry-failed, cancel, the
    sweepers) can see an unconfirmed quote, so nothing can start it. No file
    name is shown or logged; see `students.upload_quotes`."""

    class Kind(models.TextChoices):
        ANSWER_PAPERS = "answer_papers", "Answer papers"
        ASSIGNMENT_FILES = "assignment_files", "Assignment files"

    class State(models.TextChoices):
        OPEN = "OPEN", "Open"
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"
        EXPIRED = "EXPIRED", "Expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    teacher = models.ForeignKey(
        "users.CustomUser", on_delete=models.CASCADE, related_name="upload_quotes"
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    assignment = models.ForeignKey(
        "assignments.Assignment",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="upload_quotes",
    )
    course = models.ForeignKey(
        "classrooms.Course",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="upload_quotes",
    )
    #: The ids a confirm relaunches with, as KeptUpload.relaunch does. Ids
    #: only.
    relaunch = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=12, choices=State.choices, default=State.OPEN)
    #: The client's `Idempotency-Key` for the create; unique per teacher.
    idempotency_key = models.CharField(max_length=64, null=True, blank=True)
    expires_at = models.DateTimeField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    #: When it was cancelled or expired (the purge's clock for the row).
    closed_at = models.DateTimeField(null=True, blank=True)
    session = models.ForeignKey(
        "students.BatchUploadSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="upload_quotes",
    )
    #: The confirm's reply (ids, statuses and each file's name), so a second
    #: confirm from a second tab or a retried request gets the same batch
    #: body. Kept for UPLOAD_QUOTE_CONFIRMED_KEEP_DAYS, then the quote is
    #: dropped with it. Only a teacher owns a quote.
    confirm_result = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["teacher", "idempotency_key"],
                condition=models.Q(idempotency_key__isnull=False),
                name="uploadquote_teacher_key_unique",
            )
        ]
        indexes = [
            models.Index(fields=["teacher", "state"], name="uploadquote_teacher_state"),
            models.Index(fields=["state", "expires_at"], name="uploadquote_due"),
        ]

    def __str__(self):
        return f"UploadQuote {self.pk}"


class UploadQuoteFile(models.Model):
    """One file of a quote. The row is written before the bytes are stored
    (the random key is chosen first), so a dead request leaves a row whose
    asset may not exist and the purge deletes by key. `storage_key` is set to
    null when a confirm hands the asset to a KeptUpload, so this row's delete
    signal leaves it alone."""

    class State(models.TextChoices):
        STORING = "STORING", "Storing"
        STORED = "STORED", "Stored"
        MEASURING = "MEASURING", "Measuring"
        MEASURED = "MEASURED", "Measured"
        REFUSED = "REFUSED", "Refused"
        NOT_KEPT = "NOT_KEPT", "Could not be kept"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quote = models.ForeignKey(
        UploadQuote, on_delete=models.CASCADE, related_name="files"
    )
    #: The file's 0-based place in the teacher's list: the order the door
    #: walks.
    position = models.PositiveIntegerField()
    state = models.CharField(
        max_length=12, choices=State.choices, default=State.STORING
    )
    storage_key = models.CharField(max_length=255, unique=True, null=True, blank=True)
    #: Only to become the item's file_name at confirm, as
    #: KeptUpload.original_name is; never in a reply or a log.
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=255, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField(default=0)
    #: Blank for a refused file (not stored, not deduped).
    sha256 = models.CharField(max_length=64, blank=True, default="")
    pages = models.PositiveIntegerField(null=True, blank=True)
    #: The image tokens of each page, from the door's own prepared content
    #: (ai_processor.call_estimates.page_tokens_of): a JSON list of ints.
    page_tokens = models.JSONField(null=True, blank=True)
    #: None: the door cannot say ("cannot estimate" is not "certainly
    #: refused"); False: the file is refused with `reason_code`.
    readable = models.BooleanField(null=True, blank=True)
    reason_code = models.CharField(max_length=64, blank=True, default="")
    already_uploaded = models.BooleanField(default=False)
    measure_attempts = models.PositiveSmallIntegerField(default=0)
    #: Also the settle time of a NOT_KEPT row whose last store timed out (it
    #: keeps its key): cancel and the purge keep deleting that key for 30
    #: minutes after, for a late upload.
    measured_at = models.DateTimeField(null=True, blank=True)
    #: When the bytes reached the storage (STORING -> STORED): the measure's
    #: stale and alarm clocks run from here, not from the row's creation.
    stored_at = models.DateTimeField(null=True, blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["quote", "position"], name="uploadquotefile_position_unique"
            ),
            models.UniqueConstraint(
                fields=["quote", "sha256"],
                condition=~models.Q(sha256="") & ~models.Q(state="NOT_KEPT"),
                name="uploadquotefile_sha256_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["state", "created_at"],
                name="uploadquotefile_unmeasured",
                condition=models.Q(state__in=["STORED", "MEASURING"]),
            )
        ]

    def __str__(self):
        return f"UploadQuoteFile {self.pk}"


class UploadQuoteStagedFile(models.Model):
    """The bytes of a STORING quote file, held in the database between the
    request (which replies at once) and the store task, which sends them to
    the file storage and deletes this row once the file settles (STORED or
    NOT_KEPT). Cancel, the purge and the file row's delete (erasure, a
    cascade) remove it too. `sha256` and `size_bytes` are what the request
    measured: the task recomputes both from `content` and stores nothing on
    a mismatch."""

    file = models.OneToOneField(
        UploadQuoteFile,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="staged",
    )
    content = models.BinaryField()
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"UploadQuoteStagedFile {self.pk}"


class FeedbackWording(models.TextChoices):
    """Which AI words an edit was made on (Epic E3, PLAN §4.1)."""

    #: The submission's own stored words, the ones a student is shown.
    RELEASED = "released", _("Released")
    #: A re-grade waiting for the teacher's approval (owner, Q7 A). Shown to
    #: no one but the teacher until the re-grade is approved.
    HELD = "held", _("Held")


class FeedbackEdit(models.Model):
    """A teacher's edit of one section of the AI's feedback (Epic E3,
    BE-E-08; docs/evidence/epic-e3/PLAN.md).

    No edit history (owner, Q6, 2026-12-22): one row per section of one set
    of words, overwritten by a new save. New AI words (a re-grade, a
    refresh) delete the edits made on the words they replace, in the same
    transaction (students/feedback_edits.py, drop_feedback_edits). The
    AI's own words are never changed: the edit is laid over them when
    feedback is shown, and only while `original` is still the stored text
    for that section.

    The labels are copied so each pair is complete on its own."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(
        StudentSubmission, on_delete=models.CASCADE, related_name="feedback_edits"
    )
    wording = models.CharField(
        max_length=16,
        choices=FeedbackWording.choices,
        default=FeedbackWording.RELEASED,
    )
    #: e.g. "question:3:strengths", "overall:performance_narrative".
    section = models.CharField(max_length=64)
    #: The AI's words for the section when the edit was saved: text, or a
    #: list of lines. Read from the stored words, never from the request.
    original = models.JSONField(encoder=DjangoJSONEncoder)
    edited = models.JSONField(encoder=DjangoJSONEncoder)
    edited_by = models.ForeignKey(
        "users.CustomUser",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    edited_at = models.DateTimeField(default=timezone.now)
    #: Which grading result the words came from.
    graded_at = models.DateTimeField(null=True, blank=True)
    # --- training labels (BE-E-08, QA-ACC-13) ---
    assignment_id = models.UUIDField(null=True, blank=True)
    question_number = models.CharField(max_length=32, blank=True, default="")
    level_achieved = models.CharField(max_length=64, blank=True, default="")
    criterion_text = models.TextField(blank=True, default="")
    grading_prompt_version = models.CharField(
        max_length=128, blank=True, default=UNLABELLED
    )
    formatter_prompt_version = models.CharField(
        max_length=128, blank=True, default="unknown"
    )
    grading_config_version = models.CharField(
        max_length=128, blank=True, default=UNLABELLED
    )
    grading_model = models.CharField(max_length=128, blank=True, default=UNLABELLED)
    strictness = models.CharField(max_length=64, blank=True, default=UNLABELLED)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["submission", "wording", "section"],
                name="feedback_edit_one_per_section",
            )
        ]

    def __str__(self):
        return f"FeedbackEdit {self.pk}"


class HeldOutcome(models.TextChoices):
    """What became of a held re-grade (H-279) that is now in the history."""

    #: The teacher released it (publish, publish-all, or a hand edit).
    APPROVED = "approved", _("Approved")
    #: A newer re-grade replaced it before anyone approved it.
    REPLACED_WHILE_HELD = "replaced_while_held", _("Replaced while held")
    #: The teacher kept the current result instead.
    DISCARDED = "discarded", _("Discarded")
    #: Its words were rewritten while it was held (refresh feedback).
    WORDS_REWRITTEN_WHILE_HELD = (
        "words_rewritten_while_held",
        _("Words rewritten while held"),
    )


class ReplacedBy(models.TextChoices):
    """What replaced a result in the history."""

    AI_GRADING = "ai_grading", _("AI grading")
    AI_REGRADE_HELD = "ai_regrade_held", _("Held AI re-grade")
    AI_REGRADE_APPROVED = "ai_regrade_approved", _("Approved AI re-grade")
    TEACHER_EDIT = "teacher_edit", _("Teacher edit")
    ADMIN_EDIT = "admin_edit", _("Admin edit")
    FEEDBACK_REWORDED = "feedback_reworded", _("Feedback reworded")
    DISCARDED = "discarded", _("Discarded")
    RESTORED = "restored", _("Restored earlier grade")


class GradeHistoryEntry(models.Model):
    """A full copy of one replaced grade (Epic I-2 push 1,
    docs/evidence/epic-i2/PLAN.md, owner answers of 2026-12-23).

    The current grade stays on StudentSubmission, where every reader reads
    it; this table holds only the grades that were replaced (owner Q1 A),
    each copied whole by students.grade_history.record_replaced in the same
    transaction as the write that replaced it, under the row lock. An entry
    is never authoritative; the teacher can restore one (owner Q2 B).

    Deleted with its submission (CASCADE), so a student's erasure removes
    it (owner Q5 A). Seen by the course's teacher and the super admin only
    (owner Q6 A). The label columns are never returned by an API."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(
        StudentSubmission, on_delete=models.CASCADE, related_name="grade_history"
    )
    source = models.CharField(max_length=24, choices=GradeSource.choices)
    held_outcome = models.CharField(
        max_length=32, choices=HeldOutcome.choices, null=True, blank=True
    )
    replaced_by = models.CharField(max_length=24, choices=ReplacedBy.choices)
    replaced_at = models.DateTimeField(default=timezone.now)
    replaced_by_user = models.ForeignKey(
        "users.CustomUser",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    # --- the replaced result, as it was ---
    score = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    ai_score = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    score_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True
    )
    max_points = models.IntegerField(null=True, blank=True)
    feedback = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    formatted_grade = models.TextField(null=True, blank=True)
    grading_confidence = models.IntegerField(default=0)
    graded_at = models.DateTimeField(null=True, blank=True)
    ai_graded_at = models.DateTimeField(null=True, blank=True)
    needs_review = models.BooleanField(default=False)
    review_reasons = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    review_severity = models.FloatField(null=True, blank=True)
    review_tier = models.CharField(max_length=32, null=True, blank=True)
    was_regraded = models.BooleanField(default=False)
    regraded_at = models.DateTimeField(null=True, blank=True)
    #: Whether a student could read this result when it was replaced.
    #: Always false for a held result.
    was_released = models.BooleanField(default=False)
    #: The E3 edits on these words when they were replaced (owner Q3 A):
    #: wording, section, original, edited, edited_at. Never who edited.
    feedback_edits = models.JSONField(
        default=list, blank=True, encoder=DjangoJSONEncoder
    )
    # --- its label (BE-I-04), for the QA accuracy queries; never in an API ---
    grading_prompt_version = models.CharField(max_length=128, default=UNLABELLED)
    grading_config_version = models.CharField(max_length=128, default=UNLABELLED)
    grading_strictness = models.CharField(max_length=32, default=UNLABELLED)
    grading_model = models.CharField(max_length=255, default=UNLABELLED)
    grading_fallback_used = models.CharField(max_length=16, default=UNLABELLED)
    grading_release = models.CharField(max_length=64, default=UNLABELLED)
    grading_strictness_source = models.CharField(
        max_length=32, default=UNRECORDED, db_default=UNRECORDED
    )
    grading_strictness_version = models.CharField(
        max_length=64, default=UNRECORDED, db_default=UNRECORDED
    )

    class Meta:
        indexes = [
            models.Index(
                fields=["submission", "-replaced_at"],
                name="grade_history_submission_idx",
            )
        ]
        ordering = ["-replaced_at"]

    def __str__(self):
        return f"GradeHistoryEntry {self.pk}"
