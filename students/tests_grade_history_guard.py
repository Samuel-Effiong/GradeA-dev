"""Epic I-2 push 1: no grade is replaced without its copy in the grade history
(docs/evidence/epic-i2/PLAN.md §2.3, Fixer finding 5 and LOW note A).

A static scan of every production .py file (not tests, migrations, docs or
scripts). It finds each write that names a result column (any of
services.HELD_RESULT_FIELDS, `result_source`, `pending_result`,
`pending_graded_at`) through

1. `save(update_fields=...)`: a literal list, or named constants resolved
   from the module (a name it cannot resolve counts as a write);
2. a full-row `save()` in a module that imports StudentSubmission;
3. a queryset `.update(...)` naming one of them (or `**` anything);
4. `bulk_update(..., fields)`, resolved as in 1.

Each write must be a recorder site (it copies what it replaces first) or a
site that deliberately records nothing (it does not replace a result), with
the reason written down below. A new one fails here until someone decides.
Migrations are frozen code that runs once and records nothing (PLAN §2.1).

Blind spots (Fixer L3): a full-row `save()` in a module that never names
StudentSubmission, raw SQL, and a new write added inside a function already
listed below (the listing is per function, not per write).
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from students.services import HELD_RESULT_FIELDS

WATCHED = frozenset(
    {*HELD_RESULT_FIELDS, "result_source", "pending_result", "pending_graded_at"}
)

#: Writes that first copy what they replace into the grade history.
RECORDERS = {
    ("students/services.py", "_hold_if_released"): "records the result it "
    "replaces (released or held) before the held save",
    ("students/services.py", "_populate_and_save_grade"): "AI grading: the "
    "result it replaces was recorded by _hold_if_released under the lock",
    ("students/services.py", "promote_pending"): "records the released "
    "result before the approval",
    ("students/services.py", "discard_pending"): "records the held result "
    "(held_outcome=discarded)",
    ("students/views.py", "StudentSubmissionViewSet.update_grade"): "records "
    "the released result and an approved held one, after the refusals",
    ("students/grade_history_views.py", "restore_entry"): "records the "
    "current result before the restore",
    ("students/admin.py", "StudentSubmissionAdmin.save_model"): "records an "
    "admin's change of a result or a held result",
    ("assignments/tasks.py", "format_grade"): "records the words it "
    "replaces, read under the row lock",
    ("assignments/tasks.py", "formatted_grade_async"): "records the words it "
    "replaces (released or held), under the row lock",
}

#: Writes that name a watched column (or whose columns cannot be read from
#: the code) but replace no result.
NO_ENTRY = {
    # The stated no-entry sites (PLAN §2.1, Fixer LOW note A).
    ("students/services.py", "_refuse_unreadable_answers"): "review fields "
    "only, before any grading (pre-existing finding: no lock, PLAN §2.1)",
    ("students/services.py", "update_submission_from_raw_text"): "an answer "
    "edit: answers, the answer document and the reading's flags and review "
    "fields (EXTRACTION_REVIEW_FIELDS); no score or feedback",
    ("students/services.py", "upload_answers_engine"): "an answer upload: "
    "a new row's first save, or answers, the answer document and "
    "EXTRACTION_REVIEW_FIELDS; no score or feedback",
    ("students/views.py", "StudentSubmissionViewSet.mark_reviewed"): "the "
    "review queue only (needs_review); the audit log records it",
    ("students/views.py", "StudentSubmissionViewSet.retrieve"): "backfills "
    "the answer document (raw_input) on a read; no score or feedback",
    ("audit/history.py", "record_bulk"): "the generic queryset writer: its "
    "callers are scanned here by name (record_bulk with a watched column)",
    # Saves of other models in modules that also name StudentSubmission.
    ("ai_processor/benchmark/runner.py", "execute_benchmark"): "saves the "
    "benchmark's recorded replies (a tape), not a submission",
    ("assignments/serializers.py", "AssignmentTextSerializer.update"): "saves "
    "an Assignment",
    ("classrooms/scale_my_students.py", "MyStudentsScale.make_teacher"): "saves "
    "a teacher (a scale fixture)",
    ("classrooms/views.py", "CourseViewSet.direct_add_student"): "a "
    "serializer creating a student",
    ("classrooms/views.py", "SchoolViewSet.create_with_admin"): "a serializer "
    "creating a school and its admin",
    ("classrooms/views.py", "SessionViewSet._save_session"): "a serializer "
    "saving a session",
}


def _production_files():
    base = Path(settings.BASE_DIR)
    for path in sorted(base.rglob("*.py")):
        relative = path.relative_to(base).as_posix()
        parts = relative.split("/")
        if (
            parts[0] in {"docs", "scripts", "node_modules", "static", "media"}
            or "migrations" in parts
            or parts[-1].startswith("tests")
            or "tests" in parts
            or parts[-1].startswith("settings_")
            or any(part.startswith(".") for part in parts)
        ):
            continue
        yield relative, path


def _module_globals(relative):
    name = relative[:-3].replace("/", ".")
    try:
        return vars(importlib.import_module(name))
    except Exception:  # noqa: BLE001 - an unimportable file resolves nothing
        return {}


def _names(node, module):
    """The field names in `node` (a list/tuple of strings, starred named
    constants, or a named constant), or None when they cannot be known."""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        names = set()
        for element in node.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                names.add(element.value)
            elif isinstance(element, ast.Starred):
                inner = _names(element.value, module)
                if inner is None:
                    return None
                names |= inner
            else:
                return None
        return names
    if isinstance(node, ast.Name):
        value = module().get(node.id)
        if isinstance(value, (list, tuple, set, frozenset)) and all(
            isinstance(item, str) for item in value
        ):
            return set(value)
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    return None


def writes(relative, source):
    """[(enclosing function, line, how)] of every write naming a watched
    column (or one whose columns cannot be known)."""
    cache = {}

    def module():
        if "g" not in cache:
            cache["g"] = _module_globals(relative)
        return cache["g"]

    # A write whose columns cannot be read from the code (a full-row save,
    # a field list built at run time) counts only in a module that names
    # the submission model; a write that names a watched column counts
    # everywhere.
    imports_submission = "StudentSubmission" in source
    found = []

    def visit(node, stack):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack = stack + [node.name]
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None))
            == "record_bulk"
            and {k.arg for k in node.keywords} & (WATCHED | {None})
        ):
            found.append((".".join(stack) or "<module>", node.lineno, "record_bulk"))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            where = ".".join(stack) or "<module>"
            keywords = {k.arg: k.value for k in node.keywords}
            if attr == "save":
                if "update_fields" in keywords:
                    names = _names(keywords["update_fields"], module)
                    if (names is None and imports_submission) or (
                        names is not None and names & WATCHED
                    ):
                        found.append((where, node.lineno, "save(update_fields)"))
                elif imports_submission and not node.args:
                    found.append((where, node.lineno, "save()"))
            elif attr == "update" and node.keywords:
                if (None in keywords and imports_submission) or (
                    set(keywords) & WATCHED
                ):
                    found.append((where, node.lineno, ".update()"))
            elif attr == "bulk_update":
                fields = keywords.get("fields")
                if fields is None and len(node.args) > 1:
                    fields = node.args[1]
                names = _names(fields, module) if fields is not None else None
                if (names is None and imports_submission) or (
                    names is not None and names & WATCHED
                ):
                    found.append((where, node.lineno, "bulk_update"))
        for child in ast.iter_child_nodes(node):
            visit(child, stack)

    visit(ast.parse(source), [])
    return found


def _scan():
    hits = {}
    for relative, path in _production_files():
        source = path.read_text(encoding="utf-8")
        if not any(
            word in source
            for word in ("save(", ".update(", "bulk_update", "record_bulk")
        ):
            continue
        for where, line, how in writes(relative, source):
            hits.setdefault((relative, where), []).append((line, how))
    return hits


class EveryResultWriterIsDecidedTest(SimpleTestCase):
    def test_every_write_of_a_result_column_is_a_recorder_or_a_named_no_entry(
        self,
    ):
        unknown = {
            key: lines
            for key, lines in _scan().items()
            if key not in RECORDERS and key not in NO_ENTRY
        }
        self.assertEqual(
            unknown,
            {},
            "A write of a result column that neither records the grade it "
            "replaces (students/grade_history.py) nor is named in NO_ENTRY "
            "with the reason it replaces no result.",
        )

    def test_every_named_site_still_writes(self):
        found = set(_scan())
        stale = sorted((set(RECORDERS) | set(NO_ENTRY)) - found)
        self.assertEqual(stale, [], "a named site no longer writes: remove it")


PLANTED = """
from students.models import StudentSubmission

def by_fields(row):
    row.save(update_fields=["score", "answers"])

def by_constant(row):
    row.save(update_fields=[*HELD_RESULT_FIELDS])

def by_unknown_list(row, fields):
    row.save(update_fields=fields)

def by_full_save(row):
    row.save()

def by_update(rows):
    rows.update(feedback={})

def by_update_spread(rows, changes):
    rows.update(**changes)

def by_bulk_update(rows):
    StudentSubmission.objects.bulk_update(rows, ["formatted_grade"])

def by_record_bulk(rows):
    history.record_bulk(rows, pending_result=None)

def not_a_result(row):
    row.save(update_fields=["answers", "extraction_confidence"])
    row.objects.update(grading_state="DONE")
"""


class TheScanFindsEveryFormTest(SimpleTestCase):
    """The guard's own check (one planted module, every write form)."""

    def test_each_form_of_write_is_found_and_a_harmless_one_is_not(self):
        found = {where for where, _, _ in writes("students/services.py", PLANTED)}
        self.assertEqual(
            found,
            {
                "by_fields",
                "by_constant",
                "by_unknown_list",
                "by_full_save",
                "by_update",
                "by_update_spread",
                "by_bulk_update",
                "by_record_bulk",
            },
        )
