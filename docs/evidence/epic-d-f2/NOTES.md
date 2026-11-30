# Epic D/F2 build notes

## Known limits

- **Word export: numbered lists can continue each other's numbering** (S5,
  `lessons/export.py`, accepted by the SM on 2026-11-30 as a known limit).
  Every numbered list uses Word's built-in "List Number" style, and
  python-docx cannot start a new numbering instance. Two separate numbered
  lists in one lesson may therefore number as 1, 2, 3 then 4, 5 instead of
  restarting at 1. All text and structure are kept. The PDF export is not
  affected: it uses HTML `<ol>`, which restarts each list.

## Possible follow-ups

- **School admin download of a department lesson (PDF, Word)** (S6, SM
  2026-11-30: a possible follow-up, not a gap). The admin reads, saves and
  deletes department lessons on `school-admin/departments/{id}/lessons/{pk}`;
  the download routes (`lessons/{pk}/download-pdf|download-docx`) are for
  teachers, so members can download department lessons and the admin cannot
  yet. Adding it means two admin-prefix routes reusing the export views.
