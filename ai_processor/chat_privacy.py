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

#: Owner, 2026-12-31: teacher chats are kept this long.
TEACHER_CHAT_KEPT_FOR = relativedelta(months=12)
_DELETE_BATCH = 5_000

#: Names that are also words of almost every sentence. On their own they
#: count only as a whole cell or as a possessive.
FUNCTION_WORDS = frozenset(
    "a all am an and any are as at be been but by can do for from get go had has he"
    " her him his how if in into is it its la me most my no nor not of off on one or"
    " our out per she so than that the their them then they this to too two up us was"
    " we were what when who why with you your".split()
)
#: Names that are also everyday words. They count only with a capital letter
#: that the start of a sentence doesn't explain, or erasing a student called
#: Will would empty their teachers' chats.
EVERYDAY_WORDS = frozenset(
    "angel april art august autumn ball banks bell best bill bird black blessing"
    " bond book bridges bright brown case chance chase church class close cook cross"
    " dawn day dean destiny drew duke early earl english eve fair faith field fields"
    " fine fish forest fox frank friday gold good grace grant gray green guy hall"
    " hardy harmony heaven high hill hope hunter ivy january joy july june justice"
    " key king lake late lily little long love low major march mark marks mason max"
    " may melody merry miles mills minor monday moon new noble north old olive page"
    " park pat patience pearl penny power powers precious price prince queen rain ray"
    " read rich rivers rob rose ruby sandy score sharp short skip sky small star stone"
    " storm strong sue summer sunday sunny swift true violet waters wells west white"
    " will winter wise wood woods work young".split()
)
_BLOCK_TAG = re.compile(
    r"</?(?:p|div|li|ul|ol|br|hr|h[1-6]|t[rdh]|table|thead|tbody|blockquote)\b[^<>]*>",
    re.IGNORECASE,
)
_TAG = re.compile(r"<[^<>]*>")
#: What stands before the first word of a sentence, heading, item or cell.
_SENTENCE_START = re.compile(r"(?:^|[\n|.!?])[\s\"'“”‘’(*#>•\-]*(?:\d+[.)]\s*)?$")
#: After a name that opens a line: "Will: 46", "Will (46)". Not "Will Leo pass?".
_LABEL_END = re.compile(r"\s*[:(]")
_POSSESSIVE = re.compile(r"['’]s?(?!\w)")


def _plain(text):
    """`text` without tags, entities or accents, a line for each block."""
    text = _TAG.sub(" ", _BLOCK_TAG.sub("\n", text or ""))
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", html.unescape(text))
        if not unicodedata.combining(c)
    )


class _NameSearch:
    """Whether a text names the student: by email, by both names side by side,
    or by one of them (the word lists above say when a word is a name)."""

    def __init__(self, student):
        first, last = (
            " ".join(_plain(field).split())
            for field in (student.first_name, student.last_name)
        )
        # "Garcia Lopez" is also found by "Lopez"; "de" or "la" alone is not.
        names = {
            name
            for whole in (first, last)
            for name in (whole, *(p for p in whole.split() if len(p) > 3))
            if len(name) > 1
        }
        words = {n for n in names if n.casefold() in EVERYDAY_WORDS | FUNCTION_WORDS}
        anywhere = [*(names - words)]
        if first and last:
            anywhere += [f"{first} {last}", f"{last} {first}"]
        if student.email:
            anywhere.append(_plain(student.email))
        self._anywhere = self._any_of(anywhere, r"[\s,]+", re.IGNORECASE)
        self._words = self._any_of(
            [w.capitalize() for w in words] + [w.upper() for w in words], " "
        )

    @staticmethod
    def _any_of(names, gap, flags=0):
        if not names:
            return None
        options = "|".join(
            gap.join(re.escape(part) for part in name.split()) for name in names
        )
        return re.compile(rf"(?<!\w)(?:{options})(?!\w)", flags)

    def __bool__(self):
        return bool(self._anywhere or self._words)

    def found_in(self, text):
        text = _plain(text)
        if self._anywhere and self._anywhere.search(text):
            return True
        return self._words is not None and any(
            self._is_a_name(text, match) for match in self._words.finditer(text)
        )

    @staticmethod
    def _is_a_name(text, match):
        """Whether an everyday word, here with a capital, is meant as a name."""
        start, end = match.span()
        line_start = text.rfind("\n", 0, start) + 1
        before, after = text[line_start:start], text[end:].split("\n", 1)[0]
        if not re.search(r"\w", before + after):
            return True  # the whole cell, item or message
        if _POSSESSIVE.match(after):
            return True
        if match.group().casefold() in FUNCTION_WORDS:
            return False
        if not _SENTENCE_START.search(before):
            return True
        return not before.strip(" \t\"'“”*#>•-") and bool(_LABEL_END.match(after))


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
