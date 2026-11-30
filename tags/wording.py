"""User-facing text added to tags by D/F2 C2 (department tags and merge).

DRAFTS T1-T3, sent to the owner through the SM on 2026-11-30; not to ship
before approval. T4, the activity log label "Tag merged", lives with the
other labels in audit/enums.py (AuditAction.TAG_MERGE). A change to a text
is one edit here and needs the owner again. The C1 texts stay in
AutoGrader/reason_codes.py, where they were approved.
"""

# T1 is the text of the merge-into-itself reason
MERGE_SAME = "Choose a different tag to merge into."
# T2 is the text of the merge-across-types reason
MERGE_TYPE_MISMATCH = "You can only merge tags of the same type."
# T3 is the text of the department tag name taken reason
DEPARTMENT_NAME_TAKEN = 'This department already has a {tag_type} tag named "{name}".'
