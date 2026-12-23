"""Epic E3: a teacher's edits of the AI feedback (BE-E-08).

Plan: docs/evidence/epic-e3/PLAN.md (44494d515), owner answers of
2026-12-22.

What a teacher can edit is a set of named SECTIONS of the formatted grade
(the formatter's output, the words a student reads), owner Q2 A:

    overall:performance_narrative       overall:grade_tier_context
    question:<n>:narrative              question:<n>:feedback_for_student
    question:<n>:strengths              question:<n>:areas_for_improvement
    general:strengths                   general:areas_for_improvement
    recommendations:for_student

The first two of each question, and the overall pair, are text; the rest
are lists of lines. Not the score sentence, the question text, the
student's answer or anything written for the teacher. A question whose
number appears twice in the words has no editable sections.

The AI's words are never changed. An edit (students.models.FeedbackEdit) is
laid over them when feedback is shown (`overlay`), on BOTH stored copies a
student receives (PLAN §4.3): the formatted grade, and the grading result
(`feedback`), where an edited question's AI explanation and weaknesses are
emptied (owner Q5 A).

No edit history (owner Q6): one edit per section, overwritten by a new
save. New AI words delete the edits made on the words they replace, in the
same transaction as the write (`drop_feedback_edits`); a held re-grade's
approval deletes the released edits and makes the held ones the paper's
(`hand_over_held_edits`).

The safety net: an edit is shown only while its `original` is still the AI
text stored for that section. Words changed by a path that does not delete
edits (a raw change in the Django admin) show as the AI wrote them, never
with an edit made on other words.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections import Counter

from .feedback_projection import read_formatted_grade
from .question_feedback import GENERAL, number_key, with_question_feedback

TEXT = "text"
LINES = "lines"

#: Owner Q12 A: 5,000 characters per text part; 20 lines per list and
#: 1,000 characters per line.
MAX_TEXT_CHARACTERS = 5000
MAX_LINES = 20
MAX_LINE_CHARACTERS = 1000

SUMMARY = "overall_performance_summary"
BREAKDOWN = "question_by_question_breakdown"
RECOMMENDATIONS = "final_recommendations"
OVERALL_FIELDS = ("performance_narrative", "grade_tier_context")
QUESTION_TEXT_FIELDS = ("narrative", "feedback_for_student")
LIST_FIELDS = ("strengths", "areas_for_improvement")
#: The grading result's block whose text an edit of the overall or general
#: sections empties (PLAN §4.3), all but this one key: the score sentence,
#: which is not editable.
ANALYSIS = "overall_performance_analysis"
ANALYSIS_KEPT = ("score_breakdown",)
#: A question number longer than this is not editable (section names are
#: stored in 64 characters).
MAX_NUMBER_LENGTH = 20

#: Why edits were deleted, on FEEDBACK_EDITS_REPLACED.
CAUSE_REGRADE = "regrade"
CAUSE_REWRITTEN = "feedback_rewritten"
CAUSE_APPROVED = "regrade_approved"
#: Epic I-2: the teacher kept the current result and threw the held one away.
CAUSE_DISCARDED = "regrade_discarded"
#: Epic I-2: the teacher restored an earlier grade over these words.
CAUSE_RESTORED = "earlier_grade_restored"
#: Epic I-2: an admin changed the held result these words belong to.
CAUSE_ADMIN_CHANGED_HELD = "held_result_changed_by_admin"


def _text(value):
    return value if isinstance(value, str) else ""


def _lines(value):
    if not isinstance(value, list):
        return []
    return [line for line in value if isinstance(line, str)]


def words_of(stored):
    """The formatted grade `stored` as a dictionary in the per-question
    shape (with_question_feedback), or None when it cannot be read."""
    formatted = read_formatted_grade(stored)
    if formatted is None:
        return None
    return with_question_feedback(copy.deepcopy(formatted))


def _entries(words):
    breakdown = words.get(BREAKDOWN)
    if not isinstance(breakdown, list):
        return []
    return [entry for entry in breakdown if isinstance(entry, dict)]


def _editable_numbers(words):
    """Question numbers that name exactly one entry."""
    numbers = [
        number_key(entry.get("question_number"))
        for entry in _entries(words)
        if entry.get("question_number") is not None
    ]
    counts = Counter(numbers)
    return [
        number
        for number in dict.fromkeys(numbers)
        if counts[number] == 1
        and number
        and ":" not in number
        and len(number) <= MAX_NUMBER_LENGTH
    ]


def _entry(words, number):
    for entry in _entries(words):
        if number_key(entry.get("question_number")) == number:
            return entry
    return None


def sections_of(words) -> dict:
    """{section: (kind, the AI's words for it)} for the words `words`
    (a dictionary from `words_of`), in reading order."""
    out: dict = {}
    summary = words.get(SUMMARY)
    if isinstance(summary, dict):
        for name in OVERALL_FIELDS:
            out[f"overall:{name}"] = (TEXT, _text(summary.get(name)))
    for number in _editable_numbers(words):
        entry = _entry(words, number) or {}
        for name in QUESTION_TEXT_FIELDS:
            out[f"question:{number}:{name}"] = (TEXT, _text(entry.get(name)))
        for name in LIST_FIELDS:
            out[f"question:{number}:{name}"] = (LINES, _lines(entry.get(name)))
    general = words.get(GENERAL)
    if isinstance(general, dict):
        for name in LIST_FIELDS:
            out[f"general:{name}"] = (LINES, _lines(general.get(name)))
    recommendations = words.get(RECOMMENDATIONS)
    out["recommendations:for_student"] = (
        LINES,
        _lines(
            recommendations.get("for_student")
            if isinstance(recommendations, dict)
            else None
        ),
    )
    return out


def _put(words, section, value):
    kind, rest = section.split(":", 1)
    if kind == "overall":
        words[SUMMARY][rest] = value
    elif kind == "general":
        words[GENERAL][rest] = value
    elif kind == "recommendations":
        if not isinstance(words.get(RECOMMENDATIONS), dict):
            words[RECOMMENDATIONS] = {}
        words[RECOMMENDATIONS][rest] = value
    else:
        number, name = rest.split(":", 1)
        _entry(words, number)[name] = value


def live_edits(edits, sections) -> dict:
    """{section: edited} for the edits that apply to words whose sections
    are `sections`: the safety net (an edit applies only while its
    original is the stored text)."""
    return {
        edit.section: edit.edited
        for edit in edits
        if edit.section in sections and sections[edit.section][1] == edit.original
    }


def _emptied(value):
    if isinstance(value, str):
        return ""
    if isinstance(value, list):
        return []
    if isinstance(value, dict):
        return {key: _emptied(item) for key, item in value.items()}
    return value


def _overlay_grading_result(feedback, words, questions, live):
    """The grading result with the edits laid over it (PLAN §4.3)."""
    if not isinstance(feedback, dict):
        return feedback
    feedback = copy.deepcopy(feedback)
    evaluations = feedback.get("question_evaluations")
    if questions and isinstance(evaluations, list):
        for evaluation in evaluations:
            if not isinstance(evaluation, dict):
                continue
            number = number_key(evaluation.get("question_number"))
            if number not in questions:
                continue
            entry = _entry(words, number) or {}
            evaluation["feedback_for_student"] = _text(
                entry.get("feedback_for_student")
            )
            evaluation["strengths"] = _lines(entry.get("strengths"))
            evaluation["improvement_suggestions"] = _lines(
                entry.get("areas_for_improvement")
            )
            evaluation["weaknesses"] = []
            evaluation["evaluation_rationale"] = ""
    if any(section.split(":", 1)[0] in ("overall", "general") for section in live):
        analysis = feedback.get(ANALYSIS)
        if isinstance(analysis, dict):
            feedback[ANALYSIS] = {
                key: value if key in ANALYSIS_KEPT else _emptied(value)
                for key, value in analysis.items()
            }
    if "recommendations:for_student" in live:
        if not isinstance(feedback.get("recommendations"), dict):
            feedback["recommendations"] = {}
        feedback["recommendations"]["for_student"] = live["recommendations:for_student"]
    return feedback


def _rebuild_top_level_lists(words):
    """The old top-level `strengths` / `areas_for_improvement` lists, from
    the per-question lists and the general block as shown, so they cannot
    show an edited original. Their form is with_question_feedback's."""
    entries = _entries(words)
    general = words.get(GENERAL) if isinstance(words.get(GENERAL), dict) else {}
    for name in LIST_FIELDS:
        words[name] = [
            f"Question {entry.get('question_number')}: {line}"
            for entry in entries
            for line in _lines(entry.get(name))
        ] + _lines(general.get(name))


def overlay(feedback, formatted_grade, edits):
    """(grading result, formatted grade) as shown: `edits` laid over both.
    With no edit that applies, both are returned exactly as given."""
    edits = list(edits)
    if not edits:
        return feedback, formatted_grade
    words = words_of(formatted_grade)
    if words is None:
        return feedback, formatted_grade
    live = live_edits(edits, sections_of(words))
    if not live:
        return feedback, formatted_grade
    for section, value in live.items():
        _put(words, section, copy.deepcopy(value))
    questions = {
        section.split(":")[1] for section in live if section.startswith("question:")
    }
    for number in questions:
        entry = _entry(words, number)
        if entry is not None and "weaknesses" in entry:
            entry["weaknesses"] = _emptied(entry["weaknesses"])
    words = with_question_feedback(words)
    # The teacher's general lines are shown as written. Put back after
    # with_question_feedback, which may tidy the AI's own general block
    # (task/general-feedback keeps only items over two or more questions,
    # at most 3), and must never drop a line the teacher wrote.
    for name in LIST_FIELDS:
        section = f"general:{name}"
        if section in live:
            words[GENERAL][name] = copy.deepcopy(live[section])
    _rebuild_top_level_lists(words)
    return (
        _overlay_grading_result(feedback, words, questions, live),
        str(words),
    )


# --- reading a submission -----------------------------------------------------


def _copied_edits(entry):
    """Epic I-2: the edits copied into a grade history entry (PLAN §2.8),
    shaped as edits for the overlay. Its words are one set, so all of them
    apply to it; the overlay's safety net still checks each original."""
    from types import SimpleNamespace

    return [
        SimpleNamespace(
            section=item["section"], original=item["original"], edited=item["edited"]
        )
        for item in entry.feedback_edits or []
        if isinstance(item, dict) and {"section", "original", "edited"} <= set(item)
    ]


def released_edits(submission):
    """The edits a student is shown, from the prefetched rows when a list
    loaded them (`prefetch_related("feedback_edits")`). For a grade history
    entry (Epic I-2): the edits copied into it, which were shown with it."""
    from .models import FeedbackWording, GradeHistoryEntry

    if isinstance(submission, GradeHistoryEntry):
        return _copied_edits(submission)
    if getattr(submission, "pk", None) is None:
        return []
    return [
        edit
        for edit in submission.feedback_edits.all()
        if edit.wording == FeedbackWording.RELEASED
    ]


def _shown(submission, feedback):
    if not submission.formatted_grade:
        return feedback, submission.formatted_grade
    return overlay(feedback, submission.formatted_grade, released_edits(submission))


def shown_feedback(submission, feedback=None):
    """The grading result as shown: `feedback` (the column by default) with
    the released edits laid over it. `submission` may be a grade history
    entry (Epic I-2): its own copied edits are laid over its words. Every student surface passes this to
    student_safe_feedback (AutoGrader/tests_student_feedback_guard.py)."""
    if feedback is None:
        feedback = submission.feedback
    return _shown(submission, feedback)[0]


def shown_formatted_grade(submission):
    """The formatted grade as shown, the released edits laid over it."""
    return _shown(submission, submission.feedback)[1]


def has_released_edits(submission) -> bool:
    from .models import FeedbackEdit, FeedbackWording

    return FeedbackEdit.objects.filter(
        submission_id=submission.pk, wording=FeedbackWording.RELEASED
    ).exists()


def version_tag(stored_words, edits) -> str:
    """The ETag of one set of words and its edits: it changes on a save, a
    revert, a re-grade and a refresh."""
    payload = json.dumps(
        [
            stored_words if isinstance(stored_words, str) else str(stored_words),
            sorted([edit.section, edit.edited] for edit in edits),
        ],
        sort_keys=True,
        default=str,
    )
    return '"%s"' % hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# --- writes that replace the AI's words -----------------------------------------


def _emit_replaced(submission, wording, count, cause):
    from audit.emitter import emit
    from audit.enums import AuditAction

    emit(
        AuditAction.FEEDBACK_EDITS_REPLACED,
        target_type="StudentSubmission",
        target_id=submission.pk,
        metadata={
            "assignment_id": str(submission.assignment_id),
            "wording": wording,
            "count": count,
            "reason": cause,
        },
        touches_student_record=True,
    )


def drop_feedback_edits(submission, wording, *, cause) -> int:
    """Delete the edits made on `submission`'s `wording`: its words are
    being replaced by new AI words (owner Q6). Called inside the write's
    own transaction. Returns how many were deleted."""
    from .models import FeedbackEdit

    rows = FeedbackEdit.objects.filter(submission_id=submission.pk, wording=wording)
    count, _ = rows.delete()
    if count:
        _emit_replaced(submission, wording, count, cause)
    return count


def hand_over_held_edits(submission) -> None:
    """A held re-grade is approved (a publish, or a hand score change): the
    edits on the old released words are deleted and the held edits become
    the paper's. Called inside the promotion's transaction, before its
    save."""
    from .models import FeedbackEdit, FeedbackWording

    drop_feedback_edits(submission, FeedbackWording.RELEASED, cause=CAUSE_APPROVED)
    FeedbackEdit.objects.filter(
        submission_id=submission.pk, wording=FeedbackWording.HELD
    ).update(wording=FeedbackWording.RELEASED)


def copy_released_edits_to_held(submission) -> int:
    """A hand grade edit of a published paper waits for Publish (owner,
    2026-12-23): its held result keeps the released words, so the edits on
    them are copied onto it. At Publish, hand_over_held_edits makes the
    copies the paper's, so the teacher's edits survive (owner ruling 8).
    Called inside update_grade's transaction. Returns how many."""
    from .models import FeedbackEdit, FeedbackWording

    copies = []
    for edit in FeedbackEdit.objects.filter(
        submission_id=submission.pk, wording=FeedbackWording.RELEASED
    ):
        # Every column as it is (its provenance too), as a new row.
        edit.pk = uuid.uuid4()
        edit._state.adding = True
        edit.wording = FeedbackWording.HELD
        copies.append(edit)
    FeedbackEdit.objects.bulk_create(copies)
    return len(copies)
