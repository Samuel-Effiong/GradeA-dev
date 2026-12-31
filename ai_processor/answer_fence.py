"""The student-answer fence cannot be closed from inside (owner, 2026-12-31).

Grading sends a student's answers as JSON between
`<untrusted_student_answers>` and `</untrusted_student_answers>`. json.dumps
escapes neither "<" nor "/", so an answer that typed the closing tag ended the
fence early, and what followed read as instructions.

`escape_fence_tag` writes that tag, wherever it stands in the JSON, as JSON
escapes ("<" becomes "\\u003c"). It is the same JSON value, so the student's
words do not change: the model decodes the escapes, and a quote it returns is
decoded again when its reply is parsed, so it still matches the answer.

* It is not `fence.neutralize_markers`, which replaces text (">>>" becomes
  ")))"). That is right for a lesson and wrong for an answer: the grader's
  quotes must match the student's words exactly.
* It is not a random tag name per call: that would change every grading prompt,
  so nothing after the tag could be cached and every recording would need a new
  key. Here a paper without the tag is sent byte for byte as before.

The tag is found as `fence` finds its markers: in any case, with spaces, line
breaks, underscores, hyphens, dots or colons between its words (or none), in
full-width or look-alike letters, and with invisible characters left out. The
name alone counts too. A tag split across two answers never joins, because the
JSON between them stays.
"""

import json
import re
import unicodedata
from functools import lru_cache

from .fence import _SEP, _detected

#: The tag, with the brackets and slash beside its name when they are there.
_TAG = re.compile(
    rf"(?:<[\s/]*)?UNTRUSTED{_SEP}STUDENT{_SEP}ANSWERS(?:\s*/?\s*>)?", re.IGNORECASE
)
#: One character of JSON text: a surrogate pair, an escape, or itself.
_UNIT = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[0-9a-fA-F]{4}|\\.|.",
    re.DOTALL,
)


@lru_cache(maxsize=4096)
def _seen(unit):
    """`unit` as matching sees it: "" for an invisible character."""
    if len(unit) > 1:
        try:
            unit = json.loads('"' + unit + '"')
        except ValueError:  # not JSON: read as it stands
            pass
    return "".join(_detected(c) for c in unit if unicodedata.category(c) != "Cf")


def escape_fence_tag(payload):
    """`payload` (JSON text) with every student-answer tag inside it written
    as JSON escapes: the same value, and no tag to read."""
    units = _UNIT.findall(payload)
    view, owners = [], []
    for index, unit in enumerate(units):
        for seen in _seen(unit):
            view.append(seen)
            owners.append(index)
    for match in _TAG.finditer("".join(view)):
        for index in range(owners[match.start()], owners[match.end() - 1] + 1):
            units[index] = _escaped(units[index])
    return "".join(units)


def _escaped(unit):
    """One character as a \\uXXXX escape; what is already an escape stays."""
    if len(unit) > 1:
        return unit
    if unit.isascii():
        return f"\\u{ord(unit):04x}"
    return json.dumps(unit)[1:-1]
