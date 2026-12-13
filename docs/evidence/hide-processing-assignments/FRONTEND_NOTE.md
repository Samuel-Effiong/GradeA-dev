# Frontend note: an assignment appears only when it is ready

Applies to `POST /api/v1/assignments/create-async` (typed assignments created in
the background). The plain `POST /api/v1/assignments`, uploads, PATCH and
`update-async` don't change, except for the new 409 below.

## What changes

1. **The new assignment is not in any list until processing succeeds.** This
   covers the assignment list, the course page, counts and dashboards. To show
   it as "processing", use the `task_id` from the 202, not the list.
2. **If processing fails or is cancelled, the assignment never appears.** Show
   the task's error and let the teacher submit again. The same title and text
   are accepted. We don't keep the typed text, so keep it in the form until the
   task completes.
3. **While it is processing, `GET /assignments/{assignment_id}` works** for its
   teacher (`status` is `DRAFT`, and there are no points or question count yet).
   Every other action on that id (edit, publish, delete, upload) is a 404 until
   it is ready. After a failure or a cancel, the GET is a 404 too.

## What stays the same

- The 202 body: `assignment_id`, `task_id`, `message`, `requested_status`. The
  assignment has that same `assignment_id` once it is ready.
- `GET /tasks/status/{task_id}`. While processing and after success,
  `resource_id` and `additional_ids.assignment_id` hold the assignment's id.
  After a failure or a cancel they are empty.

## New error: 409 `ASSIGNMENT_STILL_PROCESSING`

Both create routes return it when the same course, title and text are already
being processed (for example, a double click). Nothing is charged.

- Message: "We're still working on an assignment with this title and text."
- What to do: "Wait for it to finish, or change the title."
- `params.task_id`: the task already running, so the page can follow that one.
  It can be missing.

Once that assignment is ready, the same request gets the existing 409
`ASSIGNMENT_ALREADY_EXISTS`.

## Suggested flow

POST, keep the form's text, then poll the task. On `completed`, open
`/assignments/{assignment_id}` and refresh the lists. On `failed`, show the error
over the filled form.
