"""How long teacher chats are kept, and what an erased student leaves in them
(Epic H slice 1b; owner, 2026-12-31).

* A teacher's dashboard chat is kept 12 months. The admin chats are not
  covered by that answer and are left alone.
* Erasing a student (students/data_erase.py) deletes every question and
  answer that names them, in their teachers' chats. These rows carry no link
  to a student, so a name search is all there is: a nickname or "she" is
  missed, and a namesake's turn goes too. The owner chose this knowing it.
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

#: Names that are also everyday words. They count only with a capital letter,
#: or erasing a student called Will would empty their teachers' chats.
EVERYDAY_WORDS = frozenset(
    "an april art august autumn banks best bill black bond brown case chase church"
    " cook cross dawn day do drew faith field fields fox frank gold good grace grant"
    " green guy hall hardy hill hope hunter in joy june king la lane little long love"
    " major mark marks max may miles north on page park pat pearl penny power powers"
    " price ray rice rich rob rose sandy sharp short sky small so star stone strong"
    " sue summer sunny to west white will wise young".split()
)
_TAG = re.compile(r"<[^<>]*>")


def _plain(text):
    """`text` without tags, entities or accents."""
    text = html.unescape(_TAG.sub(" ", text or ""))
    return "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )


def _name_pattern(student):
    """Matches the student's email, or their first or last name as a word."""
    anywhere, capitalized = [], []
    for field in (student.first_name, student.last_name):
        whole = " ".join(_plain(field).split())
        # "Garcia Lopez" is also found by "Lopez"; "de" or "la" alone is not.
        for name in {whole, *(p for p in whole.split() if len(p) > 3)}:
            if len(name) < 2:
                continue
            word = r"\s+".join(re.escape(part) for part in name.split())
            if name.casefold() in EVERYDAY_WORDS:
                word = re.escape(name[0].upper()) + rf"(?i:{re.escape(name[1:])})"
                capitalized.append(word)
            else:
                anywhere.append(word)
    if student.email:
        anywhere.append(re.escape(_plain(student.email)))
    options = [f"(?i:{'|'.join(anywhere)})"] if anywhere else []
    options += capitalized
    return re.compile(rf"(?<!\w)(?:{'|'.join(options)})(?!\w)") if options else None


def delete_turns_naming(student, teacher_ids):
    """Delete every question and its answer that names `student` in these
    teachers' chats; return how many messages went."""
    pattern = _name_pattern(student)
    if pattern is None:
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
        named = named or pattern.search(_plain(content)) is not None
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
