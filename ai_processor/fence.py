"""Untrusted text inside a prompt's data fence (plan
team/PLAN_C3_E4_2026-12-03.md §3.8 (a); owner 2026-12-03: "every cautionary
measure, the uploaded lesson may contain dangerous content, commands or
prompts").

Lesson generation fences the teacher's material between
`<<<TEACHER DATA START>>>` and `<<<TEACHER DATA END>>>`; assignment
generation fences the teacher's instruction between `>>> USER PROMPT START`
and `>>> USER PROMPT END`, and (E4) a reference lesson between
`<<<LESSON DATA START>>>` and `<<<LESSON DATA END>>>`. Text that carries one
of those markers could close its fence early and have what follows read as
instructions. `neutralize_markers` runs on every piece of teacher- or
lesson-supplied text before it goes into a message, so no such text can
rebuild a marker:

1. Any run of three or more `<` or `>` becomes `‹` / `›` (one for one), so
   no marker's brackets survive, whatever its words.
2. The marker words (TEACHER DATA, LESSON DATA, USER PROMPT, then START or
   END), in any case, with any spaces, line breaks, underscores, hyphens,
   dots or colons between them (or none), become NEUTRAL.
3. Matching runs on a detection copy of the text: each character in its
   NFKC form (so full-width or look-alike brackets and letters match) and
   format characters (zero-width spaces and joiners) left out. Only the
   matched spans of the original are replaced; everything else is sent as
   the teacher wrote it, so NFKC never changes a lesson ("x²" stays "x²").

Look-alike letters NFKC does not fold (a Cyrillic "Е" in "TЕACHER") are
not word-matched; that is accepted, because rule 1 still breaks the
brackets, and a marker is only read as one with them.

Ordinary text has none of these and passes through unchanged. NEUTRAL is
read by the model only; it is not user-facing wording.
"""

import re
import unicodedata

NEUTRAL = "[marker removed]"

_SEP = r"[\s_\-.:]*"
_WORDS = re.compile(
    r"\b(?:TEACHER"
    + _SEP
    + r"DATA|LESSON"
    + _SEP
    + r"DATA|USER"
    + _SEP
    + r"PROMPT)"
    + _SEP
    + r"(?:START|END)\b",
    re.IGNORECASE,
)
_BRACKETS = re.compile(r"[<>]{3,}")
_SWAP = {"<": "‹", ">": "›"}


def _detection_view(text):
    """The text as matching sees it, and for each of its characters the
    index of the original character it came from."""
    chars, owners = [], []
    for index, character in enumerate(text):
        if unicodedata.category(character) == "Cf":
            continue
        for normal in unicodedata.normalize("NFKC", character):
            chars.append(normal)
            owners.append(index)
    return "".join(chars), owners


def _spans(view, owners):
    found = []
    for kind, pattern in (("word", _WORDS), ("bracket", _BRACKETS)):
        for match in pattern.finditer(view):
            start = owners[match.start()]
            end = owners[match.end() - 1] + 1
            found.append([start, end, kind])
    found.sort()
    merged: list = []
    for span in found:
        if merged and span[0] < merged[-1][1]:
            last = merged[-1]
            last[1] = max(last[1], span[1])
            if span[2] == "word":
                last[2] = "word"
        else:
            merged.append(span)
    return merged


def _bracket_swap(original):
    out = []
    for character in original:
        normal = unicodedata.normalize("NFKC", character)
        out.append(_SWAP.get(normal, character) if len(normal) == 1 else character)
    return "".join(out)


def neutralize_markers(text):
    """`text` with no fence marker left (see the module docstring); any
    value that is not a non-empty string is returned as it is."""
    if not isinstance(text, str) or not text:
        return text
    view, owners = _detection_view(text)
    spans = _spans(view, owners)
    if not spans:
        return text
    pieces, cursor = [], 0
    for start, end, kind in spans:
        pieces.append(text[cursor:start])
        original = text[start:end]
        pieces.append(NEUTRAL if kind == "word" else _bracket_swap(original))
        cursor = end
    pieces.append(text[cursor:])
    result = "".join(pieces)
    # A swap or a removal can leave a new run next to its neighbors (for
    # example "<<" + "<" split by a zero-width space); run again until stable.
    return result if result == text else neutralize_markers(result)
