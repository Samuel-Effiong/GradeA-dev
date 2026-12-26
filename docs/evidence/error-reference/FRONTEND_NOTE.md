# Frontend note: show the error reference

Some error messages end with "contact support and quote the reference". A
teacher who sees one today has no reference to quote, because the reference
is in the reply but not on screen. Please show it.

## What to show

Whenever a reply or an item has a non-empty `reference`, show it under the
message:

> Reference: 3b0d5c1e-7a52-4f0e-9d7b-2f1c8e6a4b90

A copy button next to it is welcome but optional.

**The label is a suggestion.** The wording "Reference:" still needs the
owner's approval. Please don't ship it until it is approved, or ask us to get
it approved.

If `reference` is missing or `null`, show nothing extra.

## Where `reference` comes from

| Where the error shows | Field to read |
|---|---|
| A request that failed (any coded error reply) | `error.field_errors.reference` |
| One row of a batch reply: roster import (`results[]`), license teachers (`errors[]`, `skipped[]`) | the row's `reference` |
| A batch item in session-results, item retry or dismiss | the item's `reference` |
| A single background task polled at `GET /api/v1/tasks/status/<task_id>` | `reference` (**new**) |

`tasks/status` now returns `reference` beside `task_id`, `status` and `meta`.
It is the reference of the task itself, not of the poll, so it stays the same
on every poll. It is `null` only for tasks made before references were kept.
Students get it too.

A reference is always a dashed UUID. Show it exactly as received.

## Why it matters

Support pastes the reference into the super admin activity log filter
(`trace_id`). That finds every event for the failed request or task, including
the failure itself. This now also works for background failures: uploads,
answer edits, typed assignment creation and updates, grading, and items the
credit sweep fails.

## Messages that ask for the reference

These six codes say "quote the reference", so they are the ones that must
show it:

- `PROVIDER_FAILURE`
- `ROW_FAILED`
- `TEACHER_ADD_FAILED`
- `TEACHER_REMOVE_FAILED`
- `ASSIGNMENT_EXTRACTION_FAILED`
- `ASSISTANT_ANSWER_FAILED`

Showing the reference with every error is simpler and does no harm.
