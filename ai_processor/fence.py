"""Untrusted text inside a prompt's data fence (plan
team/PLAN_C3_E4_2026-12-03.md §3.8 (a); owner 2026-12-03: "every cautionary
measure, the uploaded lesson may contain dangerous content, commands or
prompts").

Lesson generation fences the teacher's material between
`<<<TEACHER DATA START>>>` and `<<<TEACHER DATA END>>>`; assignment
generation fences the teacher's instruction between `>>> USER PROMPT START`
and `>>> USER PROMPT END`, (E4) a reference lesson between
`<<<LESSON DATA START>>>` and `<<<LESSON DATA END>>>`, and a fetched web page
inside `<untrusted_external_content>` tags; the dashboard chats put their
figures inside `<untrusted_context_data>` and the question inside
`<untrusted_user_question>` (Epic H). Text that carries one of those markers
could close its fence early and have what follows read as instructions.
`neutralize_markers` runs on every piece of teacher-, lesson- or page-supplied
text before it goes into a message, so no such text can rebuild a marker:

1. Any run of three or more brackets becomes "(" / ")" (one for one), so no
   marker's brackets survive, whatever its words. A bracket is `<` or `>`,
   anything NFKC folds to one (full-width), or an angle quote or angle
   bracket the model reads like one: ‹ › « » ≪ ≫ 〈 〉 ⟨ ⟩ ❮ ❯ ˂ ˃ (SM S2,
   2026-12-03). The parentheses are outside that set, so the output never
   holds a run itself, and a second pass changes nothing.
2. The marker words (TEACHER DATA, LESSON DATA, USER PROMPT, then START or
   END), and the wrappers' tag names (untrusted_external_content, SM S3;
   untrusted_context_data, untrusted_user_question), in any case, with any spaces, line breaks, underscores, hyphens,
   dots or colons between them (or none), become NEUTRAL. A letter or digit
   right next to them stops the match; an underscore does not.
3. Matching runs on a detection copy of the text: each character in its
   NFKC form (so full-width brackets and letters match), common Cyrillic and
   Greek letters that look like Latin ones read as those (SM S2: "TЕACHER"
   with a Cyrillic Е matches), and format characters (zero-width spaces and
   joiners) left out. Only the matched spans of the original are replaced;
   everything else is sent as written, so neither NFKC nor the look-alike
   fold ever changes a lesson ("x²" stays "x²"; Russian and Greek text stay
   as they are).

Ordinary text has none of these and passes through unchanged. The fence
changes only what the model reads, never what is saved (SM S1). NEUTRAL is
read by the model only; it is not user-facing wording.
"""

import re
import unicodedata

NEUTRAL = "[marker removed]"

_SEP = r"[\s_\-.:]*"
_WORDS = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    rf"(?:TEACHER{_SEP}DATA|LESSON{_SEP}DATA|USER{_SEP}PROMPT){_SEP}(?:START|END)"
    rf"|UNTRUSTED{_SEP}(?:EXTERNAL{_SEP}CONTENT|CONTEXT{_SEP}DATA|USER{_SEP}QUESTION)"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BRACKETS = re.compile(r"[<>]{3,}")
#: Angle quotes and brackets read like < or > (the detection view only).
_ANGLES: dict[str, str] = {
    **dict.fromkeys("‹«≪〈⟨❮˂ᐸ❬", "<"),
    **dict.fromkeys("›»≫〉⟩❯˃ᐳ❭", ">"),
}
#: Cyrillic and Greek letters that look like Latin ones (the detection view
#: only): Cyrillic capitals and small letters, then Greek ones.
_LOOKALIKES: dict[str, str] = dict(
    zip(
        "АВЕЅІЈКМНОРСТХУ" "аеѕіјкорсхт" "ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ" "αεικνορτυχ",
        "ABESIJKMHOPCTXY" "aesijkopcxt" "ABEZHIKMNOPTYX" "aeikvoptux",
        strict=True,
    )
)
_SWAP: dict[str, str] = {"<": "(", ">": ")"}


def _detected(character):
    """`character` as matching sees it (one or more characters)."""
    seen = (_ANGLES.get(c, c) for c in unicodedata.normalize("NFKC", character))
    return "".join(_LOOKALIKES.get(c, c) for c in seen)


def _detection_view(text):
    """The text as matching sees it, and for each of its characters the
    index of the original character it came from."""
    chars, owners = [], []
    for index, character in enumerate(text):
        if unicodedata.category(character) == "Cf":
            continue
        for seen in _detected(character):
            chars.append(seen)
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
        seen = _detected(character)
        out.append(_SWAP.get(seen, character) if len(seen) == 1 else character)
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
    # A removal can leave a new run next to its neighbors (for example "<<"
    # and "<" either side of a removed word); run again until stable.
    return result if result == text else neutralize_markers(result)
