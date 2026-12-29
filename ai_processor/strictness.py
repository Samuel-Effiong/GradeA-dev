"""How strictly a paper is marked (Epic I-2 push 2; BE-I-01, BE-I-02,
BE-I-06; owner Q7 A, 2026-12-23).

Three levels. Standard is today's marking: it adds nothing to the prompt,
so the grading prompt stays byte-identical. Lenient and Strict add one
block, placed after the grading rules and before the teacher's own
instructions. They change only how partial credit and close calls are
judged. They never change the deterministic objective path, the evidence
rules or the arithmetic.

The texts live here, in code, and change only through a reviewed release
(BE-I-06). Each level's version is the level, a colon and a short hash of
its text; it is part of the saved-answer key (ai_processor/grading_cache.py)
and is recorded on the grade's label, so a changed text is never mistaken
for the old one.

Which level a run uses is decided once, at its start
(students/strictness.py): the request, then the assignment, the course and
the course teacher's default; the system default is Standard.

No students import: ai_processor stays free of the students app.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TypeGuard

from django.db import models


class Strictness(models.TextChoices):
    LENIENT = "lenient", "Lenient"
    STANDARD = "standard", "Standard"
    STRICT = "strict", "Strict"


class StrictnessSource(models.TextChoices):
    """Where a run's level came from, most specific first."""

    REQUEST = "request", "Request"
    ASSIGNMENT = "assignment", "Assignment"
    COURSE = "course", "Course"
    TEACHER_DEFAULT = "teacher_default", "Teacher default"
    SYSTEM_DEFAULT = "system_default", "System default"


SYSTEM_DEFAULT = Strictness.STANDARD

#: The database default of the two label columns this push adds, on rows
#: graded before it (and the history entries copied from them).
UNRECORDED = "unrecorded"

_SHARED = (
    "This changes only how partial credit and close calls are judged. It "
    "never changes the evidence rules, the objective questions (still full "
    "points or zero) or the arithmetic.\n"
)

#: The instruction block of each level. Standard adds nothing.
#: Third wording, approved 2026-12-28 under the owner's standing Epic I
#: approval. The first (W3, 2026-12-27) acted only on answers the AI called
#: "between two levels" (4 of 804 judgments). The second told the AI to pick
#: a level and then move it one step; in the paid re-run it wrote "lowered"
#: 45 times while only 12 answers ended below Standard, because it started
#: from a different first pick. This one is a rule for choosing the level
#: itself, with its result stated.
TEXTS = {
    Strictness.LENIENT: (
        "### Marking strictness: Lenient (chosen by the teacher)\n"
        + _SHARED
        + "For this run, the Lenient rule below replaces the Borderline Rule. "
        "Apply it to every non-objective answer. Award the highest level "
        "whose substance the answer shows: the correct idea, method or "
        "result. Do not hold an answer at a lower level only because of "
        "completeness, shown working, units, notation or wording. This "
        "raises an answer by one level at most. A wrong fact, method or "
        "result, a missing core idea, a blank or an off-question answer "
        "gains nothing; fluent or confident writing is not evidence. State "
        "'Lenient rule: substance meets the level' or 'Lenient rule: no "
        "change, because ...'. Never award a level the evidence does not "
        "support.\n"
    ),
    Strictness.STANDARD: "",
    Strictness.STRICT: (
        "### Marking strictness: Strict (chosen by the teacher)\n"
        + _SHARED
        + "For this run, the Strict rule below replaces the Borderline Rule. "
        "Apply it to every non-objective answer. Award a level only when the "
        "answer meets every part of that level's description in full. Where "
        "any part is missing, wrong, unsupported or not shown, award the next "
        "level below the one it otherwise fits. Do this once per answer; "
        "never drop more than one level. Spelling slips never lower a level. "
        "A complete, correct answer always keeps the top level. State "
        "'Strict rule: every part met' or 'Strict rule: one level below, "
        "because ...'. Be precise, never harsh.\n"
    ),
}

#: Characters of the text's hash kept in a version.
VERSION_HASH_LENGTH = 12


def version(level) -> str:
    """`<level>:<hash of its text>`. No "@" (audit metadata drops it)."""
    text = TEXTS[Strictness(level)]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:VERSION_HASH_LENGTH]
    return f"{Strictness(level).value}:{digest}"


def block(level) -> str:
    """What the level adds to the grading system prompt: nothing for
    Standard."""
    text = TEXTS[Strictness(level)]
    return f"\n\n{text}" if text else ""


@dataclass(frozen=True)
class Resolved:
    """A run's level and where it came from, fixed at the run's start."""

    level: str = SYSTEM_DEFAULT.value
    source: str = StrictnessSource.SYSTEM_DEFAULT.value

    @property
    def version(self) -> str:
        return version(self.level)

    def block(self) -> str:
        return block(self.level)


def is_level(value) -> TypeGuard[str]:
    return isinstance(value, str) and value in Strictness.values
