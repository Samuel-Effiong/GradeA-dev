"""
What a student is shown of a saved grading result (H-127).

`StudentSubmission.feedback` is the grading result as the grader produced
it. Much of it is written for the teacher: the second grader's marks and
reasons, which model graded, the review flags, the rationale for the level
chosen, the evidence quotes, the advice to the teacher, the text of a failed
second opinion. Every route that shows a student their graded work goes
through `student_safe_feedback`, and none returns the column itself;
AutoGrader/tests_student_feedback_guard.py holds the repository to that.
Of the arithmetic note (score_calculation_verification) a student is shown
the per-question scores and their sum, nothing else (owner, 2026-11-25).

Owner, 2026-11-27 (student page crash, option B): a released grade's page
read fields the projection never sent and crashed. A student is now also
sent three fields, and nothing else: calculation_notes (of the arithmetic
note), evaluation_rationale (of each question evaluation) and
grading_confidence (at the top level of the result, where the grader
writes it). Each is copied by name and only when plain, like every other
field here; a missing one is left out.

`grading_result_for_formatter` is what the feedback formatter (an AI call
whose wording the student reads) is sent of the same result.

`student_safe_formatted_grade` is what a student is shown of the formatted
grade, the formatter's own output, which its prompt fills with advice to the
teacher as well.

No Django imports, so any app can use it without an import cycle.
"""

import ast

from ai_processor.extraction_flags import mismatch_in

from .review_state import answers_unreadable, queued_only_for_score_mismatch
from .score_mismatch import adjusted_numbers, reason_for

#: The fields of one question's evaluation that a student is shown.
#: Everything else - flag_for_review, graded_by, snapped_from,
#: evidence_quotes (internal verification detail) - is left out.
#: evaluation_rationale (why the level was chosen) was left out too, until
#: the owner chose to send it (2026-11-27, option B).
STUDENT_EVALUATION_FIELDS = (
    "question_number",
    "question_text",
    "question_type",
    "max_points",
    "student_answer",
    "score_awarded",
    "level_achieved",
    "strengths",
    "weaknesses",
    "improvement_suggestions",
    "feedback_for_student",
    "evaluation_rationale",
)

#: --- The formatted grade (the formatter's output; see
#: ai_processor/GRADE_FORMATTER_3.txt for its sections) ---
#: The fields of its overall summary that a student is shown.
STUDENT_FORMATTED_SUMMARY_FIELDS = (
    "score_statement",
    "performance_narrative",
    "grade_tier_context",
)
#: Its sections that are lists of sentences written to the student.
STUDENT_FORMATTED_LIST_SECTIONS = ("strengths", "areas_for_improvement")
#: The fields of one question's entry that a student is shown.
STUDENT_FORMATTED_QUESTION_FIELDS = (
    "question_number",
    "question_text",
    "max_score",
    "score_awarded",
    "narrative",
    "feedback_for_student",
    "strengths",
    "weaknesses",
    # Its own areas for improvement (owner, 2026-12-15, 2A) and the
    # student's answer, copied from the grading (point 5): the student is
    # shown both in question_evaluations already.
    "areas_for_improvement",
    "student_answer",
)
#: The general block: the lines about no single question (owner,
#: 2026-12-15, 3A). Two lists of sentences to the student.
STUDENT_FORMATTED_GENERAL = "general_feedback"
#: Of final_recommendations a student is shown this and nothing else. The
#: prompt also asks for `for_teacher` (and tells the formatter to surface
#: every review flag there) and `follow_up_actions`.
STUDENT_FORMATTED_RECOMMENDATION_FIELDS = ("for_student",)
#: Longer stored text is not read at all. A formatted grade is a few
#: thousand characters a question; this is far above any real one.
MAX_FORMATTED_GRADE_CHARACTERS = 500_000

#: The fields of the grading summary that a student is shown.
STUDENT_SUMMARY_FIELDS = ("total_score", "max_total_points", "percentage")
#: The plain fields at the top level of the result that a student is shown
#: (owner, 2026-11-27, option B). Not grading_model, not second_opinion,
#: not a key added later.
STUDENT_TOP_LEVEL_FIELDS = ("grading_confidence",)
#: The fields of the arithmetic note (score_calculation_verification) that a
#: student is shown (QA bug, owner option 3, 2026-11-25: the student page
#: reads individual_scores; owner the same day: and verification_status,
#: which the page formats; owner 2026-11-27, option B, after the page
#: crashed again: and calculation_notes, the grader's own note on its sum).
#: Never snapped_to_rubric_level_count, the correction note or the
#: dropped-evaluation fields, whether the note says PASS or not.
STUDENT_VERIFICATION_FIELDS = (
    "individual_scores",
    "manual_sum",
    "verification_status",
    "calculation_notes",
)

#: --- What the feedback formatter is sent of the arithmetic note ---
#: (H-154) A note that says anything but PASS means the AI's reply was
#: corrected before the sum: a repeated or stray evaluation was left out.
#: That is for the teacher's review queue. The formatter words the result
#: for the student and can restate what it is sent, so of such a note it
#: gets the arithmetic and nothing else. A PASS note is sent whole, as
#: before.
VERIFICATION_NOTE = "score_calculation_verification"
VERIFICATION_PASSED = "PASS"
FORMATTER_VERIFICATION_FIELDS = (
    "individual_scores",
    "manual_sum",
    "calculation_notes",
    "snapped_to_rubric_level_count",
)


def _is_plain(value):
    """Text, a number, true or false, or nothing."""
    return value is None or isinstance(value, (str, int, float, bool))


def _is_plain_or_a_list_of_plain(value):
    return _is_plain(value) or (
        isinstance(value, list) and all(_is_plain(item) for item in value)
    )


def _copy_plain(source, names):
    """The named entries of `source` whose value is plain or a list of
    plain values. A name whose value is anything else (a dictionary, a
    list holding a dictionary or a list) is LEFT OUT.

    Copying by name alone is not enough: the value under an allowed name
    comes from an AI's reply, and a dictionary nested where a sentence was
    asked for would be copied with every key in it. So "what is not named
    is not shown" holds at every depth (SM ruling, 2026-10-06, from
    Verifier 1's read)."""
    return {
        name: source[name]
        for name in names
        if name in source and _is_plain_or_a_list_of_plain(source[name])
    }


def student_safe_feedback(feedback):
    """The whitelist projection of a saved grading result for a student.

    Built by copying known keys, never by removing unwanted ones, so a key
    added to the grading result later (as `second_opinion` once was) is
    hidden from students until someone decides otherwise. The second
    opinion is not copied at all: it is a second grader's dissenting score
    and rationale, meant for the teacher's review queue.

    A value that is not a dictionary cannot be projected and is shown as
    nothing (None); the stored value is never returned as it is.

    Under a copied name only plain values pass (`_copy_plain`). The one
    exception is `overall_performance_analysis`, copied whole: it is nested
    by design, students are shown it today, and its real keys are not
    known without reading real rows. A stated limit.

    What a student is shown: of grading_summary the total, the maximum and
    the percentage; of each question evaluation STUDENT_EVALUATION_FIELDS;
    overall_performance_analysis whole; of recommendations for_student; of
    score_calculation_verification STUDENT_VERIFICATION_FIELDS (the block
    is left out when missing or not a dictionary); at the top level
    STUDENT_TOP_LEVEL_FIELDS (owner, 2026-11-27, option B); and, after a
    teacher's overall-only adjustment, GRADE_ADJUSTMENT_NOTE (owner,
    2026-12-28): plain words built here, never the marker itself."""
    if not isinstance(feedback, dict):
        return None

    safe: dict = _copy_plain(feedback, STUDENT_TOP_LEVEL_FIELDS)

    summary = feedback.get("grading_summary")
    if isinstance(summary, dict):
        safe["grading_summary"] = _copy_plain(summary, STUDENT_SUMMARY_FIELDS)

    evaluations = feedback.get("question_evaluations")
    if isinstance(evaluations, list):
        safe["question_evaluations"] = [
            _copy_plain(evaluation, STUDENT_EVALUATION_FIELDS)
            for evaluation in evaluations
            if isinstance(evaluation, dict)
        ]

    overall = feedback.get("overall_performance_analysis")
    if isinstance(overall, dict):
        safe["overall_performance_analysis"] = overall

    note = feedback.get(VERIFICATION_NOTE)
    if isinstance(note, dict):
        safe[VERIFICATION_NOTE] = _copy_plain(note, STUDENT_VERIFICATION_FIELDS)

    recommendations = feedback.get("recommendations")
    if isinstance(recommendations, dict):
        for_student = _copy_plain(recommendations, ("for_student",))
        if for_student.get("for_student") is not None:
            safe["recommendations"] = for_student

    adjusted = adjusted_overall(feedback)
    if adjusted is not None:
        total, maximum, _ = adjusted
        safe[GRADE_ADJUSTMENT_NOTE] = STUDENT_ADJUSTMENT_NOTE.format(
            total=total, max=maximum
        )

    return safe


# --- A teacher changed ONLY the overall score (owner, 2026-12-28) ---------
#: The question scores stay as the AI marked them, so they no longer add up
#: to the total, and no AI runs on a hand edit (owner, 2026-12-03). The
#: student is told so in a plain note written without AI, and a feedback
#: refresh tells the formatter, never who made the change or when. Both
#: texts approved by the owner on 2026-12-28.
GRADE_ADJUSTMENT_NOTE = "grade_adjustment_note"
STUDENT_ADJUSTMENT_NOTE = (
    "Your teacher adjusted your overall grade to {total} out of {max}. The "
    "question scores show how each answer was marked, so they may not add "
    "up to this grade."
)
FORMATTER_ADJUSTMENT_LINE = (
    "Teacher adjustment: the teacher adjusted the overall grade to {total} "
    "out of {max}. The question scores in the grading result are as "
    "originally marked and add up to {questions}. Comment on each answer as "
    "marked, and say plainly that the final grade was adjusted by the "
    "teacher. Do not change any score, and do not invent a reason for the "
    "adjustment."
)


def adjusted_overall(feedback):
    """(total, maximum, questions' sum) as text when a teacher set the
    overall score by hand (manual_override.reconciled false) and it still
    doesn't match the question scores; else None. Neither alone is enough:
    a hand total equal to the sum needs no word, and the AI's own
    arithmetic slip is not the teacher's adjustment. Worked out from the
    result it is given: the RELEASED one on a student's route, so a held
    edit changes nothing the student is shown until Publish."""
    if not isinstance(feedback, dict):
        return None
    marker = feedback.get(TEACHER_OVERRIDE_MARKER)
    if not isinstance(marker, dict) or marker.get("reconciled") is not False:
        return None
    return adjusted_numbers(feedback)


def formatter_adjustment_line(feedback):
    """The line the formatter's prompt gets after an overall-only
    adjustment, or "" when there is none."""
    adjusted = adjusted_overall(feedback)
    if adjusted is None:
        return ""
    total, maximum, questions = adjusted
    return FORMATTER_ADJUSTMENT_LINE.format(
        total=total, max=maximum, questions=questions
    )


#: What a teacher's change to a grade adds to a result (owner, 2026-12-02):
#: on a changed question, and at the top level. For the teacher's screens.
#: The formatter words the result for the student and can restate what it
#: is sent, and a student is never sent these, so neither is it.
TEACHER_OVERRIDE_EVALUATION_FIELDS = (
    "ai_score_awarded",
    "overridden_by_teacher",
    "overridden_by",
    "overridden_at",
)
TEACHER_OVERRIDE_MARKER = "manual_override"


def grading_result_for_formatter(grading):
    """The saved grading result as the feedback formatter is sent it:
    everything except the second-opinion block, what a teacher's change
    to the grade adds (TEACHER_OVERRIDE_*) and, when the AI's reply
    was corrected, what the arithmetic note says of the correction
    (FORMATTER_VERIFICATION_FIELDS).

    The formatter is an AI call that words the result for the student. The
    second opinion is the second grader's marks and reasons and, when it
    failed, the text of the failure; it is for the teacher's review queue,
    and what the formatter is sent it can restate. A new dictionary: the
    saved result is not changed. A value that is not a dictionary is
    passed on as it is, as before."""
    if not isinstance(grading, dict):
        return grading
    sent = {
        key: value
        for key, value in grading.items()
        if key not in ("second_opinion", TEACHER_OVERRIDE_MARKER)
    }
    evaluations = sent.get("question_evaluations")
    if isinstance(evaluations, list):
        sent["question_evaluations"] = [
            (
                {
                    name: value
                    for name, value in evaluation.items()
                    if name not in TEACHER_OVERRIDE_EVALUATION_FIELDS
                }
                if isinstance(evaluation, dict)
                else evaluation
            )
            for evaluation in evaluations
        ]
    note = sent.get(VERIFICATION_NOTE)
    if isinstance(note, dict) and note.get("verification_status") not in (
        None,
        VERIFICATION_PASSED,
    ):
        sent[VERIFICATION_NOTE] = {
            key: value
            for key, value in note.items()
            if key in FORMATTER_VERIFICATION_FIELDS
        }
    return sent


def read_formatted_grade(stored):
    """`StudentSubmission.formatted_grade` as the dictionary it holds, or
    None for anything that cannot be taken apart: text that is not a Python
    literal, a literal that is not a dictionary, text over the size limit,
    text the reader fails on for any reason. Read, never run."""
    if isinstance(stored, str):
        if len(stored) > MAX_FORMATTED_GRADE_CHARACTERS:
            return None
        try:
            stored = ast.literal_eval(stored)
        except Exception:  # noqa: BLE001 - every failure to read is "nothing"
            return None
    # Else the dictionary itself, on a row object that has not been saved
    # and read back yet.
    return stored if isinstance(stored, dict) else None


def student_safe_formatted_grade(stored):
    """What a student is shown of `StudentSubmission.formatted_grade`.

    The column is text. The formatting task assigns it a dictionary, so
    the row holds that dictionary in Python's text form, and that text is
    what the student's page has always received. This reads the text back
    as a Python literal (`ast.literal_eval`: read, never run), copies the
    student's sections by name, and returns the result in the same text
    form. Nothing is copied that is not named here: not `for_teacher`, not
    `follow_up_actions`, not a section added later; and under a copied name
    only plain values pass (`_copy_plain`).

    Anything that cannot be taken apart is shown as NOTHING (None): text
    that is not a Python literal (plain words, JSON with null or true),
    a literal that is not a dictionary, text over the size limit, text the
    reader fails on for any reason. Text we cannot take apart cannot be
    shown to be free of what is written for the teacher (SM ruling,
    2026-10-06).

    A limit this cannot remove: a sentence written TO the student may
    itself restate a flag or, in a row formatted before H-127, the second
    opinion. The formatter was sent them."""
    formatted = read_formatted_grade(stored)
    if formatted is None:
        return None

    safe: dict = {}

    summary = formatted.get("overall_performance_summary")
    if isinstance(summary, dict):
        safe["overall_performance_summary"] = _copy_plain(
            summary, STUDENT_FORMATTED_SUMMARY_FIELDS
        )

    for section in STUDENT_FORMATTED_LIST_SECTIONS:
        if isinstance(formatted.get(section), list):
            safe.update(_copy_plain(formatted, (section,)))

    breakdown = formatted.get("question_by_question_breakdown")
    if isinstance(breakdown, list):
        safe["question_by_question_breakdown"] = [
            _copy_plain(item, STUDENT_FORMATTED_QUESTION_FIELDS)
            for item in breakdown
            if isinstance(item, dict)
        ]

    general = formatted.get(STUDENT_FORMATTED_GENERAL)
    if isinstance(general, dict):
        safe[STUDENT_FORMATTED_GENERAL] = _copy_plain(
            general, STUDENT_FORMATTED_LIST_SECTIONS
        )

    recommendations = formatted.get("final_recommendations")
    if isinstance(recommendations, dict):
        safe["final_recommendations"] = _copy_plain(
            recommendations, STUDENT_FORMATTED_RECOMMENDATION_FIELDS
        )

    return str(safe)


def upload_flags(submission) -> list:
    """H-242: the upload's flags, as stored with its answers
    (ai_processor/extraction_flags.py). About the reading of the upload,
    never about a grade, so a student is shown them released or not.
    H-253: no longer sent as a list; each answer carries its own and the
    paper's is upload_mismatch."""
    flags = getattr(submission, "extraction_flags", None)
    if not isinstance(flags, list):
        return []
    return [flag for flag in flags if isinstance(flag, dict)]


def flagged_for_review(submission, *, for_teacher=False) -> bool:
    """H-242: the "Needs Review" a teacher and the student both see: the
    reader flagged the upload and no teacher has reviewed it since. Not
    `needs_review` itself, which a student is never sent (H-127).

    R1 (owner, 2026-11-12): any one question's flag counts, as before; and
    for the teacher only, so do stored answers that could not be read,
    some or all of them (H-165), and a total that doesn't match its
    questions' scores, whoever made them differ (owner, 2026-12-15).
    The student is sent what they were sent before: a paper back in the
    queue only for its numbers shows them nothing, even with an upload flag
    a teacher has already dealt with."""
    if not getattr(submission, "needs_review", False):
        return False
    reasons = getattr(submission, "review_reasons", None)
    if upload_flags(submission) and (
        for_teacher or not queued_only_for_score_mismatch(reasons)
    ):
        return True
    return for_teacher and (
        answers_unreadable(reasons) or reason_for(submission) is not None
    )


def upload_mismatch(submission):
    """H-253: the flag saying the upload is not for this assignment
    ({kind, message, detail}), or None."""
    return mismatch_in(upload_flags(submission))
