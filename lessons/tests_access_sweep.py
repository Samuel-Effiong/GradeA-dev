"""D/F2 plan §9 sweep guard: no filtering on department outside the access
modules.

Who may read or change a lesson is decided in `lessons.access` alone (which
asks `departments.access`). This test fails when any other non-test module in
`lessons/` filters a query on a department (a `department...` keyword in
`filter`, `exclude`, `get` and friends, or in a `Q(...)`), or names
`DepartmentMembership` or `departments.models`.

A place that legitimately does so must be listed in ALLOWED with its reason;
the list is checked for entries that no longer match, so it cannot rot.
"""

import ast
from pathlib import Path

from django.test import SimpleTestCase

LESSONS = Path(__file__).resolve().parent

#: The access module: the one place the rule lives.
ACCESS_MODULES = {"access.py"}

#: (file, enclosing function or class) -> why it may filter on a department.
ALLOWED = {
    # F1's department registry (BE-F-12): the department delete counts, moves
    # or deletes the department's lessons; F1 has already checked the caller.
    ("service.py", "count_department_lessons"): "registry count",
    ("service.py", "move_department_lessons"): "registry move",
    ("service.py", "delete_department_lessons"): "registry delete",
    # The owner check constraint (exactly one owner); a schema rule, not a read.
    ("models.py", "Meta"): "owner check constraint",
}

QUERY_METHODS = {
    "filter",
    "exclude",
    "get",
    "get_or_create",
    "update_or_create",
    "Q",
}
NAMES = ("DepartmentMembership", "departments.models")


def _department_keyword(call):
    return any(
        kw.arg and (kw.arg == "department" or kw.arg.startswith("department_"))
        for kw in call.keywords
    )


def _called_name(call):
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def offenders_in(source, filename):
    """(file, enclosing name, line) for each department filter in `source`."""
    found = []
    for needle in NAMES:
        if needle in source:
            found.append((filename, needle, 0))

    def visit(node, enclosing):
        for child in ast.iter_child_nodes(node):
            name = enclosing
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = child.name
            if (
                isinstance(child, ast.Call)
                and _called_name(child) in QUERY_METHODS
                and _department_keyword(child)
            ):
                found.append((filename, enclosing, child.lineno))
            visit(child, name)

    visit(ast.parse(source), None)
    return found


def lesson_sources():
    for path in sorted(LESSONS.glob("*.py")):
        if path.name.startswith("tests") or path.name in ACCESS_MODULES:
            continue
        yield path.name, path.read_text()


class AccessSweepTests(SimpleTestCase):
    def test_no_filtering_on_department_outside_the_access_modules(self):
        offenders = []
        used = set()
        for filename, source in lesson_sources():
            for file, enclosing, line in offenders_in(source, filename):
                if (file, enclosing) in ALLOWED:
                    used.add((file, enclosing))
                else:
                    offenders.append(f"lessons/{file}:{line} in {enclosing}")
        self.assertEqual(offenders, [])
        self.assertEqual(set(ALLOWED) - used, set(), "stale ALLOWED entries")

    def test_the_guard_fires_on_each_shape(self):
        # Positive control: each shape a view or service could slip in.
        planted = (
            "def view(user, d):\n"
            "    Lesson.objects.filter(department=d)\n"
            "    Lesson.objects.exclude(department_id__in=[d.pk])\n"
            "    Lesson.objects.get(pk=1, department_id=d.pk)\n"
            "    Lesson.objects.filter(Q(department__school=d.school))\n"
            "from departments.models import DepartmentMembership\n"
        )
        found = offenders_in(planted, "planted.py")
        lines = sorted(line for _, _, line in found if line)
        self.assertEqual(lines, [2, 3, 4, 5])
        self.assertEqual(
            sorted(enclosing for _, enclosing, line in found if not line),
            sorted(NAMES),
        )
        # A keyword that only names a department (not a filter) is fine.
        self.assertEqual(
            offenders_in("def f(d):\n    start(user, department=d)\n", "x.py"), []
        )
