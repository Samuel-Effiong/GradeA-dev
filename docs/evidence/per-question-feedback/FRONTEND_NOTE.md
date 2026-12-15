# Per-question feedback: frontend note

Owner decision, 2026-12-15. Backend branch `task/per-question-feedback`.

## What changed

The written feedback (`formatted_grade`) now keeps each question's feedback
inside that question. Each entry of `question_by_question_breakdown` has:

- `strengths`: a list of short sentences for this question (may be empty)
- `areas_for_improvement`: a list of short sentences for this question (may be empty)
- `student_answer`: the student's answer to this question, as stored in the
  grading (`feedback.question_evaluations[].student_answer`, HTML/LaTeX kept).
  If the grading has no answer for that question, the key is missing.

A new top-level block, `general_feedback`, holds the few lines that are not
about one question, such as "Questions 1, 2: ...". Its lists are often empty.

The page can now show Q1 (question, answer, strengths, areas for
improvement), then Q2, and so on.

## What still works

The top-level `strengths` and `areas_for_improvement` lists are still sent,
one "Question N: ..." line each, followed by the general lines. They are
built from the per-question lists, so they always match them. They will be
removed in a later task, once the page uses the new fields. Please move to
the new fields.

Existing feedback was moved to the new shape without AI (migration
`students/0053_per_question_feedback`). In old feedback, a per-question
sentence is the old top-level line with its "Question N:" prefix removed.

## Who gets it

- Teachers: everything above.
- Students, on their own released paper: the same fields: each question's
  `strengths`, `areas_for_improvement` and `student_answer`, and
  `general_feedback` (its two lists only). Students already saw their
  answers in `feedback.question_evaluations`.

## Old shape

```json
{
  "overall_performance_summary": {"score_statement": "You scored 7 out of 10 points, ..."},
  "strengths": ["Question 1: You named the cause.", "Question 2: You showed your working."],
  "areas_for_improvement": ["Question 1: Add an example.", "Questions 1, 2: Explain each step."],
  "question_by_question_breakdown": [
    {"question_number": 1, "question_text": "...", "max_score": 5,
     "narrative": "...", "feedback_for_student": "..."},
    {"question_number": 2, "question_text": "...", "max_score": 5,
     "narrative": "...", "feedback_for_student": "..."}
  ],
  "final_recommendations": {"for_student": ["..."]}
}
```

## New shape

```json
{
  "overall_performance_summary": {"score_statement": "You scored 7 out of 10 points, ..."},
  "question_by_question_breakdown": [
    {"question_number": 1, "question_text": "...", "max_score": 5,
     "narrative": "...", "feedback_for_student": "...",
     "student_answer": "<p>Rain falls when ...</p>",
     "strengths": ["You named the cause."],
     "areas_for_improvement": ["Add an example."]},
    {"question_number": 2, "question_text": "...", "max_score": 5,
     "narrative": "...", "feedback_for_student": "...",
     "student_answer": "<p>x = 3</p>",
     "strengths": ["You showed your working."],
     "areas_for_improvement": []}
  ],
  "general_feedback": {
    "strengths": [],
    "areas_for_improvement": ["Questions 1, 2: Explain each step."]
  },
  "strengths": ["Question 1: You named the cause.", "Question 2: You showed your working."],
  "areas_for_improvement": ["Question 1: Add an example.", "Questions 1, 2: Explain each step."],
  "final_recommendations": {"for_student": ["..."]}
}
```

As before, `formatted_grade` reaches the page as text in Python's dictionary
form, so read it the same way as today.
