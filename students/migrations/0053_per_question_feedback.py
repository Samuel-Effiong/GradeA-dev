"""
Owner, 2026-12-15 (3A, point 5 A): existing feedback in the per-question
shape, with no AI.

Forward, for each paper's formatted grade and its held result's
(pending_result["formatted_grade"]):
- each top-level `strengths` / `areas_for_improvement` line goes to the
  question its "Question N" / "QN" prefix names, the prefix removed, in that
  question's own list of the same name;
- a line naming several questions, a question the paper's breakdown does
  not have, or no question goes to `general_feedback`, as written;
- each question gets `student_answer` from the stored grading's
  question_evaluations by question number (the held result's from the
  held grading); a question with no matching evaluation gets no key.
The top-level lists stay as they are (4A: still sent until the frontend has
switched), and so does everything else: formatted_at, numbers, weaknesses,
every other column.

Left alone: text that is not a Python literal of a dictionary, over the size
limit, or without a breakdown (the reader's rule,
students/feedback_projection.read_formatted_grade), and a formatted grade
that already has `general_feedback` (a second run, or one written by the
new code).

Back: every formatted grade with `general_feedback` loses it and its
questions' strengths, areas_for_improvement and student_answer. A
per-question `strengths` list that was there before goes too (three beta
papers hold empty ones; accepted in the plan).

The split rule is a frozen copy of students/question_feedback.py, so a later
change there does not change what this did. Queryset updates: no signals.
Read in batches, each row written in its own short transaction
(atomic = False), as 0052.
"""

import ast
import copy
import logging
import re

from django.db import migrations, transaction

logger = logging.getLogger(__name__)

BATCH_SIZE = 200
MAX_CHARACTERS = 500_000
BREAKDOWN = "question_by_question_breakdown"
GENERAL = "general_feedback"
LISTS = ("strengths", "areas_for_improvement")
ANSWER = "student_answer"

_SEVERAL = re.compile(
    r"^\W*(?:questions\b|q(?:uestion)?\s*\d+\s*(?:[-–—,&/]|and\b|to\b)\s*"
    r"(?:q(?:uestion)?\s*)?\d)",
    re.IGNORECASE,
)
_ONE = re.compile(
    r"^\W*q(?:uestion)?\s*(\d+)\s*\**\s*(?:[:.\-–—)]\s*|\s+)",
    re.IGNORECASE,
)


def _key(value):
    text = str(value).strip()
    return str(int(text)) if text.isdigit() else text


def _question_of(line):
    if not isinstance(line, str) or _SEVERAL.match(line):
        return None, line
    found = _ONE.match(line)
    if not found:
        return None, line
    return _key(found.group(1)), line[found.end() :].strip()


def _read(stored):
    if isinstance(stored, str):
        if len(stored) > MAX_CHARACTERS:
            return None
        try:
            stored = ast.literal_eval(stored)
        except Exception:  # noqa: BLE001 - every failure to read is "nothing"
            return None
    if not isinstance(stored, dict) or not isinstance(stored.get(BREAKDOWN), list):
        return None
    return stored


def _answers(feedback):
    evaluations = (
        feedback.get("question_evaluations") if isinstance(feedback, dict) else None
    )
    answers = {}
    for ev in evaluations if isinstance(evaluations, list) else []:
        if isinstance(ev, dict) and ANSWER in ev:
            answers.setdefault(_key(ev.get("question_number")), ev[ANSWER])
    return answers


def _moved(stored, feedback):
    """`stored` in the per-question shape, in its own form, or None."""
    formatted = _read(stored)
    if formatted is None or GENERAL in formatted:
        return None
    formatted = copy.deepcopy(formatted)
    answers = _answers(feedback)
    entries = [entry for entry in formatted[BREAKDOWN] if isinstance(entry, dict)]
    by_number: dict = {}
    for entry in entries:
        number = _key(entry.get("question_number"))
        by_number.setdefault(number, entry)
        for name in LISTS:
            if not isinstance(entry.get(name), list):
                entry[name] = []
        if number in answers:
            entry[ANSWER] = answers[number]
    general: dict = {name: [] for name in LISTS}
    for name in LISTS:
        lines = formatted.get(name)
        for line in lines if isinstance(lines, list) else []:
            number, rest = _question_of(line)
            if number in by_number and rest:
                by_number[number][name].append(rest)
            else:
                general[name].append(line)
    formatted[GENERAL] = general
    return formatted if isinstance(stored, dict) else str(formatted)


def _unmoved(stored, feedback=None):
    formatted = _read(stored)
    if formatted is None or GENERAL not in formatted:
        return None
    formatted = copy.deepcopy(formatted)
    del formatted[GENERAL]
    for entry in formatted[BREAKDOWN]:
        if isinstance(entry, dict):
            for name in (*LISTS, ANSWER):
                entry.pop(name, None)
    return formatted if isinstance(stored, dict) else str(formatted)


def _columns(row, change):
    columns = {}
    text = change(row.formatted_grade, row.feedback)
    if text is not None:
        columns["formatted_grade"] = text
    held = row.pending_result
    if isinstance(held, dict) and "formatted_grade" in held:
        worded = change(held["formatted_grade"], held.get("feedback"))
        if worded is not None:
            columns["pending_result"] = {**held, "formatted_grade": worded}
    return columns or None


def _change(apps, schema_editor, change):
    alias = schema_editor.connection.alias
    rows = apps.get_model("students", "StudentSubmission").objects.using(alias)
    chosen = rows.order_by("pk").only(
        "pk", "formatted_grade", "feedback", "pending_result"
    )
    changed, last = 0, None
    while True:
        page = chosen if last is None else chosen.filter(pk__gt=last)
        batch = list(page[:BATCH_SIZE])
        if not batch:
            return changed
        last = batch[-1].pk
        for pk in [row.pk for row in batch if _columns(row, change) is not None]:
            with transaction.atomic(using=alias):
                row = chosen.select_for_update().filter(pk=pk).first()
                columns = row and _columns(row, change)
                if columns:
                    changed += rows.filter(pk=pk).update(**columns)


def move_feedback(apps, schema_editor):
    changed = _change(apps, schema_editor, _moved)
    logger.info("Per-question feedback: %s paper(s) moved", changed)


def unmove_feedback(apps, schema_editor):
    changed = _change(apps, schema_editor, _unmoved)
    logger.info("Per-question feedback: %s paper(s) moved back", changed)


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ("students", "0052_flag_teacher_score_mismatch"),
    ]

    operations = [
        migrations.RunPython(move_feedback, unmove_feedback),
    ]
