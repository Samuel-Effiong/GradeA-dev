"""Every user-facing text of the shared library (D/F2 S7), in one place.

Approved texts are reused from where they already live (D/F2 W8, W15, W16;
F1 W10; E2 W7-W10). LB1-LB4 were approved by the owner as written on
2026-11-30 (through the SM); a change to any text here needs the owner again.
"""

# D/F2 W8 (approved 2026-11-28): an admin adds while the department's
# library_admin_may_author is off.
ADMIN_MAY_NOT_ADD = (
    "School admins can't add assignments to the shared library. Ask a teacher "
    "in the department to add it."
)
# D/F2 W15 (approved 2026-11-28), its assignments form (Q18: 2,000 per
# department).
LIMIT_REACHED = (
    "You've reached the limit of {limit} assignments. Delete some, then try again."
)

# LB1-LB4: owner-approved 2026-11-30.
# LB1: a save made from an older version (the library form of W6). {time}
# reads in UTC, "3:05 PM UTC on Nov 30, 2026" (owner answer B, as W6); the
# body's params carry it as ISO 8601.
EDIT_CONFLICT = (
    "{name} saved a newer version of this library assignment at {time}. Reload "
    "to see their changes."
)
# LB2: a save that does not say which version it was made from (W7's form).
VERSION_REQUIRED = "This library assignment has changed. Reload it and try again."
# LB3: a member who did not add the entry tries to remove it (Q11 B).
DELETE_NOT_ALLOWED = (
    "Only the teacher who added this library assignment, or a school admin, can "
    "remove it."
)
# LB4: the school admin tries to edit an entry (Q12 A).
ADMIN_MAY_NOT_EDIT = (
    "School admins can't edit library assignments. Ask a teacher in the "
    "department to edit it."
)

# Copy-in of an assignment with no questions yet (for example, still being
# read). Owner-approved word for word, 2026-12-18 (B, through the SM).
NOT_READY_TO_COPY = (
    "This assignment isn't ready to copy yet. Wait until its questions are "
    "ready, then try again."
)
