# Student summary refresh: one at a time (frontend note)

Backend change, 2026-12-29. **Nothing in the frontend has to change for the
fix to work.** The changes below are optional and make it look right.

## What changed

- `GET courses/{id}/student-summary?student_id=..&refresh=true` (and the
  first-summary call without `refresh`) no longer starts a second AI summary
  while your own one for the same student and course is still waiting or
  running. It starts nothing, charges nothing, and answers in the same shape
  as today, with the **running task's `task_id`**. Poll that id as usual.
- While that task runs, `ai_student_summary_out_of_date` (teacher dashboard,
  `dashboard/students/{course_id}` rows) and `summary_out_of_date` (the stored
  summary's reply) read **false**, so the refresh button hides by itself.
  When the task ends they are worked out as before: after a success the
  summary is up to date; after a failure the flag is true again and the button
  comes back.
- The same holds while the system writes the summary by itself (the daily
  refresh, or the refresh after a grade): the flag reads false, the
  in-progress field true, and a click returns your own task id. It finishes
  when that summary is saved (no second charge), or writes the summary
  itself if that run fails (charged as a normal refresh).
- The finished task's result also carries `summary_refresh_in_progress`
  (false), beside `summary_out_of_date`.
- A task still waiting or running after about 20 minutes is treated as stuck:
  it blocks nothing and hides nothing.

## Suggested frontend changes (optional)

1. Disable the refresh button as soon as it is clicked, and show
   "Refreshing..." while you poll the task id it returned.
2. If you want to know a refresh is running (for example after a page
   reload), read the new fields:
   - `ai_student_summary_refresh_in_progress` (true or false) on each
     dashboard student row;
   - `summary_refresh_in_progress` (true or false) in the stored summary's
     reply.

   Both are optional: older code that ignores them still works.

## Unchanged

- The reply shape when a task is started (`file_name`, `task_id`).
- The task poller, cancel, and the finished task's result.
- No new messages and no new error codes.
