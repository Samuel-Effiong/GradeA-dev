# Lesson content is now text (frontend note)

**This is a breaking change for any screen that reads lesson `content` as an
object.** From 2026-12-31 the API sends it as text: the same document, as a
JSON string, the way assignments send `raw_input`. Deploy the frontend change
together with this one.

## Reading: `JSON.parse(lesson.content)`

The document inside is the same as before. These replies carry `content`:

| Reply | Teacher | School admin |
| --- | --- | --- |
| Read a lesson | `GET lessons/{id}` | `GET school-admin/departments/{id}/lessons/{lesson_id}` |
| Save a lesson | `PATCH lessons/{id}` | `PATCH school-admin/departments/{id}/lessons/{lesson_id}` |
| Read a version | `GET lessons/{id}/versions/{number}` | `GET school-admin/departments/{id}/lessons/{lesson_id}/versions/{number}` |
| Restore a version | `POST lessons/{id}/versions/{number}/restore` | `POST school-admin/departments/{id}/lessons/{lesson_id}/versions/{number}/restore` |
| Upload a file | `POST lessons/upload`, `POST departments/{id}/lessons/upload` | `POST school-admin/departments/{id}/lessons/upload` |
| Copy a lesson | `POST lessons/{id}/copy` | (none) |

Lists, search results and version lists still have no `content`. A lesson
made with AI is read with `GET lessons/{id}` once its task is done.

## Saving: both shapes work

Send `content` as text (`JSON.stringify(document)`) or as the object, as you
do today. Saves need no change.

- The reply always has text, whichever you sent.
- Text that is not a document gets the same 400 as before:
  `Expected a document.`
- To check whether a lesson changed, compare the parsed documents, not the
  text: the order of the keys inside it can differ between a save's reply and
  a later read.

## Unchanged

- The `ETag` and `If-Match` rules, the size limit, search, downloads and
  version history.
- Assignments, submissions and the library.
