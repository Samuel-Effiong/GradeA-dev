# Course Topics removed: frontend note

Owner, 2026-12-16: "remove the topics implementation". A unit is now a
**Unit tag** on an assignment (`tag_type: "UNIT"`, the tags API). There is no
unit or topic at the course level any more.

Rulings: existing topics are deleted, not turned into tags (1B); the three
analytics that read topics now read Unit tags (2A); the API goes in one
release, with no transition period (3A).

All paths below sit under `/api/v1/`. Routes have **no trailing slash**.

## 1. Routes removed

Each now answers **404**.

| Method | Path | Was |
|---|---|---|
| GET, POST | `topics` | list / create topics |
| GET, PATCH, DELETE | `topics/{id}` | read / edit / delete one topic |
| POST | `course/{id}/topics` | create several topics in a course |
| PATCH | `assignments/{id}/associate-topic` | attach a topic to an assignment |

To put an assignment in a unit, use the tags API: create or reuse a tag with
`tag_type: "UNIT"` and attach it to the assignment (see the tags docs).

## 2. Fields removed from answers

| Where | Field |
|---|---|
| Course answers (list, detail, create, update) | `topics`, `topic_names` |
| Assignment answers (list, detail, create, text/extraction views) | `topic` |
| Teacher dashboard, `teacher-admin/dashboard/courses/{course_id}` → `performance` | `average_assignment_grade_by_topic` |
| Teacher dashboard, `teacher-admin/dashboard/assignments/{assignment_id}` | `unit` (it held the topic name) |
| Task context (`additional_ids`) on assignment background tasks | `topic_id` |

## 3. Fields removed from request bodies

Old clients may still send these. The server **ignores** them: no error, no
effect.

| Route | Field |
|---|---|
| `POST course`, `PATCH course/{id}` | `topics`, `topic_names` |
| `POST assignments`, `POST assignments/create-async` | `topic` |
| `PATCH assignments/{id}`, `PATCH assignments/{id}/update-async` (JSON and `raw_input`) | `topic` |
| `POST assignments/upload-async` | `topic`, `topic_id` |
| `POST assignments/generated-drafts/{message_id}/save` | `topic` |
| `POST submissions-credit-estimate` (multipart) | `topic_id` |

Please stop sending them anyway; push 2 removes the last server-side traces.

## 4. New fields

### 4.1 Course dashboard: average grade by unit

`GET teacher-admin/dashboard/courses/{course_id}` → `performance.average_assignment_grade_by_unit`
replaces `average_assignment_grade_by_topic`.

```json
"average_assignment_grade_by_unit": [
  {"unit_tag_id": "3f6c…", "unit_tag_name": "Fractions", "avg_score": 78.5},
  {"unit_tag_id": "9a21…", "unit_tag_name": "Decimals",  "avg_score": 64.0},
  {"unit_tag_id": null,     "unit_tag_name": null,       "avg_score": 71.2}
]
```

- One row per Unit tag used by graded work in the course.
- An assignment with several Unit tags counts toward each of them.
- The **last row**, with `unit_tag_id: null` and `unit_tag_name: null`, is
  graded work in **no unit**. It is there only when such work exists. Show it
  as e.g. "No unit".
- `[]` when nothing is graded. While tags are switched off (`TAGS_ENABLED`
  off) there are no unit rows, so all graded work shows in the single null row.

### 4.2 Assignment dashboard: the assignment's units

`GET teacher-admin/dashboard/assignments/{assignment_id}` → `unit_tags`
replaces `unit`.

```json
"unit_tags": [{"id": "3f6c…", "name": "Fractions"}]
```

- Sorted by name. `[]` when the assignment has no Unit tag, or tags are off.

### 4.3 Weekly summary sentence

The weekly teacher summary now names a Unit tag, not a topic:

> Several at-risk students are struggling on work in the unit 'Fractions'.

(Wording owner-approved 2026-12-16.)

## 5. Caching

The two dashboard answers above use new cache keys, so no old cached answer
with `topic` fields is served after the release.

## 6. What comes later (push 2)

A second, later release drops the old `topic_id` columns and the topics table
from the database. It changes nothing in the API beyond this note.
