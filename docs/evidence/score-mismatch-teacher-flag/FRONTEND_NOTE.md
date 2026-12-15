# Score mismatch: teacher edits are flagged too (owner, 2026-12-15)

A paper whose total score doesn't match the sum of its question scores is
now flagged and in "Needs review" whoever made the numbers differ, the
teacher's own total-only edit included. Nothing new to build if the pages
already show the flag; this note says where it is and what clears it.

## Where it is

- Assignment page (each paper's row) and the submission endpoints:
  `flagged_for_review` is `true` and `needs_review` is `true`.
- On the paper: `review_reasons` has an entry with
  `"type": "score_mismatch"`, `total_score`, `questions_total`,
  `"level": "assignment"` and a `message` to show as it is, for example:
  "The total score (18) doesn't match the sum of the question scores (15)."
- The "Needs review" list: `?needs_review=true` includes the paper.
- A student is sent none of it: no `review_reasons`, and their
  `flagged_for_review` is never turned on by a score mismatch.

## What clears it

- A save that makes the numbers match: editing the total to the questions'
  sum, or editing question scores (the total is then recalculated).
- "Mark reviewed" (`POST .../mark-reviewed/`) clears it, until a score
  changes again: afterwards `needs_review` and `flagged_for_review` are
  `false`. The `score_mismatch` entry may still appear in `review_reasons`
  while the numbers differ, as information.
- A later save that changes a score (a grade edit or a re-grade) and still
  doesn't add up flags the paper again. Saving the same numbers again does
  not.

An edit of the total that still doesn't match keeps the paper in "Needs
review" (`update-grade` answers with `needs_review: true`). Any other reason
the paper had counts as dealt with, as before.
