"""User-facing text added to tags by D/F2 C2 (department tags and merge).

T1-T3 approved by the owner on 2026-11-30; W1-W3 (C3 lesson tags) on
2026-12-03 (W3, the type label "Lesson", is tags.models.TagType.LESSON).
T4, the activity log label "Tag merged", lives with the other labels in
audit/enums.py (AuditAction.TAG_MERGE). A change to a text
is one edit here and needs the owner again. The C1 texts stay in
AutoGrader/reason_codes.py, where they were approved.
"""

# T1 is the text of the merge-into-itself reason
MERGE_SAME = "Choose a different tag to merge into."
# T2 is the text of the merge-across-types reason
MERGE_TYPE_MISMATCH = "You can only merge tags of the same type."
# T3 is the text of the department tag name taken reason
DEPARTMENT_NAME_TAKEN = 'This department already has a {tag_type} tag named "{name}".'

# C3 W1: LESSON_IN_USE, deleting a lesson that is a Lesson tag on items
LESSON_IN_USE = "This lesson is the Lesson tag on {affected_count} items."
LESSON_IN_USE_REMEDIATION = (
    "Delete it anyway to remove that tag from them. The items are kept."
)
# C3 W2: LESSON_TAG_RENAME_NOT_ALLOWED
LESSON_TAG_RENAME_NOT_ALLOWED = "A Lesson tag takes its name from its lesson."
LESSON_TAG_RENAME_NOT_ALLOWED_REMEDIATION = "Rename the lesson instead."
