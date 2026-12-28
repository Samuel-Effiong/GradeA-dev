"""
H-127: nothing in the repository hands a student the saved feedback column
or the teacher's review-queue fields.

A repository-wide guard, so it lives under AutoGrader/ with the others (a
slice that never runs the students app's tests still runs this one).

`StudentSubmission.feedback` (and the older `ai_feedback`) is the grading
result as the grader produced it; much of it is written for the teacher.
`formatted_grade` is the feedback formatter's output, whose prompt asks for
advice to the teacher too.
`needs_review`, `review_reasons`, `review_severity`, `review_tier` and
`grading_confidence` are the teacher's review queue; `review_reasons` holds
both AI graders' marks for each disputed question. Three student routes
returned one or the other as stored.

Owner, 2026-11-27 (student page crash, option B): the projection now sends a
student three more keys of the saved result: calculation_notes,
evaluation_rationale and grading_confidence (students/feedback_projection.py,
STUDENT_TOP_LEVEL_FIELDS and the two field lists). That is the feedback
key; the `grading_confidence` COLUMN on the submissions list is still the
review queue's and a student is still sent None for it (rule 2 below). The routes are fixed and tested in
students/tests_student_feedback_routes.py; this guard is for the next one.

Four rules, each over every production .py file (not test modules, not
migrations, not docs/ or scripts/):

1. READS. Every read of `.feedback`, `.ai_feedback` or `.formatted_grade`
   (an attribute, or `getattr(x, "feedback")`) is either inside a call to
   one of the three functions of students/feedback_projection.py, or in a
   function named in RAW_FEEDBACK_READERS with who it serves.
2. FIELD LISTS. Every class whose `Meta.fields` names one of those columns
   is named in SERIALIZERS, with who it serves; the two a student receives
   are checked for the code that hides the columns.
3. FILTERS. On the submissions list, every review-queue filter and
   ordering is one a student is refused.
4. EDITS (Epic E3, BE-E-08). Every call of student_safe_feedback or
   student_safe_formatted_grade is handed the column through
   students/feedback_edits.py (shown_feedback, shown_formatted_grade), so a
   student is shown the teacher's edits and never the AI original they
   replaced (QA-E-06). A new student route that skips it fails here.

A new read, serializer or filter fails here until someone decides who it
serves and writes that down.

What this guard does NOT show (the last four from Verifier 1's pre-read):
  * which caller reaches a teacher-shaped serializer. The route tests do,
    for the routes that exist, and since H-141 so does
    AutoGrader/tests_submission_audience_guard.py for the submissions
    view. (The student's answer upload used to answer with the teacher's
    detail serializer; it has one of its own now.);
  * a column read through the ORM by name (`.values("feedback")`, a
    `feedback__...` lookup), or through a name built at run time;
  * a review-queue column read as an attribute into a hand-built
    dictionary or a method field: rule 1 covers the three feedback columns
    only, rules 2 and 3 cover the review fields in field lists and filters;
  * the list serializer built WITHOUT the request: its replacement of the
    review fields needs the caller, and with no request it replaces
    nothing;
  * whether a function named like a projection projects: a read inside a
    call of that name counts as projected, and
    `grading_result_for_formatter` keeps everything but one key (it is for
    the formatter, not for a student);
  * templates: an email template handed the whole submission object can
    print any column.
"""

import ast
import os

from django.conf import settings
from django.test import SimpleTestCase

#: The saved grading result, its older copy, and the formatter's output
#: (whose prompt fills it with advice to the teacher as well).
FEEDBACK_COLUMNS = {"feedback", "ai_feedback", "formatted_grade"}
REVIEW_QUEUE_FIELDS = {
    "needs_review",
    "review_reasons",
    "review_severity",
    "review_tier",
    "grading_confidence",
}
#: H-133: before the teacher releases a grade, a student is shown nothing
#: that tells one exists or is on its way. On the student's list the state
#: of grading is reduced (IDLE until release, DONE after) and the teacher's
#: scheduling of a grading run is empty.
GRADING_STATE_FIELD = "grading_state"
GRADING_SCHEDULE_FIELDS = {
    "scheduled_grading_at",
    "grading_task_name",
    "is_grading_scheduled",
}
ALL_GUARDED = FEEDBACK_COLUMNS | REVIEW_QUEUE_FIELDS
#: The functions of students/feedback_projection.py. A read inside a call
#: to one of them never leaves as stored.
PROJECTIONS = {
    "student_safe_feedback",
    "student_safe_formatted_grade",
    "grading_result_for_formatter",
    # One sentence of numbers for the formatter's prompt after a teacher's
    # overall-only adjustment (owner, 2026-12-28): never the marker.
    "formatter_adjustment_line",
}
SKIPPED_DIRS = {"migrations", "node_modules", "venv", "docs", "scripts", "__pycache__"}

#: Rule 1. (file, function) -> who the raw read serves. None of these
#: returns the column to a student.
RAW_FEEDBACK_READERS = {
    (
        "students/serializers.py",
        "StudentSubmissionSerializer.update",
    ): "teacher: compares an edit with the AI's own feedback; returns nothing",
    # R1 (owner, 2026-11-12): StudentSubmissionDetailSerializer.
    # get_second_opinion is gone; teachers are not sent the second AI's block.
    (
        "students/serializers.py",
        "StudentSubmissionDetailSerializer.get_question_breakdown",
    ): "teacher: the review screen's per-question breakdown",
    (
        "students/serializers.py",
        "StudentSubmissionDetailSerializer.get_manual_override",
    ): "teacher: who changed the grade by hand and whether it is reconciled; "
    "this serializer is never built for a student",
    # Epic E3: StudentSubmissionDetailSerializer.get_formatted_grade reads
    # no column now; both branches go through shown_formatted_grade.
    (
        "students/feedback_edit_views.py",
        "_target",
    ): "teacher route (Epic E3, course teacher only): which words the teacher "
    "edits, the released or the held; returned to the teacher only",
    (
        "students/feedback_edit_views.py",
        "_refusal",
    ): "teacher route (Epic E3): whether the paper is graded; returns a "
    "refusal, no feedback",
    (
        "students/feedback_edit_views.py",
        "_labels",
    ): "internal (Epic E3): reads the level awarded for an edit's training "
    "label; stored on the edit, sent to no one",
    (
        "students/feedback_edits.py",
        "_shown",
    ): "internal (Epic E3): the overlay; returns the columns with the "
    "teacher's edits laid over them, and every student caller passes them "
    "to a projection (rule 4)",
    (
        "students/feedback_edits.py",
        "shown_feedback",
    ): "internal (Epic E3): the overlay's grading result, passed to "
    "student_safe_feedback by every student caller (rule 4)",
    (
        "students/feedback_edits.py",
        "shown_formatted_grade",
    ): "internal (Epic E3): the overlay's formatted grade, passed to "
    "student_safe_formatted_grade by every student caller (rule 4)",
    # Epic I-2 grade history: recorders and restore read the columns only
    # to copy them into staff-only history, or to check a grade exists.
    (
        "assignments/tasks.py",
        "format_grade",
    ): "internal (Epic I-2): whether a formatted grade exists to copy into "
    "the grade history before it is reworded; returns nothing",
    (
        "assignments/tasks.py",
        "formatted_grade_async",
    ): "internal (Epic I-2): whether a formatted grade exists to copy into "
    "the grade history before it is reworded; returns nothing",
    (
        "students/grade_history_views.py",
        "restore_entry",
    ): "teacher route (Epic I-2, course teacher or super admin): whether the "
    "paper is graded before an earlier grade is restored; returns a refusal "
    "or nothing",
    (
        "students/views.py",
        "StudentSubmissionViewSet.teacher_feedback",
    ): "teacher route (IsTeacher): reads formatted_grade to see whether one "
    "exists; the feedback goes to the formatter prompt through "
    "grading_result_for_formatter",
    (
        "students/views.py",
        "StudentSubmissionViewSet.update_grade",
    ): "teacher route (IsTeacher): rewrites the summary numbers in place",
    (
        "students/views.py",
        "StudentSubmissionViewSet.refresh_feedback",
    ): "teacher route (IsTeacher): reads whether there is a grade to word; the "
    "feedback goes to the formatter prompt through grading_result_for_formatter",
    (
        "students/formatted_feedback.py",
        "feedback_out_of_date",
    ): "teacher: the staff detail's true or false (the time of the hand edit "
    "against the formatter's stamp); returns no feedback",
    (
        "assignments/tasks.py",
        "_reconcile_formatted_grade_numbers",
    ): "internal: reads max_points per question to correct the formatter",
    (
        "dashboard/question_difficulty.py",
        "_evaluations",
    ): "teacher dashboard (H-240): per-question marks for hardest/easiest "
    "questions; returns numbers and the assignment's own question text, no "
    "feedback",
    (
        "ai_processor/management/commands/grading_eval.py",
        "Command._collect",
    ): "operator command: counts, printed to the operator",
    (
        "students/services.py",
        "emit_grading_completed",
    ): "internal: reads the model name that served a grading, for the audit "
    "event (staff only); returns nothing to anyone (merge-down b12b: slice "
    "C's function, read by the guard the batches brought)",
    (
        "students/score_mismatch.py",
        "_mismatch",
    ): "teacher: adds up the question scores to compare them with the total; "
    "the two numbers go into the teacher's review reason only",
    (
        "students/score_mismatch.py",
        "needs_queue",
    ): "internal: reads the hand-edit marker to decide the review queue; "
    "returns true or false, and flagged_for_review uses it for teachers only",
    (
        "students/score_mismatch.py",
        "numbers",
    ): "internal: the total and the question scores' sum, which update-grade "
    "compares before and after its save to tell whether a score changed; "
    "sent to no one",
    (
        "students/held_hand_edits.py",
        "numbers",
    ): "internal: the grade's numbers (total, percentage, maximum, each "
    "question's score), which update-grade compares between a held hand edit "
    "and the released grade (owner 2026-12-23, ruling 6); sent to no one",
    (
        "students/held_hand_edits.py",
        "question_changes",
    ): "internal: the question scores a held hand edit changes, numbers "
    "only, for the GRADE_CHANGE its Publish writes (staff audit); sent to "
    "no one",
}

#: Rule 2. (file, class) -> who it serves.
TEACHER = "teacher"
STUDENT_PROJECTED = (
    "student: `feedback` through student_safe_feedback, `formatted_grade` "
    "through student_safe_formatted_grade"
)
STUDENT_REVIEW_HIDDEN = "both: review fields replaced for a student caller"
STUDENT_CONSTANTS = (
    "student (H-141, the upload's answer): every guarded column it lists "
    "is a SentAs constant; the row's column is not read"
)
SERIALIZERS = {
    ("students/serializers.py", "StudentSubmissionSerializer"): TEACHER,
    ("students/serializers.py", "StudentSubmissionDetailSerializer"): TEACHER,
    (
        "students/serializers.py",
        "StudentSubmissionTeacherFeedbackSerializer",
    ): TEACHER,
    (
        "students/serializers.py",
        "StudentSubmissionDetailStudentVersionSerializer",
    ): STUDENT_PROJECTED,
    (
        "students/serializers.py",
        "StudentSubmissionListSerializer",
    ): STUDENT_REVIEW_HIDDEN,
    (
        "students/serializers.py",
        "StudentUploadAnswerSerializer",
    ): STUDENT_CONSTANTS,
    # Epic I-2: grade history, course teacher or super admin only.
    (
        "students/grade_history_views.py",
        "GradeHistoryEntrySerializer",
    ): TEACHER,
}


def is_test_module(path):
    name = os.path.basename(path)
    return (
        name.startswith("tests")
        or name.startswith("test_")
        or name == "conftest.py"
        or "/tests/" in path.replace(os.sep, "/")
    )


def production_files(root):
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [
            d for d in subdirectories if d not in SKIPPED_DIRS and not d.startswith(".")
        ]
        for name in files:
            path = os.path.join(directory, name)
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            if name.endswith(".py") and not is_test_module(relative):
                yield relative, path


def call_name(call):
    function = call.func
    if isinstance(function, ast.Name):
        return function.id
    return getattr(function, "attr", None)


def raw_feedback_reads(source):
    """(enclosing function, line) for every read of a feedback column that
    is not inside a call to one of the projections."""
    found = []

    def visit(node, stack, projected, called=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack = stack + [node.name]
        if isinstance(node, ast.Call):
            name = call_name(node)
            if name in PROJECTIONS:
                projected = True
            elif (
                name == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in FEEDBACK_COLUMNS
                and not projected
            ):
                found.append((".".join(stack) or "<module>", node.lineno))
        if (
            isinstance(node, ast.Attribute)
            and node.attr in FEEDBACK_COLUMNS
            and isinstance(node.ctx, ast.Load)
            and not projected
            # `ai_processor.formatted_grade(...)` calls a method of that
            # name; it reads no column.
            and not called
        ):
            found.append((".".join(stack) or "<module>", node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(
                child,
                stack,
                projected,
                called=isinstance(node, ast.Call) and child is node.func,
            )

    visit(ast.parse(source), [], False)
    return found


#: Rule 4: what the student projections must be handed.
STUDENT_PROJECTIONS = {
    "student_safe_feedback": "shown_feedback",
    "student_safe_formatted_grade": "shown_formatted_grade",
}


def projections_without_edits(source):
    """(enclosing function, line) of every call to a student projection
    whose argument is not the overlay's (rule 4)."""
    found = []

    def visit(node, stack):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack = stack + [node.name]
        if isinstance(node, ast.Call) and call_name(node) in STUDENT_PROJECTIONS:
            argument = node.args[0] if node.args else None
            if not (
                isinstance(argument, ast.Call)
                and call_name(argument) == STUDENT_PROJECTIONS[call_name(node)]
            ):
                found.append((".".join(stack) or "<module>", node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, stack)

    visit(ast.parse(source), [])
    return found


def guarded_field_lists(source):
    """(class, the guarded columns its Meta.fields names)."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        for meta in node.body:
            if not (isinstance(meta, ast.ClassDef) and meta.name == "Meta"):
                continue
            for statement in meta.body:
                if isinstance(statement, ast.Assign) and any(
                    getattr(target, "id", None) == "fields"
                    for target in statement.targets
                ):
                    named = {
                        item.value
                        for item in ast.walk(statement.value)
                        if isinstance(item, ast.Constant)
                        and isinstance(item.value, str)
                    }
                    guarded = named & ALL_GUARDED
                    if guarded:
                        found.append((node.name, guarded))
    return found


class ScannerSelfTest(SimpleTestCase):
    """The scanner sees what it must, on source written for the purpose."""

    def test_a_raw_read_is_found_with_its_function(self):
        source = (
            "class S:\n"
            "    def get_summary(self, obj):\n"
            "        return obj.feedback or obj.ai_feedback\n"
        )
        self.assertEqual(
            raw_feedback_reads(source), [("S.get_summary", 3), ("S.get_summary", 3)]
        )

    def test_a_getattr_read_is_found(self):
        source = "def f(s):\n    return getattr(s, 'feedback', None)\n"
        self.assertEqual(raw_feedback_reads(source), [("f", 2)])

    def test_a_read_inside_a_projection_is_not_found(self):
        source = (
            "def f(s):\n"
            "    a = student_safe_feedback(s.feedback or s.ai_feedback)\n"
            "    b = module.grading_result_for_formatter(s.feedback)\n"
            "    return a, b\n"
        )
        self.assertEqual(raw_feedback_reads(source), [])

    def test_a_read_beside_a_projection_is_still_found(self):
        source = "def f(s):\n    return student_safe_feedback(s.feedback), s.feedback\n"
        self.assertEqual(raw_feedback_reads(source), [("f", 2)])

    def test_a_method_of_the_same_name_being_called_is_not_a_read(self):
        source = "def f(p, s):\n    return p.formatted_grade(s, 1)\n"
        self.assertEqual(raw_feedback_reads(source), [])

    def test_the_formatted_grade_column_is_a_guarded_read(self):
        source = "def f(s):\n    return s.formatted_grade\n"
        self.assertEqual(raw_feedback_reads(source), [("f", 2)])
        source = (
            "def f(s):\n    return student_safe_formatted_grade(s.formatted_grade)\n"
        )
        self.assertEqual(raw_feedback_reads(source), [])

    def test_a_write_is_not_a_read(self):
        source = "def f(s, g):\n    s.feedback = g\n"
        self.assertEqual(raw_feedback_reads(source), [])

    def test_a_projection_handed_the_column_itself_is_found(self):
        """Rule 4."""
        source = (
            "class S:\n"
            "    def get_feedback(self, obj):\n"
            "        return student_safe_feedback(obj.feedback)\n"
            "    def get_formatted_grade(self, obj):\n"
            "        return student_safe_formatted_grade(shown_feedback(obj))\n"
        )
        self.assertEqual(
            projections_without_edits(source),
            [("S.get_feedback", 3), ("S.get_formatted_grade", 5)],
        )

    def test_a_projection_handed_the_overlay_is_not_found(self):
        source = (
            "def f(s):\n"
            "    return (\n"
            "        student_safe_feedback(shown_feedback(s, s.feedback)),\n"
            "        student_safe_formatted_grade(m.shown_formatted_grade(s)),\n"
            "    )\n"
        )
        self.assertEqual(projections_without_edits(source), [])

    def test_a_field_list_naming_a_guarded_column_is_found(self):
        source = (
            "class A:\n"
            "    class Meta:\n"
            "        fields = ['id', 'feedback', 'review_reasons']\n"
            "class B:\n"
            "    class Meta:\n"
            "        fields = ['id', 'score']\n"
        )
        self.assertEqual(
            guarded_field_lists(source), [("A", {"feedback", "review_reasons"})]
        )


class StudentFeedbackGuardTest(SimpleTestCase):
    maxDiff = None
    reads: dict = {}
    field_lists: dict = {}
    without_edits: list = []
    files = 0

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reads = {}
        cls.field_lists = {}
        cls.without_edits = []
        cls.files = 0
        for relative, path in production_files(settings.BASE_DIR):
            cls.files += 1
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            if relative != "students/feedback_projection.py" and any(
                name in source for name in STUDENT_PROJECTIONS
            ):
                cls.without_edits += [
                    f"{relative}:{line} in {function}"
                    for function, line in projections_without_edits(source)
                ]
            if not any(name in source for name in ALL_GUARDED):
                continue  # nothing to parse for; most files
            for function, line in raw_feedback_reads(source):
                cls.reads.setdefault((relative, function), []).append(line)
            for name, guarded in guarded_field_lists(source):
                cls.field_lists[(relative, name)] = guarded

    def test_the_scan_covered_the_repository(self):
        """A scan of nothing would pass every rule below."""
        self.assertGreater(self.files, 150)
        for known in RAW_FEEDBACK_READERS:
            self.assertIn(known, self.reads, "a named reader no longer reads")
        for known in SERIALIZERS:
            self.assertIn(known, self.field_lists, "a named serializer is gone")

    def test_rule_1_every_raw_read_is_a_named_one(self):
        unnamed = {
            f"{path}:{lines[0]} in {function}"
            for (path, function), lines in self.reads.items()
            if (path, function) not in RAW_FEEDBACK_READERS
        }
        self.assertEqual(
            unnamed,
            set(),
            "the saved feedback column is read here and not through "
            "students/feedback_projection.py. If a student can receive the "
            "value, use student_safe_feedback; otherwise name the function "
            "in RAW_FEEDBACK_READERS with who it serves.",
        )

    def test_rule_4_every_student_projection_is_handed_the_edits(self):
        """Epic E3 (QA-E-06): the teacher's edits laid over both columns
        before a student's projection, on every route."""
        self.assertEqual(
            self.without_edits,
            [],
            "a student projection is handed the stored column, not "
            "students/feedback_edits.py's shown_feedback / "
            "shown_formatted_grade: a student would be sent the AI's "
            "original of a section the teacher edited.",
        )

    def test_rule_2_every_field_list_with_a_guarded_column_is_a_named_one(self):
        unnamed = {
            f"{path}: {name} lists {sorted(guarded)}"
            for (path, name), guarded in self.field_lists.items()
            if (path, name) not in SERIALIZERS
        }
        self.assertEqual(
            unnamed,
            set(),
            "this serializer lists the feedback column or a review-queue "
            "field. Name it in SERIALIZERS with who it serves.",
        )

    def test_rule_2_the_student_detail_serializer_projects_both_columns(self):
        import inspect

        from students.serializers import (
            StudentSubmissionDetailStudentVersionSerializer as Serializer,
        )

        self.assertEqual(
            self.field_lists[
                (
                    "students/serializers.py",
                    "StudentSubmissionDetailStudentVersionSerializer",
                )
            ],
            {"feedback", "formatted_grade"},
            "the student's serializer lists a review-queue field",
        )
        for field, method, projection in (
            ("feedback", Serializer.get_feedback, "student_safe_feedback"),
            (
                "formatted_grade",
                Serializer.get_formatted_grade,
                "student_safe_formatted_grade",
            ),
        ):
            # A method field, not the model column...
            self.assertEqual(
                type(Serializer().fields[field]).__name__, "SerializerMethodField"
            )
            # ...and the method returns the projection (rule 1 already
            # holds that it holds no raw read).
            tree = ast.parse(inspect.getsource(method).lstrip())
            calls = {call_name(n) for n in ast.walk(tree) if isinstance(n, ast.Call)}
            self.assertIn(projection, calls)

    def test_rule_2_the_list_serializer_replaces_every_review_field(self):
        from students.serializers import StudentSubmissionListSerializer as Serializer

        listed = self.field_lists[
            ("students/serializers.py", "StudentSubmissionListSerializer")
        ]
        self.assertFalse(listed & FEEDBACK_COLUMNS)
        self.assertEqual(
            set(Serializer.STUDENT_REVIEW_FIELD_VALUES),
            listed & REVIEW_QUEUE_FIELDS,
            "the list serializer lists a review-queue field that a student "
            "caller is not sent a replacement for",
        )
        self.assertEqual(
            Serializer.STUDENT_REVIEW_FIELD_VALUES,
            {
                "needs_review": False,
                "review_reasons": None,
                "review_severity": None,
                "review_tier": None,
                "grading_confidence": None,
            },
        )

    def test_rule_2_the_upload_answer_sends_every_guarded_key_as_a_constant(self):
        """H-141. The keys are the teacher's, for the page's sake; the
        values are not the row's."""
        from typing import cast

        from students.serializers import SentAs
        from students.serializers import StudentUploadAnswerSerializer as Serializer

        listed = self.field_lists[
            ("students/serializers.py", "StudentUploadAnswerSerializer")
        ]
        self.assertEqual(
            listed,
            {
                "formatted_grade",
                "needs_review",
                "review_reasons",
                "review_severity",
                "review_tier",
            },
        )
        fields = Serializer().fields
        expected = {
            "formatted_grade": None,
            "needs_review": False,
            "review_reasons": None,
            "review_severity": None,
            "review_tier": None,
            "grading_state": "IDLE",
            "scheduled_grading_at": None,
            "grading_task_name": None,
            "is_grading_scheduled": False,
        }
        self.assertEqual(
            set(expected), listed | GRADING_SCHEDULE_FIELDS | {GRADING_STATE_FIELD}
        )
        for name, value in expected.items():
            with self.subTest(key=name):
                self.assertIsInstance(fields[name], SentAs)
                self.assertEqual(cast(SentAs, fields[name]).value, value)

    def test_rule_3_a_student_is_refused_every_review_queue_filter(self):
        from students.views import StudentSubmissionViewSet as View

        # H-133 adds the state of grading: a filter on its real value would
        # tell a student what the list no longer shows them.
        teacher_only = REVIEW_QUEUE_FIELDS | {GRADING_STATE_FIELD}
        review_filters = set(View.filterset_fields) & teacher_only
        review_orderings = set(View.ordering_fields) & teacher_only
        self.assertEqual(review_filters, set(View.TEACHER_ONLY_FILTERS))
        self.assertEqual(review_orderings, set(View.TEACHER_ONLY_ORDERINGS))
        # Not an empty agreement: the queue's filters are still there.
        self.assertEqual(
            review_filters, {"needs_review", "review_tier", "grading_state"}
        )
        self.assertEqual(review_orderings, {"review_severity"})
        # `is_published` stays open to a student by decision: it is false
        # both before grading and before release, so it tells nothing.
        self.assertIn("is_published", View.filterset_fields)
        self.assertNotIn("is_published", View.TEACHER_ONLY_FILTERS)
        self.assertEqual(
            View.search_fields, ["student__first_name", "student__last_name"]
        )

    def test_h133_the_list_serializer_hides_the_grading_state_and_schedule(self):
        """What a student is sent in place of the grading state and of the
        teacher's scheduling fields, on the one serializer that lists them
        for a student. The behaviour is tested in
        students/tests_no_grade_tell_before_release.py; this holds the
        declaration to the field list."""
        import inspect

        from students.serializers import StudentSubmissionListSerializer as Serializer

        listed = set(Serializer.Meta.fields)
        self.assertLessEqual(GRADING_SCHEDULE_FIELDS | {GRADING_STATE_FIELD}, listed)
        self.assertEqual(
            Serializer.STUDENT_SCHEDULE_FIELD_VALUES,
            {
                "scheduled_grading_at": None,
                "grading_task_name": None,
                "is_grading_scheduled": False,
            },
        )
        source = inspect.getsource(Serializer.to_representation)
        self.assertIn("STUDENT_SCHEDULE_FIELD_VALUES", source)
        self.assertIn('data["grading_state"]', source)
        # The student's own detail serializer lists none of them.
        from students.serializers import (
            StudentSubmissionDetailStudentVersionSerializer as StudentDetail,
        )

        self.assertFalse(
            (GRADING_SCHEDULE_FIELDS | {GRADING_STATE_FIELD})
            & set(StudentDetail.Meta.fields)
        )
