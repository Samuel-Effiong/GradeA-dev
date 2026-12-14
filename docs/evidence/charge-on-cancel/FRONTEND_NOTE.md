# Frontend note: what a cancelled task costs

A teacher who cancels while the AI is working now pays for the work the AI had
already done. A cancel before the AI starts is free, and so is a failure. This
covers every AI task: uploads, grading, lessons, typed edits, feedback and the
student summary. If a student cancels their own upload, their teacher pays.

There are no new routes. Nothing breaks if you change nothing.

## Three new fields

| Field | Value |
|---|---|
| `charge_pending` | `true` while the AI finishes the call it was on, so the cost isn't known yet |
| `credits_charged` | AI credits, for example `2.5`; `0` if nothing was charged; `null` while pending, or if the task wasn't cancelled |
| `charge_message` | the sentence to show, or `null` |

Show `charge_message` as it is. It is one of:

- "Cancelled. You'll be charged only for the work the AI had already done."
- "Cancelled. You were charged 2.5 AI credits for the work the AI had already done."
- "Cancelled. You weren't charged."

They are in:

- `POST /api/v1/tasks/cancel/{task_id}`
- `GET /api/v1/tasks/status/{task_id}`
- each file in `GET /api/v1/tasks/session-results/{session_id}`
- `POST /api/v1/tasks/cancel-session/{session_id}`, for the whole batch

**Students never receive these three fields.** Their replies are as before.

## After a cancel

1. The task is `cancelled` at once. Show that and `charge_message`.
2. If `charge_pending` is `true`, ask `tasks/status` again every 5 seconds or so
   until it is `false`, then show the new `charge_message`. Most AI calls end
   within a minute; a slow one can take several. Stopping early is fine: the
   usage history has the charge.
3. For a batch, read `session-results` instead. Each cancelled file has its own
   cost there.

`cancel-session` answers for the whole batch, including files that were
cancelled on their own before:

- a cancelled file is still at its AI call: `charge_pending` is `true`;
- nothing is running, and no file of the batch was charged: "Cancelled. You
  weren't charged.";
- nothing is running, but a file was charged (it had finished, or was cancelled
  halfway): `charge_message` and `credits_charged` are `null`. Show your own
  "cancelled" text.

## Doing it again right after a cancel

- **Grading:** `grade-async` and grading a whole assignment can be asked again at
  once. The new task stays `processing` until the cancelled call ends, then grades
  the paper. Only `POST .../grade`, which answers at once, says "already being
  graded" until then.
- **Uploads:** a file cancelled while it is being read can be uploaded again once
  that call ends.

## Usage history

Each row of `GET /api/v1/credit-usage-logs` has a new `note`: `null`, or

"Cancelled while the AI was working. You were charged for the work it had
already done."
