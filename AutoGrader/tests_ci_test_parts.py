"""CI runs the tests in two jobs side by side (owner 1B, 2026-12-03), each
from its label file in .github/test-parts/. This guard fails when an app
with tests is in neither part or in both, or a label is not an app, so no
test is skipped and none runs twice.

"An app with tests" is found the way the test runner's discovery finds
tests: a top-level package (it has __init__.py), and in it any test*.py
reachable through packages.

    python manage.py test AutoGrader.tests_ci_test_parts
"""

import fnmatch
import os
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parent.parent
PARTS = ROOT / ".github" / "test-parts"
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"


def part_labels(path):
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def has_tests(package):
    for directory, subdirs, files in os.walk(package):
        # Discovery only descends into packages.
        subdirs[:] = [
            d for d in subdirs if (Path(directory, d) / "__init__.py").exists()
        ]
        if any(fnmatch.fnmatch(name, "test*.py") for name in files):
            return True
    return False


def apps_with_tests():
    return {
        p.name
        for p in ROOT.iterdir()
        if p.is_dir() and (p / "__init__.py").exists() and has_tests(p)
    }


class TestPartsGuard(SimpleTestCase):
    def setUp(self):
        self.files = sorted(PARTS.glob("*.txt"))
        self.parts = {f.stem: part_labels(f) for f in self.files}

    def test_there_are_two_parts(self):
        self.assertEqual(sorted(self.parts), ["1", "2"])

    def test_no_label_is_in_both_parts(self):
        one, two = set(self.parts["1"]), set(self.parts["2"])
        self.assertEqual(one & two, set())
        for name, labels in self.parts.items():
            self.assertEqual(len(labels), len(set(labels)), f"part {name} repeats")

    def test_every_app_with_tests_is_in_a_part(self):
        listed = set(self.parts["1"]) | set(self.parts["2"])
        self.assertEqual(
            apps_with_tests() - listed,
            set(),
            "add these apps to one of .github/test-parts/*.txt",
        )

    def test_every_label_is_an_app_with_tests(self):
        listed = set(self.parts["1"]) | set(self.parts["2"])
        self.assertEqual(listed - apps_with_tests(), set())

    def test_the_workflow_runs_each_part_from_its_file(self):
        text = WORKFLOW.read_text()
        self.assertIn(".github/test-parts/${{ matrix.part }}.txt", text)
        matrix = re.search(r"part:\s*\[([^\]]*)\]", text)
        assert matrix is not None, "tests.yml has no matrix of parts"
        self.assertEqual(
            sorted(p.strip().strip("'\"") for p in matrix.group(1).split(",")),
            sorted(self.parts),
        )
