"""How long teacher chats are kept, and what an erased student leaves in them
(Epic H slice 1b; owner, 2026-12-31).

* A teacher's dashboard chat is kept 12 months. The admin chats are not
  covered by that answer and are left alone.
* Erasing a student (students/data_erase.py) deletes every question and
  answer that names them, in their teachers' chats. These rows carry no link
  to a student, so a name search is all there is: a nickname or "she" is
  missed, and a namesake's turn goes too. The owner chose this knowing it.
  A name that is also a word (Will, An) is found less often: _NameSearch.
"""

import html
import re
import unicodedata

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from ai_processor.models import AssistantType, ChatMessage, RoleType
from ai_processor.name_words import (
    ALL_WORDS,
    CAPITALIZED_WORDS,
    CONTRACTED,
    FUNCTION_WORDS,
    LABEL_WORDS,
)

#: Owner, 2026-12-31: teacher chats are kept this long.
TEACHER_CHAT_KEPT_FOR = relativedelta(months=12)
_DELETE_BATCH = 5_000

_PARTICLES = frozenset(
    "abu bin das del den der dos ibn las los san ter van von".split()
)
_BLOCK_TAG = re.compile(
    r"</?(?:p|div|li|ul|ol|br|hr|h[1-6]|t[rdh]|table|thead|tbody|blockquote)\b[^<>]*>",
    re.IGNORECASE,
)
_TAG = re.compile(r"<[^<>]*>")
_CURLY = str.maketrans("\u2018\u2019\u02bc\u201c\u201d", "'''\"\"")
#: What stands before the first word of a sentence, heading, item or cell.
_START = re.compile(
    r"(?:^|[|.!?:;\u2026\u2013\u2014])[\s\"'(\[*#>\u2022\-]*(?:\d+[.)]\s*)?$"
)
#: After a name at a start: "Will: 46", "Will (46)". Not "Will Leo pass?".
_LABEL_END = re.compile(r"\s*[:(]")
#: After a name in an answer's list: "Two are late: Will, Leo" or "...: Will."
_LISTED_END = re.compile(r"\s*(?:[,.;:(]|and\b|$)")
#: After an everyday word that opens a sentence: what is said of a student, not
#: of hope or gold. "Grace has the lowest average", not "Hope has a price".
_A_FEW = r"(?:\d+|(?:no|one|two|three|four|five|six|seven|eight|nine|ten)\b)"
_SOME = rf"(?:{_A_FEW}|(?:the|an?|all|every|both|his|her|their|most|nothing)\b)"
#: "has 3 missing assignments", not "has two properties".
_SOME_WORK = (
    rf"{_A_FEW} +(?:(?:more|of) +)?(?:missing|late|overdue|absent|assignments?"
    r"|quiz(?:zes)?|tests?|essays?|points?|absences?)\b"
)
_A_STUDENT_DOES = re.compile(
    r" +(?:"
    rf"(?:scored|got|missed|submitted|answered|earned) +{_SOME}"
    rf"|(?:has|had) +(?:{_SOME_WORK}|been +absent\b|not +(?:submitted|turned|handed)\b"
    r"|(?:the +(?:lowest|highest|best|most|fewest) +|an? +(?:\w+ +)?)"
    r"(?:average|grade|score|quiz|missing)|(?:submitted|missed|improved|turned +in)\b)"
    rf"|(?:is|was) +(?:{_A_FEW} +(?:points|missing)\b|(?:late|absent|excused|failing|struggling|at +risk)\b"
    rf"|missing +{_SOME}|doing +(?:well|better|worse|fine)\b)"
    r"|(?:did|does)(?: +not|n't)? +(?:well|better|worse|submit|turn +in|hand +in)\b"
    r"|needs +(?:help|support|extra|practice|to +(?:submit|retake|redo|practice))\b"
    r"|improved +(?:by|from|to) +\d"
    r"|(?:turned|handed) +in\b"
    r")"
)
_POSSESSIVE = re.compile(r"'s?(?!\w)")
_ARTICLE = re.compile(r"\b(?:the|an?|each|every|this|that) +$", re.IGNORECASE)
#: How much of the line around a word says whether it is a name.
_NEARBY = 200
_PARTS = re.compile(r"[\s\-]+")


def _plain(text):
    """`text` without tags, entities, accents or curly quotes, a line for each
    block."""
    text = _TAG.sub(" ", _BLOCK_TAG.sub("\n", text or ""))
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", html.unescape(text))
        if not unicodedata.combining(c)
    ).translate(_CURLY)


class _NameSearch:
    """Whether a text names the student: by email, by their names side by side,
    or by one of them. In doubt it does not: an ordinary sentence with no
    student in it must never be deleted (ai_processor/name_words.py)."""

    def __init__(self, student):
        first, middle, last = (
            " ".join(_plain(field).split())
            for field in (student.first_name, student.middle_name, student.last_name)
        )
        names = {name for name in (first, last) if len(name) > 1}
        # "Garcia Lopez" is also found by "Lopez", "Ana Maria" by "Ana",
        # "Smith-Jones" by each half; "de" or "van" alone is not.
        for part in {p for name in names for p in _PARTS.split(name)}:
            word = part.casefold()
            if len(part) > 3 or (
                len(part) == 3 and word not in _PARTICLES and word not in ALL_WORDS
            ):
                names.add(part)
        words = {name for name in names if name.casefold() in ALL_WORDS}
        anywhere, as_written = [*(names - words)], [_as_a_name(w) for w in words]
        as_written += [word.upper() for word in words]
        for together in ((first, last), (last, first), (first, middle, last)):
            if all(together):
                # "Will Do", "Long, An": only with their capitals.
                plain = all(
                    part.casefold() in ALL_WORDS
                    for name in together
                    for part in _PARTS.split(name)
                )
                full = " ".join(together)
                if plain:
                    as_written += [_as_a_name(full), full.upper()]
                else:
                    anywhere.append(full)
        if student.email:
            anywhere.append(_plain(student.email))
        self._anywhere = self._any_of(anywhere, re.IGNORECASE)
        self._words = self._any_of(as_written)

    @staticmethod
    def _any_of(names, flags=0):
        if not names:
            return None
        options = "|".join(
            r"[\s,\-]+".join(re.escape(part) for part in _PARTS.split(name) if part)
            for name in sorted(names, key=len, reverse=True)
        )
        # "Don" is not in "don't", nor "Al" in "Smith et al."
        return re.compile(
            rf"(?<![\w\\])(?<!\bet )(?:{options})(?!\w)(?!'t(?!\w))", flags
        )

    def __bool__(self):
        return bool(self._anywhere or self._words)

    def found_in(self, text):
        text = _plain(text)
        if self._anywhere and self._anywhere.search(text):
            return True
        return self._words is not None and any(
            _is_a_name(text, *match.span()) for match in self._words.finditer(text)
        )


def _as_a_name(name):
    return " ".join(part.capitalize() for part in _PARTS.split(name))


def _is_a_name(text, start, end):
    """Whether the word at [start:end], which has a capital, is meant as a name."""
    written = text[start:end]
    word = written.casefold()
    if word not in ALL_WORDS:
        return True  # two names side by side
    if word in CAPITALIZED_WORDS:
        return False
    before = text[max(0, start - _NEARBY) : start].rsplit("\n", 1)[-1]
    after = text[end : end + _NEARBY].split("\n", 1)[0]
    if _POSSESSIVE.match(after):
        return word not in CONTRACTED
    whole = not re.search(r"\w", before + after)
    if whole or word in FUNCTION_WORDS:
        # "US", "IT" and "NO" in a cell are not the names Us, It and No.
        loud = word in FUNCTION_WORDS and written.isupper()
        return whole and not loud and word not in LABEL_WORDS
    if _START.search(before):
        if word in LABEL_WORDS:
            return False
        listed = before.rstrip().endswith(":") and _LISTED_END.match(after)
        return bool(listed or _LABEL_END.match(after) or _A_STUDENT_DOES.match(after))
    if written.isupper():
        return False  # "This WILL count"
    return not _in_a_title(before, after)


def _in_a_title(before, after):
    """Whether the word is part of a longer title or heading, or a thing: "the
    White House", "Animal Farm", "Signs of Hope", "the Moon". "Is Will late?"
    is not one."""
    if re.match(r" +(?:[A-Z]|of\b)", after) or _ARTICLE.search(before):
        return True
    previous = re.search(r"([A-Z]\w*) +$", before)
    if previous and not _START.search(before[: previous.start()]):
        return True
    if "," in before + after:
        return False  # a list of names
    others = re.findall(r"[^\W\d_]{4,}", before + " " + after)
    return bool(others) and all(other[0].isupper() for other in others)


def delete_turns_naming(student, teacher_ids):
    """Delete every question and its answer that names `student` in these
    teachers' chats; return how many messages went."""
    search = _NameSearch(student)
    if not search:
        return 0
    doomed: list = []
    turn: list = []
    named = False
    session = None
    messages = (
        ChatMessage.objects.filter(
            session__user_id__in=teacher_ids,
            session__assistant_type=AssistantType.TEACHER_ADMIN_ANALYTICS,
        )
        .order_by("session_id", "timestamp", "id")
        .values_list("pk", "session_id", "role", "content")
    )
    for pk, session_id, role, content in messages.iterator():
        if role == RoleType.USER or session_id != session:
            if named:
                doomed += turn
            turn, named, session = [], False, session_id
        turn.append(pk)
        named = named or search.found_in(content)
    if named:
        doomed += turn
    for start in range(0, len(doomed), _DELETE_BATCH):
        ChatMessage.objects.filter(
            pk__in=doomed[start : start + _DELETE_BATCH]
        ).delete()
    return len(doomed)


def delete_old_teacher_chats(now=None):
    """Delete teacher chat messages past TEACHER_CHAT_KEPT_FOR, a batch at a
    time; return how many went."""
    cutoff = (now or timezone.now()) - TEACHER_CHAT_KEPT_FOR
    old = ChatMessage.objects.filter(
        session__assistant_type=AssistantType.TEACHER_ADMIN_ANALYTICS,
        timestamp__lt=cutoff,
    )
    deleted = 0
    while batch := list(old.order_by().values_list("pk", flat=True)[:_DELETE_BATCH]):
        ChatMessage.objects.filter(pk__in=batch).delete()
        deleted += len(batch)
    return deleted
