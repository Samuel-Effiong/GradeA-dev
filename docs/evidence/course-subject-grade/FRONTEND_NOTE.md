# Frontend note: a course's subject and grade level

Teachers can now give a course a subject and a grade level. Both are optional.

- **Subject:** every new assignment in the course gets it as a tag.
- **Grade level:** AI writes new assignments for that grade, unless the teacher
  asks for another.

There are no new routes. Nothing breaks if you change nothing.

## The course fields

`POST /api/v1/course`, `PATCH /api/v1/course/{id}`, and the course list and
detail.

| Field | Use | Value |
|---|---|---|
| `subject_tag_id` | send | the id of one of the teacher's Subject tags, or `null` to clear it |
| `subject` | read | `{"id": "...", "name": "Biology"}`, or `null` |
| `grade_level` | send and read | `"K"`, `"1"` to `"12"`, `"HIGHER_ED"`, or `null` |

- A field left out of a PATCH doesn't change. To clear one, send `null`; an
  empty string is refused for the grade.
- A tag that isn't one of the teacher's own Subject tags gets a 400 on
  `subject_tag_id`. This can happen when the tag was just deleted, so reload the
  dropdown.
- Students never receive these fields.
- If tags are switched off on the server, `subject` is missing from the reply.
  Hide the subject dropdown then. The grade level still works.

## The subject dropdown

Fill it from `GET /api/v1/tags?tag_type=SUBJECT`. It is paginated, so load every
page or search with `q`. Teachers pick an existing subject here; they can't type
a new one.

## Setting an assignment's tags: please check this

`PUT /api/v1/assignments/{id}/tags` replaces the whole set of tags. If the page
creates an assignment and then sends only the tags the teacher typed, **it
removes the course's subject**.

Before that PUT, load the assignment, take its current tags, add the new ones and
send them all. Do this after every kind of create, because the create reply may
not show the subject yet. For background creates and uploads, wait until the task
succeeds: an assignment has no subject while it is processing.

The subject is added just after the assignment is saved, so a task can show
`SUCCESS` a moment before the subject is there. If the course has a subject and
the assignment doesn't show it yet, load the assignment again before the PUT. Try
this only for a second or two, then carry on: the teacher may have removed the
subject, or the assignment may already have the maximum of 50 tags.

## What to expect

- The subject is added once, when the assignment is created. If the teacher
  removes it, it stays off.
- Changing the course's subject affects new assignments only.
- Moving an assignment to another course doesn't change its tags.
- A copied assignment keeps its own tags and also gets the subject of the course
  it is copied into.
- Renaming or merging a subject updates the courses using it. Deleting one
  leaves those courses with no subject. The count on the delete screen covers
  tagged items only, not courses. Reload any open course page afterwards.

## Texts (approved by the owner)

| Where | Text |
|---|---|
| Subject label | Subject (optional) |
| Subject help | Added to every new assignment in this course. |
| Grade label | Grade level (optional) |
| Grade help | AI writes new assignments for this grade unless you ask for another. |
| Empty subject dropdown | You don't have any subjects yet. |
