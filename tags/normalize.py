"""Epic C1, FR-C-08: the one rule that decides when two tag names are the
same tag (plan 11 §3.2), with the owner's D5 ruling of 2026-11-06.

1. Unicode NFKC: full-width letters, ligatures and compatibility forms
   become their plain form ("Ｆｒａｃｔｉｏｎｓ" is "Fractions").
2. Every whitespace character, a whitespace control (tab, newline, CR)
   included, becomes a space.
3. Every other character is looked up in CHARACTER_RULES by its Unicode
   category: format (Cf) and control (Cc) characters are removed, so a
   zero-width space or a direction override can't make a second tag that
   looks the same. Visible characters, punctuation and emoji included, are
   kept as typed, except one: the curly apostrophe U+2019 becomes the
   straight one, ' (owner, 2026-11-08), so "Newton’s Laws" and
   "Newton's Laws" are one tag, stored with '. No other quote is mapped.
4. Runs of spaces collapse to one, and the ends are trimmed. This is the
   display name: it keeps the teacher's casing.
5. The key is the display name in lower case: `str.lower()`, not
   `casefold()` ("Straße" stays "straße").

An empty result is refused as missing; a display name or key longer than
MAX_NAME_LENGTH characters, counted after all of the above, is refused as
too long. The database holds the key unique per teacher and tag type.
"""

import unicodedata

from AutoGrader.reason_codes import CodedError

MAX_NAME_LENGTH = 100

#: One row per character class (D5). The owner's pending ruling on visible
#: special characters is a change to the "visible" row only.
CHARACTER_RULES = (
    ("Cf", "remove"),
    ("Cc", "remove"),
    ("visible", "keep"),
)

_RULES = dict(CHARACTER_RULES)

#: Owner, 2026-11-08: these characters are replaced, one for one (so a
#: name's length is unchanged). U+2019 only; U+2018 and the double quotes
#: were not part of the ruling and are kept.
CHARACTER_MAP = {"\u2019": "'"}


def _keep(character):
    if character.isspace():
        return " "
    if character in CHARACTER_MAP:
        return CHARACTER_MAP[character]
    rule = _RULES.get(unicodedata.category(character), _RULES["visible"])
    return character if rule == "keep" else ""


def clean_tag_name(typed):
    """Return `(display name, normalized key)`, or raise a CodedError:
    TAG_NAME_MISSING for anything that is not text or is empty once cleaned,
    TAG_NAME_TOO_LONG past MAX_NAME_LENGTH."""
    if not isinstance(typed, str):
        raise CodedError("TAG_NAME_MISSING")
    text = unicodedata.normalize("NFKC", typed)
    display = " ".join("".join(_keep(c) for c in text).split())
    if not display:
        raise CodedError("TAG_NAME_MISSING")
    key = display.lower()
    if max(len(display), len(key)) > MAX_NAME_LENGTH:
        raise CodedError("TAG_NAME_TOO_LONG")
    return display, key


#: C3: a LESSON tag's name is its lesson's title (Lesson.title's limit).
MAX_LESSON_NAME_LENGTH = 255


def clean_lesson_tag_name(title, lesson_id):
    """`(display name, key)` for a LESSON tag named after a lesson's title:
    the same rule as above (FR-C-08), bounded at 255 characters and never
    refused. A title the rule empties keys as `lesson-<id>`, so the key is
    never blank (the lesson service already refuses a blank title)."""
    text = unicodedata.normalize("NFKC", title if isinstance(title, str) else "")
    display = " ".join("".join(_keep(c) for c in text).split())
    display = display[:MAX_LESSON_NAME_LENGTH]
    key = display.lower()[:MAX_LESSON_NAME_LENGTH]
    if not key:
        return (title or "")[:MAX_LESSON_NAME_LENGTH], f"lesson-{lesson_id}"
    return display, key


def normalize_tag_name(typed):
    """The uniqueness key alone (see the module docstring)."""
    return clean_tag_name(typed)[1]
