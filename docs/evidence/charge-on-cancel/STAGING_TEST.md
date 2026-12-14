# One real cancel on staging, before release

Not run yet. The owner approved it on 2026-12-14, with a stop at 10 AI calls or
$0.20.

**Cost:** 7 to 10 AI calls, about $0.10 to $0.15: reading the questions twice
(once cancelled), the student's paper once, grading twice (once cancelled), and
the feedback and the student summary that follow a grade by themselves. A
second reading or a second opinion adds one each. Earlier real runs cost about
$0.01 to $0.02 a call (10 requests for $0.159 on 2026-12-13; 7 calls, 82,013
tokens, for $0.0715 on 2026-11-23). The app shows credits, not calls, so stop at
150 AI credits (150,000 tokens, about $0.13 to $0.15 at that rate) too.

**Uses:** staging, one new test teacher (the trial's AI credits), one test course,
one test student added without an email address, one short PDF of questions and
one of answers. No real person's data.

**Seeing that the AI has started** without the worker's log: the task's `meta` in
`tasks/status` has a `step`, written just before the AI call ("Grading" for a
grading). Ask every second, and cancel 2 seconds after that step appears. The
charge proves it: above 0 means the AI was working. 0 means the cancel was too
early, "completed" too late; then try that step once more, within the limits.

Why a real one: the tests use a fake AI. Only a real worker shows that a call
already sent to the provider finishes after a cancel, and is billed once.

## Steps

1. Note the teacher's balance.
2. **Cancel an upload while the AI reads it.** Upload the PDF as an assignment.
   When the AI has started, `POST /api/v1/tasks/cancel/{id}`.
   - At once: `cancelled`, `charge_pending: true`, "Cancelled. You'll be charged
     only for the work the AI had already done."
   - When the call ends: `charge_pending: false`, and the sentence with the
     amount. No assignment appears, and no new AI call starts.
   - The balance is down by exactly that amount. The usage history has the charge
     once, with its note. Nothing is still held.
3. **Upload the same file again** and let it finish. It becomes an assignment
   and is charged as usual. Then upload the student's answers to it.
4. **Cancel a grading while the AI marks it**, with the same checks. The paper
   shows no grade.
5. **Grade that paper again at once**, while the cancelled call still runs. The new
   task stays `processing`, then grades the paper. It is charged once.
   This also proves the 15-second retry on a real worker and queue: the new
   task's step becomes "Grading" again within about 15 seconds of the cancelled
   call ending, and it ends with a grade.
6. **Cancel a task before a worker takes it**, if the queue allows it: "Cancelled.
   You weren't charged." and the balance doesn't move. No AI cost.
7. Compare the balance with step 1: the difference is the sum of the charges in
   the usage history.

If any check fails, stop, keep the task ids, and don't release.

Afterwards, delete the test course, assignment and paper through the app.
