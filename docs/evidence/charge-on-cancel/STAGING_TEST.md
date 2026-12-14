# One real cancel on staging, before release

Not run yet: it calls the real AI, so the owner must approve it first.

**Cost:** 3 to 6 AI calls, about $0.05 to $0.10. Earlier real runs cost about
$0.01 to $0.02 a call (10 requests for $0.159 on 2026-12-13; 7 calls for
$0.0715 on 2026-11-23). Stop at 10 calls or $0.20.

**Uses:** one test teacher with AI credits, one test course, one short PDF of
questions, and one test student's paper. No real person's data.

Why a real one: the tests use a fake AI. Only a real worker shows that a call
already sent to the provider finishes after a cancel, and is billed once.

## Steps

1. Note the teacher's balance.
2. **Cancel an upload while the AI reads it.** Upload the PDF as an assignment.
   When `GET /api/v1/tasks/status/{id}` says it has started and the worker's log
   shows the AI call, `POST /api/v1/tasks/cancel/{id}`.
   - At once: `cancelled`, `charge_pending: true`, "Cancelled. You'll be charged
     only for the work the AI had already done."
   - When the call ends: `charge_pending: false`, and the sentence with the
     amount. No assignment appears, and no new AI call starts.
   - The balance is down by exactly that amount. The usage history has the charge
     once, with its note. Nothing is still held.
3. **Upload the same file again** and let it finish. It becomes an assignment
   and is charged as usual.
4. **Cancel a grading while the AI marks it**, with the same checks. The paper
   shows no grade.
5. **Grade that paper again at once**, while the cancelled call still runs. The new
   task stays `processing`, then grades the paper. It is charged once.
   This also proves the 15-second retry on a real worker and queue: the worker's
   log shows the retry, and the grading starts within about 15 seconds of the
   cancelled call ending.
6. **Cancel a task before a worker takes it**, if the queue allows it: "Cancelled.
   You weren't charged." and the balance doesn't move. No AI cost.
7. Compare the balance with step 1: the difference is the sum of the charges in
   the usage history.

If any check fails, stop, keep the task ids, and don't release.

Afterwards, delete the test course, assignment and paper through the app.
