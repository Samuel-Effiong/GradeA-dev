# Epic D/F2 build notes

## Known limits

- **Word export: numbered lists can continue each other's numbering** (S5,
  `lessons/export.py`, accepted by the SM on 2026-11-30 as a known limit).
  Every numbered list uses Word's built-in "List Number" style, and
  python-docx cannot start a new numbering instance. Two separate numbered
  lists in one lesson may therefore number as 1, 2, 3 then 4, 5 instead of
  restarting at 1. All text and structure are kept. The PDF export is not
  affected: it uses HTML `<ol>`, which restarts each list.

## Decisions

- **Lesson export audit event: DATA_EXPORT, not a new LESSON_EXPORT** (S5,
  `lessons/export_views.py`, SM ruling 2026-11-30). Each PDF or Word
  download records the existing DATA_EXPORT event ("Data export") with
  target_type "Lesson" and counts only (`file_count`, `file_size_bytes`),
  exactly as assignment PDF downloads do. The plan (STEP0_PLAN §12 item 8
  and the S7 line) names an export event; DATA_EXPORT is that event, so no
  new enum value, label or metadata allow-list entry was added.
- **The upload route sits before the lesson router** (`lessons/urls.py`):
  the router's `lessons/{pk}` accepts any segment and would otherwise catch
  `lessons/upload`. Pinned by
  `lessons.tests_upload_export_views.UploadTests.test_upload_is_not_caught_by_the_lesson_detail_route`.
