# Performance by Subject, Unit and Lesson: frontend note

Owner, 2026-12-22: questions 1-9 all A, and the three sentences below were
approved as written. Everything here is dark (404) while `TAGS_ENABLED` is
off. All paths sit under `/api/v1/`. Routes have **no trailing slash**.

Counted in every figure: graded work by students still in the course.
Excused work is left out, and missing work does not count as 0. An
assignment with several tags of one type counts once in each, so rows do not
add up to the course average.

## 1. Teacher: `GET teacher-admin/dashboard/tag-performance` (new)

| Parameter | |
|---|---|
| `tag_type` | required: `SUBJECT`, `UNIT` or `LESSON` |
| `course_id` or `session_id` | exactly one |
| `student_id` | optional: that student's results only |
| `tags` | optional: only work carrying every one of these tags, as on `GET assignments` |
| `ordering` | `name` (default), `average`, `-average` |
| `page`, `page_size` | the usual paginator (20 per page, at most 100) |

```json
{
  "count": 2, "next": null, "previous": null,
  "results": [
    {"tag_id": "…", "name": "Fractions", "lesson_id": null,
     "average": 72.5, "assignment_count": 4, "student_count": 28,
     "graded_count": 101}
  ],
  "untagged": {"average": 64.0, "assignment_count": 3, "student_count": 27,
               "graded_count": 70}
}
```

- `untagged` is the work with no tag of this type. It is the same on every
  page, and null when there is none.
- LESSON rows: `lesson_id` is set only when the teacher can open the lesson
  now. Otherwise it is null and the row keeps the lesson's last title, so do
  not link it.
- Sending both `course_id` and `session_id`, or neither, is a 400 with
  **"Choose either a course or a session."**
- A course, session or student the teacher cannot reach is a 404.

## 2. School admin: `GET school-admin/dashboard/tag-performance` (new)

| Parameter | |
|---|---|
| `tag_type` | required: `SUBJECT`, `UNIT` or `LESSON` |
| `session_id` | required: one of the school's sessions |
| `ordering` | `name` (default), `average`, `-average` |
| `page`, `page_size` | the usual paginator |

```json
{
  "count": 2, "next": null, "previous": null,
  "results": [
    {"name": "Fractions", "lesson_id": null, "average": 71.2,
     "student_count": 140, "too_few_students": false},
    {"name": "Vectors", "lesson_id": null, "average": null,
     "student_count": null, "too_few_students": true}
  ],
  "untagged": {"average": 66.1, "student_count": 88, "too_few_students": false},
  "other_lessons": null,
  "minimum_students": 5,
  "notice": null
}
```

- Released grades only.
- SUBJECT and UNIT: teachers' own tag names, merged across teachers by
  spelling. No teacher, course, student or tag id appears anywhere.
- LESSON: one row for each of the school's published department lessons, with
  its `lesson_id`. All other lesson-tagged work (teachers' own lessons,
  department lessons in draft) is the single `other_lessons` figure, with no
  titles. `other_lessons` is null for SUBJECT and UNIT.
- **Privacy floor.** A figure from fewer than `minimum_students` (5) different
  students has `too_few_students: true` and no `average` or `student_count`.
  This applies to `untagged` and `other_lessons` too. When any figure on the
  response is hidden, `notice` holds the sentence to show:
  **"Averages aren't shown for groups of fewer than 5 students, to protect
  their privacy."** Otherwise `notice` is null.
- Ordering by average puts hidden rows last, by name.
- No `session_id` is a 400 with **"Choose a session to see this report."** A
  session from another school is a 400 with the existing message for that.
- Teachers and students get a 403.

## 3. Filters on existing lists

### `GET submissions?tags=<id>,<id>`

Teachers only. It keeps the papers for work carrying every one of those tags.
A student who sends `tags` gets a 403, as with the other teacher-only filters.

### `GET teacher-admin/dashboard/students/{course_id}?tags=<id>,<id>`

With `tags`:

- `assignment_history`, `assignment_assigned`, `assignment_submitted`,
  `best_assignment` and `worst_assignment` narrow to the work carrying every
  tag named.
- A new field, `tag_average_grade`, is the student's average over that work
  (label it "average for this tag"). It is null when none of their work
  counts.
- `average_grade`, `grade_trend` and `at_risk` stay the course's, unchanged.

Without `tags`, the answer is exactly as before, and `tag_average_grade` is
not in it.

## 4. A figure that moves

The course dashboard's by-unit average,
`teacher-admin/dashboard/courses/{course_id}` →
`performance.average_assignment_grade_by_unit`, now follows the same rule as
the reports: withdrawn students' work and excused work no longer count. A unit
can show a different number than before for the same grades.
