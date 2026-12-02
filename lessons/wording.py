"""Every user-facing text of the lesson upload and export paths (D/F2,
owner-approved 2026-11-28, W3-W24 of docs/evidence/epic-d-f2/OWNER_SHEET.md).
A change to a text is one edit here and needs the owner again.

The lead's lesson code imports from here too; add its approved texts here
rather than in a second module.
"""

# W3: the file type is not allowed (a variant of FILE_TYPE_UNSUPPORTED).
FILE_TYPE_UNSUPPORTED = (
    "This file type isn't supported. Upload a PDF or a Word document."
)
# W4: the file cannot be opened at all. Kept for reference: the upload path
# reuses FILE_UNREADABLE's existing approved text, which fits (SM, 2026-11-30).
FILE_UNREADABLE = "We couldn't open this file. Try another copy of it."
# W5: the file has no readable text (a scan or a photo).
FILE_NO_TEXT = (
    "We couldn't find any text in this file. It may be a scan. Upload a PDF "
    "or Word document that contains text."
)
# W19: the PDF cannot be made right now (busy). The text assignment PDF
# downloads already show (assignments/views.py download_pdf).
PDF_BUSY = "The server is busy generating PDFs right now. Please try again in a moment."
# W21: after uploading a file that had pictures.
PICTURES_NOT_IMPORTED = (
    "Pictures in your file weren't imported. Add them in the editor if you "
    "need them."
)

# --- the lesson core (S1, the lead) ---------------------------------------------

# W6 (Q9 A): a save made from an older version is refused. {time} is shown in
# UTC as "3:05 PM UTC on Nov 30, 2026" (owner, 2026-11-30, answer B;
# lessons.service.edit_time_display); the body's params carry it as ISO 8601.
EDIT_CONFLICT = (
    "{name} saved a newer version of this lesson at {time}. Reload to see their "
    "changes, or save yours as a new lesson."
)
# W7: a save that does not say which version it was made from.
VERSION_REQUIRED = "This lesson has changed. Reload it and try again."
# W15 (Q18), its lesson form.
LIMIT_REACHED = (
    "You've reached the limit of {limit} lessons. Delete some, then try again."
)
# L1, L2, L3: approved by the owner on 2026-11-30.
TOO_LARGE = "This lesson is too long. A lesson can have up to 500 KB of text."
TOO_MANY_TAGS = "A lesson can have up to 50 tags."
# L3 (S6, Q11 B): a member with editing on who did not add the department lesson.
DELETE_NOT_ALLOWED = (
    "Only the teacher who added this lesson or your school admin can delete it."
)

# --- create with AI (S4, the lead; W9 and W23, approved 2026-11-28) -------------

# W23: the topic of the create-with-AI form is under 3 characters.
TOPIC_TOO_SHORT = "The topic is too short. Write at least 3 characters."
# W9 (Q13 A part 2): no lesson came out of the AI call; nothing was charged.
GENERATION_FAILED = "We couldn't create the lesson. You weren't charged. Try again."
