"""
The teacher's review queue: what puts a submission in it, how high it
ranks, and what of its reasons a teacher is sent.

One place, so grading, an upload's flags, an unreadable paper and the R1
cleanup migration (0037) rank a submission the same way. No model imports:
the migration imports this module.

R1 (owner, 2026-11-12): the second AI's disagreement no longer puts a
submission in the queue. Its result stays in feedback['second_opinion'] for
our own checks (grading_eval, benchmark); its review entries, still on rows
graded before R1, are neither ranked nor sent to a teacher.
"""

from ai_processor.extraction_flags import (
    ANSWER_NOT_FOUND,
    ASSIGNMENT_LEVEL,
    LEVEL_OF,
    MESSAGES,
    QUESTION_LEVEL,
    READING_PROBLEM,
)
from ai_processor.extraction_flags import REVIEW_REASON_TYPE as EXTRACTION_FLAG
from ai_processor.extraction_flags import TIER_OF as EXTRACTION_FLAG_TIER
from ai_processor.extraction_flags import flag_message
from ai_processor.extraction_schemas import ILLEGIBLE

from . import score_mismatch
from .score_mismatch import SCORE_MISMATCH

ANSWER_NOT_FOUND_REASON = "answer_not_found"
ANSWERS_UNREADABLE = "answers_unreadable"
#: `left_out` of an answers_unreadable reason when nothing could be read.
ALL_LEFT_OUT = "all"
AI_REPLY_CORRECTED = "ai_reply_corrected"
#: Epic I-2 push 2 (BE-I-08, plan §4.5): the AI reported a confidence below
#: AI_CONFIDENCE_THRESHOLD. Moderate tier; numbers only.
LOW_CONFIDENCE = "low_confidence"

#: What a teacher reads for a reason about the paper (owner, 2026-12-13).
#: A reason about one question uses its upload flag's sentence
#: (ai_processor/extraction_flags.py). Added when a reason is sent, never
#: stored, so papers graded earlier have them too.
SOME_ANSWERS_UNREADABLE_MESSAGE = "Some answers on this paper couldn't be read."
ALL_ANSWERS_UNREADABLE_MESSAGE = "The answers on this paper couldn't be read."
AI_REPLY_CORRECTED_MESSAGE = (
    "The AI's marking had an error that we corrected. Please check this grade."
)
#: Approved by the owner (W2, 2026-12-27).
LOW_CONFIDENCE_MESSAGE = "The AI wasn't confident about this grade. Please check it."

#: The reasons the second AI used to file (before R1). Kept on old rows for
#: the record; they rank nothing and a teacher is not sent them.
DISAGREEMENT_REASON_TYPES = frozenset(
    {"grader_disagreement", "second_opinion_unavailable"}
)

# Review-queue ordering. review_severity used to store the raw
# gap_fraction, which silently mis-ordered the queue: a disagreement was
# "critical" when the two graders were >= 2 rubric levels apart EVEN IF the
# point gap was small, and ordering by raw fraction buried it below a
# moderate one.
#
# The fix is a tier-weighted key: tier picks the band, gap_fraction only
# orders WITHIN a band. Bands are a third of the 0-1 range each, so a
# critical always outranks any moderate, which always outranks any
# borderline, and the value still fits the existing FloatField.
_TIER_BASE = {
    "critical": 2 / 3,
    "moderate": 1 / 3,
    "borderline": 0.0,
}
# Worst-first, for denormalising the per-submission review_tier.
_TIER_RANK = {"critical": 3, "moderate": 2, "borderline": 1}


def review_sort_key(tier, gap_fraction):
    """Tier-weighted 0-1 sort key for the review queue (see _TIER_BASE)."""
    # An unmeasurable gap is never treated as mild: it sorts mid-band
    # rather than at the bottom of it.
    fraction = 0.5 if gap_fraction is None else gap_fraction
    try:
        fraction = min(1.0, max(0.0, float(fraction)))
    except (TypeError, ValueError):
        fraction = 0.5
    # An unrecognised/missing tier is treated as moderate: never downgrade
    # what we can't measure.
    base = _TIER_BASE.get(tier, _TIER_BASE["moderate"])
    return round(base + fraction / 3, 6)


def worst_tier(tiers):
    """The most severe of `tiers`, or None."""
    ranked = [(_TIER_RANK.get(tier, 0), tier) for tier in tiers if tier]
    if not ranked:
        return None
    return max(ranked)[1]


def extraction_flag_tier(flag):
    """The tier of one upload flag ({kind, ...})."""
    return EXTRACTION_FLAG_TIER.get(flag.get("kind"), "moderate")


def _tier_and_key(reason):
    """(tier, sort key) of one stored reason, or None when it ranks
    nothing: a teacher's resolution, or the second AI's (R1)."""
    if not isinstance(reason, dict):
        return None
    kind = reason.get("type")
    if not kind or kind in DISAGREEMENT_REASON_TYPES:
        return None
    if kind in (ANSWER_NOT_FOUND_REASON, ANSWERS_UNREADABLE):
        # We may not have the student's work at all: always critical, and
        # always at the very top.
        return "critical", review_sort_key("critical", 1.0)
    if kind == EXTRACTION_FLAG:
        tier = extraction_flag_tier(reason)
        return tier, review_sort_key(tier, 1.0 if tier == "critical" else None)
    # ai_reply_corrected, score_mismatch, low_confidence, and any reason this code does not know: moderate,
    # nothing measures how far off it may be.
    return "moderate", review_sort_key("moderate", None)


def review_state(reasons):
    """(review_severity, review_tier) for a submission's stored reasons:
    (None, None) when none of them puts it in the queue."""
    ranked = [
        found
        for found in map(_tier_and_key, reasons if isinstance(reasons, list) else [])
        if found
    ]
    if not ranked:
        return None, None
    return max(key for _, key in ranked), worst_tier([tier for tier, _ in ranked])


def in_queue(reasons):
    """True when any of the reasons puts the submission in the queue."""
    return review_state(reasons)[1] is not None


def reason_level(reason):
    """The level of one reason, as an upload flag says it: the paper
    ("assignment") or one question ("question"); None for a type or a kind
    this code does not know."""
    kind = reason.get("type")
    if kind == EXTRACTION_FLAG:
        return LEVEL_OF.get(reason.get("kind"))
    if kind == ANSWERS_UNREADABLE:
        # The whole paper, or only some of its answers (a count).
        return (
            ASSIGNMENT_LEVEL
            if reason.get("left_out") == ALL_LEFT_OUT
            else QUESTION_LEVEL
        )
    if kind == ANSWER_NOT_FOUND_REASON:
        return QUESTION_LEVEL
    if kind in (AI_REPLY_CORRECTED, SCORE_MISMATCH, LOW_CONFIDENCE):
        # The sentence is about the grade as a whole.
        return ASSIGNMENT_LEVEL
    return None


def reason_message(reason):
    """The sentence of one reason: the one stored with it, else its type's.
    None for a type or a kind this code does not know."""
    stored = reason.get("message")
    # A flag stored before a missing number was handled says "Question None".
    if (
        isinstance(stored, str)
        and stored.strip()
        and not stored.startswith("Question None:")
    ):
        return stored
    kind = reason.get("type")
    number = reason.get("question_number")
    if kind == EXTRACTION_FLAG:
        flag = reason.get("kind")
        return flag_message(flag, number) if flag in MESSAGES else None
    if kind == ANSWER_NOT_FOUND_REASON:
        illegible = reason.get("answer_status") == ILLEGIBLE
        return flag_message(READING_PROBLEM if illegible else ANSWER_NOT_FOUND, number)
    if kind == ANSWERS_UNREADABLE:
        return (
            ALL_ANSWERS_UNREADABLE_MESSAGE
            if reason.get("left_out") == ALL_LEFT_OUT
            else SOME_ANSWERS_UNREADABLE_MESSAGE
        )
    if kind == AI_REPLY_CORRECTED:
        return AI_REPLY_CORRECTED_MESSAGE
    if kind == LOW_CONFIDENCE:
        return LOW_CONFIDENCE_MESSAGE
    if kind == SCORE_MISMATCH:
        return score_mismatch.message(reason)
    return None


def teacher_review_reasons(reasons):
    """The reasons as a teacher is sent them: without the second AI's
    (R1), each with its message and its level. None when nothing is left.
    The stored list is not changed. A type this code does not know is sent
    as it is.

    A teacher's resolution ({"resolved", "by", "at"}) is kept in the same
    stored list for grading_eval. It is a record, not a reason, and has no
    `type`, so it is not sent; neither is anything else without one: the
    frontend reads `type` from every entry (owner, 2026-12-13)."""
    if not isinstance(reasons, list):
        return reasons
    sent = []
    for reason in reasons:
        kind = reason.get("type") if isinstance(reason, dict) else None
        if not kind or kind in DISAGREEMENT_REASON_TYPES:
            continue
        added = {"message": reason_message(reason), "level": reason_level(reason)}
        sent.append(
            {**reason, **{k: value for k, value in added.items() if value is not None}}
        )
    return sent or None


def review_reasons_for_teacher(row):
    """teacher_review_reasons of a submission (or a held re-grade), with the
    score_mismatch its own numbers call for now. A stored one only keeps the
    paper in the queue: it is never sent, so it can't go stale."""
    reasons = row.review_reasons
    found = score_mismatch.reason_for(row)
    if isinstance(reasons, list):
        reasons = [
            reason
            for reason in reasons
            if not (isinstance(reason, dict) and reason.get("type") == SCORE_MISMATCH)
        ]
    elif found is not None:
        reasons = []
    return teacher_review_reasons(reasons if found is None else [*reasons, found])


def open_reasons(reasons):
    """The stored reasons after a teacher's last resolution: the ones no
    teacher has dealt with yet."""
    if not isinstance(reasons, list):
        return []
    last = max(
        (
            index
            for index, reason in enumerate(reasons)
            if isinstance(reason, dict) and "resolved" in reason
        ),
        default=-1,
    )
    return reasons[last + 1 :]


def queued_only_for_score_mismatch(reasons):
    """True when the only reason open is a score_mismatch (owner,
    2026-12-15): the paper is back in the queue for its numbers alone, which
    a student is never told about."""
    kinds = {
        reason.get("type")
        for reason in open_reasons(reasons)
        if isinstance(reason, dict) and reason.get("type")
    }
    return kinds == {SCORE_MISMATCH}


def answers_unreadable(reasons):
    """Some or all of the stored answers could not be read (H-165): a
    question-level problem, or the whole paper's, and either one puts the
    submission in the teacher's "Needs review" (R1)."""
    return any(
        isinstance(reason, dict) and reason.get("type") == ANSWERS_UNREADABLE
        for reason in (reasons if isinstance(reasons, list) else [])
    )


def reported_confidence(raw):
    """The AI's own confidence on the 0-100 scale, or None when it is
    unknown (Epic I-2 push 2, BE-I-08, plan §4.5).

    Unknown: missing, not a number (a bool is not one), or out of range.
    A float from 0 to 1.0 (a value written with a decimal point, such as
    0.85) is a fraction and is multiplied by 100; the integers 0 and 1 stay
    on the 0-100 scale. The stored `grading_confidence` column is not
    changed by this."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isinstance(raw, float):
        if raw != raw:  # NaN
            return None
        if 0.0 <= raw <= 1.0:
            return raw * 100
    if 0 <= raw <= 100:
        return float(raw)
    return None
