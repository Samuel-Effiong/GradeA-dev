# D + F2: spec conflicts and gaps

Rule: the Backend Requirements PDF (the founder's document) binds over 01a, 03, 03a and 05, which were derived from it (01a D-03). "Plan" is `STEP0_PLAN.md`; "Sheet" is `OWNER_SHEET.md`. I read all 13 pages of the PDF.

## Conflicts

- **C-1. BE-F-08 vs Founder Checklist CL-A5.** The checklist says teachers submit to the shared library and the admin approves. BE-F-08 says members add directly and the admin may not create. BE-F-08 binds (01a D-03). We do **not** build approval columns. If the owner wants approval later, it is a new epic. The sheet asks one line of confirmation (Q7); the plan builds no approval step unless the owner answers B.
- **C-2. 03a §2.11 vs the code on library shape.** 03a assumes a nullable `Assignment.course`. `Assignment.course` is NOT NULL with CASCADE (`assignments/models.py:70-72`). Changing it touches the most-used table. Plan §8.1 recommends a content-bearing entry instead. Sheet Q6.
- **C-3. 03a §2.3 `Tag.department` CASCADE vs BE-F-12.** CASCADE would silently untag content when a department is deleted. Plan uses PROTECT (same as F1 gap C-5). 03a needs an amendment.
- **C-4. 03a/05 "two flags" (`can_edit_lessons`, `can_edit_library`) vs the built ONE flag.** F1 owner Q2 chose one switch (`DepartmentMembership.can_edit`). D/F2 follow the built behaviour. 03a/05 are out of date.
- **C-5. 03a/03 put Department in `classrooms`; the code has it in `departments`.** Doc fix only.
- **C-6. BE-D-09 DOCX and BE-D-07 version history vs 05's working default "fast-follow".** The PDF binds: BE-D-09 is a requirement ("Support export to PDF and DOCX"), BE-D-07 is a requirement as worded in the PDF ("Support draft and published states and retain version history"). 01a marks FR-D-07 and FR-D-09 as SHOULD. The plan builds them as the last slices (S5 DOCX part, S9) and asks the owner (Q3, Q5) because they cost days. Not a scope cut proposal.
- **C-7. BE-D-03 "the teacher's grade-level setting" vs the code.** No such setting exists anywhere in the code. Plan §0 finding 2. Sheet Q4.
- **C-8. BE-D-03 "Lesson upload is zero-credit" vs the existing upload path.** The only upload path (`prepare_ai_content`) reads images with the vision model, which spends credits. Lesson upload cannot reuse it for images. Plan §0 finding 1. Sheet Q2.
- **C-9. BE-D-06 "no residual reference to the source" vs 03a §2.6 "copy a lesson".** 03a does not store a source id, which is consistent. We also do not store one (not even without a foreign key). Sheet Q10.
- **C-10. BE-A-01 vs lesson copy and export events.** BE-A-01 lists lesson create/update/delete but not copy or export. The audit enum has `LESSON_*` create/update/delete, `LIBRARY_ADD/EDIT/COPY`; `LESSON_COPY` and `LIBRARY_DELETE` are missing. Plan adds both (and an export event). Needs owner-approved labels (W16).
- **C-11. BE-G-07 (teacher in no department: empty, well-formed, not an error) vs BE-G-08 (Individual Teacher has no Department; enforced server-side).** Same resolution as F1 C-6: list routes answer 200 empty for any teacher; detail routes answer 404.
- **C-12. FR-F-07 "restricted members retain read" vs BE-G-04 "read, add, edit and copy".** A restricted member may still copy out of the library (copy is a read of the entry plus a write into the member's own course). Plan §8.3. Not a spec conflict, but worth stating so it is not "fixed" later.

## Gaps (the spec does not decide)

- **G-1. Move vs copy when sharing a lesson with a department.** A4 says "placing it in a Department". Sheet Q1.
- **G-2. Lesson upload file types.** BE-D-02 says "existing lesson document". Sheet Q2.
- **G-3. Behaviour on an edit conflict.** NFR-REL-08 requires the mechanism; the behaviour is silent. Sheet Q9.
- **G-4. Who may delete department lessons and library entries.** Silent. Sheet Q11.
- **G-5. Admin's rights in the library beyond "may not create".** Silent. Sheet Q12.
- **G-6. Whether lesson text is searchable and whether search forgives typos.** FR-D-10 lists title, subject, unit and last-edited date only. Sheet Q8.
- **G-7. Estimate vs balance at AI lesson creation.** A8 says advisory; the existing door refuses. Sheet Q13.
- **G-8. Department-scoped tags: part of this work or before it.** A3 and BE-C-02/C-06 require them for department content. Sheet Q14.
- **G-9. Personal lessons when a teacher leaves.** BE-F-12 covers department content only. Sheet Q15.
- **G-10. Limits** (lessons per teacher, library entries per department, bulk size). Silent. Sheet Q18.
- **G-11. What a lesson's "last edited by" shows after the teacher is removed or deleted.** F1 gap G-5/G-20 chose captured name text; applied here. Needs no owner answer unless the owner wants the name hidden after removal.
- **G-12. Who may export (PDF) a department lesson.** Any member who can read it (reading is enough; export is a render of what they can see). Plan §9 test 17.
- **G-13. Status of a copy.** Copies land as DRAFT with no due date, like assignment copies (E2). Spec silent.
- **G-14. Whether a department lesson's attribution is the admin when the admin creates it.** FR-F-05 says admin-created lessons record the admin as creator and the department as owner. Applied.
- **G-15. Export of a draft lesson.** Allowed for people who can read drafts (owner, and members for department lessons). Spec silent.
- **G-16. AI lesson length and structure.** Silent; the plan fixes sections (title, objectives, materials, steps, assessment) in the prompt and verifies structure in a test, not quality.
- **G-17. Search across both personal lessons and department lessons in one list.** Spec says search "both Department surfaces" (FR-F-13). The plan returns one list filtered by an owner scope selector; mixing personal and department results in one list is allowed but each row says where it lives.
- **G-18. Retrieval interface consumers.** E4 and H will call it; neither exists yet. Built and tested alone.
- **G-19. Docs numbering.** 03_architecture sections cited by NFRs as "§3.4/§3.5" do not exist (F1 G-17). Not used.
- **G-20. Frontend dependency.** The 412 conflict flow, the "Created with AI" label, and the notices W1/W2 need front-end work. Not a backend requirement but needs flagging to the SM.
- **C-13. BE-D-09 "export to PDF" vs the deployed worker.** The renderer refuses gevent; Railway's worker is gevent. PDF renders in the web process (Q17).
- **G-21. Keeping the original upload.** Silent. Q2.
- **G-22. Who may see a teacher's personal lessons beyond the teacher.** Silent. none: BE section 5.2 decides it, no question.
- **G-23. Draft visibility inside a department.** Silent. Q16.
