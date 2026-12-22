"""Each question's own feedback in the formatted grade (owner, 2026-12-15).

The formatter (ai_processor/GRADE_FORMATTER_3.txt) writes `strengths` and
`areas_for_improvement` inside each question_by_question_breakdown entry,
so a page reads Q1 (answer, strengths, areas for improvement), then Q2
(2A). A line about no single question of the paper goes in
`general_feedback`. Since 2026-12-21 the formatter writes that block itself:
patterns that repeat over two or more named questions, at most
MAX_GENERAL_ITEMS per list (kept here too).

The old top-level `strengths` / `areas_for_improvement` lists, one
"Question N: ..." line each, are still sent until the frontend has switched
(4A). They are rebuilt here from the per-question lists, so the two can
never disagree. A reply that has no per-question lists (an older prompt's)
is split by each line's "Question N" / "QN" prefix: the same rule as the
data migration students/0053_per_question_feedback (3A), which keeps its
own frozen copy of it.

Pure: no database, no AI.
"""

import copy
import re

BREAKDOWN = "question_by_question_breakdown"
GENERAL = "general_feedback"
LISTS = ("strengths", "areas_for_improvement")
#: The most lines kept in each list of the AI's general_feedback block
#: (SM, 2026-12-21). The prompt asks for at most 3; this holds it to that.
MAX_GENERAL_ITEMS = 3

#: "Questions 1, 2", "Q1–Q3", "Question 1 and 2", "Questions 1-10": a line
#: about several questions. It goes to the general block.
_SEVERAL = re.compile(
    r"^\W*(?:questions\b|q(?:uestion)?\s*\d+\s*(?:[-–—,&/]|and\b|to\b)\s*"
    r"(?:q(?:uestion)?\s*)?\d)",
    re.IGNORECASE,
)
#: "Question 1:", "**Question 2**:", "Q2 -", "Q1:", "question 2." and the
#: number it names. What follows the prefix is the line as moved.
_ONE = re.compile(
    r"^\W*q(?:uestion)?\s*(\d+)\s*\**\s*(?:[:.\-–—)]\s*|\s+)",
    re.IGNORECASE,
)


def number_key(value):
    """A question number as text for matching: 3 and "3" are one question."""
    text = str(value).strip()
    return str(int(text)) if text.isdigit() else text


def question_of(line):
    """(the question number named by `line`'s prefix, the line without it),
    or (None, line) for a line about no single question."""
    if not isinstance(line, str) or _SEVERAL.match(line):
        return None, line
    found = _ONE.match(line)
    if not found:
        return None, line
    return number_key(found.group(1)), line[found.end() :].strip()


def _entries(formatted):
    breakdown = formatted.get(BREAKDOWN)
    if not isinstance(breakdown, list):
        return None
    return [entry for entry in breakdown if isinstance(entry, dict)]


def _split(formatted, entries):
    """Each top-level line into the list of the question it names."""
    by_number: dict = {}
    for entry in entries:
        by_number.setdefault(number_key(entry.get("question_number")), entry)
        for name in LISTS:
            if not isinstance(entry.get(name), list):
                entry[name] = []
    general: dict = {name: [] for name in LISTS}
    for name in LISTS:
        lines = formatted.get(name)
        for line in lines if isinstance(lines, list) else []:
            number, rest = question_of(line)
            if number in by_number and rest:
                by_number[number][name].append(rest)
            else:
                general[name].append(line)
    return general


def with_question_feedback(formatted):
    """A formatter's reply in the per-question shape, with the old
    top-level lists rebuilt from it. Anything else is returned as given."""
    if not isinstance(formatted, dict):
        return formatted
    entries = _entries(formatted)
    if entries is None:
        return formatted
    formatted = copy.deepcopy(formatted)
    entries = _entries(formatted) or []
    if any(isinstance(entry.get(name), list) for entry in entries for name in LISTS):
        for entry in entries:
            for name in LISTS:
                if not isinstance(entry.get(name), list):
                    entry[name] = []
        general = formatted.get(GENERAL)
        if not isinstance(general, dict):
            general = {}
        # The AI's own block: at most MAX_GENERAL_ITEMS lines per list,
        # whatever count it sends (SM, 2026-12-21).
        general = {
            name: (
                general[name][:MAX_GENERAL_ITEMS]
                if isinstance(general.get(name), list)
                else []
            )
            for name in LISTS
        }
    else:
        general = _split(formatted, entries)
    formatted[GENERAL] = general
    for name in LISTS:
        formatted[name] = [
            f"Question {entry.get('question_number')}: {line}"
            for entry in entries
            for line in entry[name]
        ] + list(general[name])
    return formatted
