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
