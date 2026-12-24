# Epic E2: notes for the frontend

## Excused work: which button to show (2026-12-23)

Whether a student is excused from an assignment now comes back on the
teacher's pages, so the page can show "Excuse" or "Remove excuse".

- `GET /api/v1/assignments/{id}/excused` (new) lists every student enrolled
  in the assignment's course, whether or not they handed the work in.
  Withdrawn students are left out. Rows are ordered by first name, last
  name, then id, and paginated (`page`, `page_size`, at most 100). Each row
  has `student_id`, `student_name`, `has_submission`, `submission_id` (null
  when the student handed nothing in), `excused` (true/false) and
  `excused_at` (null when not excused). This list is where students with
  missing work appear.
- `GET /api/v1/submissions` and `GET /api/v1/submissions/{id}`: a teacher's
  rows now carry `excused` and `excused_at`. Students' replies do not change
  and have neither key.
- After `POST` or `DELETE` on `assignments/{id}/excused`, the next read of
  any of these shows the change.
- The GET follows the same rules as POST/DELETE. While the grade-categories
  switch is off it is a 404. It is for teachers only (a student or a super
  admin gets 403), and another teacher's assignment is a 404.
