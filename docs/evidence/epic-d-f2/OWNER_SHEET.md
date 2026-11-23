# Lessons and the department shared library: questions and wording for the owner

These are all the questions in one place. Each says what it means, where the answer comes from (the Backend Requirements, or "the spec is silent" when it is our own inference), the options and what each one costs, and what we recommend. You can answer in one reply, for example "Q1 A, Q2 B, Q3 recommended".

The plan is in `STEP0_PLAN.md`. In short: lessons (a teacher's own, or a department's) with upload, AI creation, copy, search, PDF; and the department's shared assignment library. About 21 to 25 working days, depending on Q3 and Q5 (23 with our recommendations).

## Questions

**Q1. How does a teacher share a personal lesson with a department?**
What it means: a lesson has one owner (a teacher or a department). Sharing means putting it in the department. We have to choose whether that moves the lesson out of the teacher's own list or makes a second copy in the department.
Spec basis: BE assumption A4 says sharing is done by placing the lesson in a department, not by co-owning. It does not say move or copy.
Options:
- A. Copy. The department gets its own copy; the teacher keeps theirs. Later edits to one never change the other. Costs nothing in credits.
- B. Move. The lesson leaves the teacher's list and becomes the department's. No duplicates, but a teacher can lose the lesson they wrote, and moving it back needs another step.
- C. Both buttons ("Add a copy to the department" and "Move to the department").
Recommendation: A. It matches the "no residual reference" rule for copies (BE-D-06) and nobody loses their own work by mistake.

**Q2. Which files can a teacher upload as a lesson?**
What it means: upload is free of AI cost (BE-D-03), so we can only read text from files without using AI. Text PDFs and Word files can be read for free. Scanned PDFs and photos cannot; we can keep the file and let the teacher open it, but it will not show up when searching by words in the lesson.
Spec basis: BE-D-02 says "upload of an existing lesson document"; BE-D-03 says upload is zero-credit. The spec is silent on file types.
Options:
- A. PDF only.
- B. PDF and Word (.docx). Scans and photos are refused.
- C. PDF, Word, and images. Anything we cannot read is kept and marked "no searchable text".
Recommendation: C. Teachers have lesson plans in all of these, and refusing a file feels worse than keeping it unsearchable. File size stays at the current 10 MB limit (it rises when the Cloudinary plan is upgraded). Costs about half a day more than A for the Word reader.

**Q3. Do lessons need Word (.docx) export now, or is PDF enough?**
What it means: the PDF export reuses the engine already used for assignments. Word export needs a new library and a converter we write ourselves; complex layouts may not match exactly.
Spec basis: BE-D-09 says "Support export to PDF and DOCX". The architecture notes (X-9) recommend PDF first and Word only if teachers need to edit the exported file, not just print it.
Options:
- A. PDF now, Word as a final slice only if schools ask (0 extra days now).
- B. Both now (+1.5 days).
Recommendation: A for the first release, then ask schools. If observation and evaluation forms are the main use, PDF is what they need.

**Q4. Where does the grade level come from for AI lessons?**
What it means: the requirement says AI generation "respects the teacher's grade-level setting". We looked through the whole code and there is no such setting for a teacher today.
Spec basis: BE-D-03. The spec assumes the setting exists; it does not.
Options:
- A. A "grade level" choice on the create-with-AI form (for example K-2, 3-5, 6-8, 9-12, College), remembered from the last time.
- B. Also add a grade-level setting in the teacher's profile (needs the front end to build a screen).
- C. No grade level; the teacher writes it in the topic.
Recommendation: A. Smallest change that meets the requirement. B can follow when the front end has a settings screen.

**Q5. Do we build draft/published and full version history in this release?**
What it means: "draft or published" is a label on each lesson. Version history means every save is kept and a teacher can restore an earlier one. We always keep a version number and who/when last edited (needed to stop two people overwriting each other).
Spec basis: BE-D-07 "Support draft and published states and retain version history". The requirements file marks it as "should", and the earlier plan listed it as a possible follow-up.
Options:
- A. Draft/published and history, with restore (+1.5 days).
- B. Draft/published now; history and restore later.
- C. Neither now.
Recommendation: A, as the last slice of the build, so it cannot delay the safety work. It protects shared department lessons from a bad edit, which is exactly where it matters.

**Q6. How is a shared-library assignment stored?**
What it means: the library holds assignments, but today every assignment must belong to a course. A library entry has no course.
Spec basis: the spec is silent. The architecture notes assumed we change assignments so a course can be empty. That is the open question 17 in the roadmap.
Options:
- A. Allow assignments without a course. Library entries become special assignments. Risk: every place in the product that reads an assignment's course (grading, downloads, analytics, many tests) could meet an assignment without one, and teachers' course-based protection does not cover such a row.
- B. Give the library its own table that holds a copy of the assignment content. Library entries then never appear in any course screen or grading path. We reuse the same field list as assignment copy so the two cannot drift.
Recommendation: B. It protects the rule that a department gives access to nothing else (BE-F-10) by design, and leaves the most-used table alone. Cost is about the same.

**Q7. How should lesson search work?**
What it means: search must work well with hundreds of lessons (FR-D-10). We can search titles only, or titles and the lesson text. We can also forgive typos, but that needs a database extension we have not checked on the live host.
Spec basis: FR-D-10 lists "title, subject, unit and last-edited date". Searching the lesson text and typo tolerance are not in it.
Options:
- A. Filters plus title search.
- B. A, plus searching the lesson text (no new extension).
- C. B, plus typo tolerance (needs the extension; we would check the host first).
Recommendation: B.

**Q8. What happens when two teachers edit the same lesson at the same time?**
What it means: the second person to save would overwrite the first without knowing. The requirement is that this never happens silently.
Spec basis: NFR-REL-08 (optimistic concurrency) and BE-F-06 ("without it, no teacher can tell whether the version in front of them is the one they wrote"). The behaviour on a conflict is not specified.
Options:
- A. The second save is refused with a message showing who saved and when; the teacher can reload to see it or save their version as a new lesson.
- B. Last save wins, with a note. (Not recommended: someone's work is lost.)
Recommendation: A. The front end must build the "reload or save as new" choice; we will tell them.

**Q9. Does a copy show where it came from?**
What it means: copies must have no link to the original (BE-D-06). We can still keep a record of "copied from" for people to read.
Spec basis: BE-D-06 says no residual reference to the source. Whether a note is allowed is silent.
Options:
- A. Nothing on the copy. The activity log records who copied what.
- B. A plain text note on the copy ("Copied from the Maths department").
Recommendation: A. It keeps the copy fully independent; the log is enough for questions.

**Q10. Who can delete a department lesson or a library entry?**
What it means: members can add and edit, and the school admin can create lessons. Deleting shared content is a different level of risk.
Spec basis: the spec is silent (BE-F-04 and BE-F-08 list add, edit and copy, never delete). Deleting is also missing from the activity log's list of actions today; we would add "Library entry removed".
Options:
- A. Any member who is allowed to edit.
- B. The person who added it, and the school admin.
- C. Only the school admin.
Recommendation: B.

**Q11. What can the school admin do in the shared library?**
What it means: the spec says the admin may not create assignments in the library for now, and that this must be easy to change later. What else may the admin do?
Spec basis: BE-F-08, D-09. Reading and deleting by the admin are not mentioned.
Options:
- A. Read and remove entries, not create or edit.
- B. Read, edit and remove, not create.
- C. Read only.
Recommendation: A. The admin can tidy up the library without editing teachers' work. Allowing the admin to create later is a single stored setting, not a code change.

**Q12. If the AI lesson would cost more than the teacher has, what happens?**
What it means: before creating a lesson with AI we estimate the cost.
Spec basis: BE-B-04 (show whether it is enough), assumption A8 (the estimate is advisory), BE-B-05 (never lose submitted work). Nothing is lost here because no lesson exists yet.
Options:
- A. Same as assignment AI today: refuse before spending, with the existing "There aren't enough AI credits" message.
- B. Warn but let the teacher continue.
Recommendation: A. It matches what teachers already see, and a lesson has no earlier work to protect.

**Q13. Department tags: build the small tag change inside this work?**
What it means: tags on department lessons and library entries belong to the department so every member can reuse them. The tag feature does not support that yet.
Spec basis: A3 (tags shared inside a department) and BE-C-02, BE-C-06 (tags must carry over on copy).
Options:
- A. Include the small tag change here (about 1.5 days, already in the estimate).
- B. Wait for a separate tag task first (delays this work).
Recommendation: A.

**Q14. What happens to a teacher's own lessons if they leave the school?**
What it means: department lessons stay with the department. A teacher's personal lessons are theirs.
Spec basis: BE-F-12 covers only department content. The spec is silent on personal lessons.
Options:
- A. They keep their personal lessons (they are never shared with the school).
- B. They are copied to the school as a leaving step. (Not recommended; they may contain private material.)
Recommendation: A.

**Q15. Limits.**
What it means: safety limits so one account cannot overload the system.
Spec basis: silent.
Options and recommendation: one file per lesson up to the upload size limit; up to 2,000 lessons per teacher and 2,000 library entries per department; a copy of up to 50 assignments at once (the same as assignment bulk copy today). If a limit is reached, the teacher sees W15. These are generous; the real limit people feel is the 10 MB file size.

## Wording to approve

Each item says where the person sees it and gives the exact words. Please say "approved" or tell us what to change. Wording already approved for departments (for example the "editing turned off" sentence) is reused and not repeated here.

**W1. A notice when uploading a lesson.** The teacher sees: Don't include student names or other student information in a lesson. Lessons can be shared with your department.
**W2. The same notice on the create-with-AI form.** The teacher sees: Don't type student names or other student information here. What you write is sent to our AI service.
**W3. When the file type is not allowed.** The teacher sees: This file type isn't supported. Upload a PDF, a Word document or an image.
**W4. When a file cannot be read at all.** The teacher sees: We couldn't open this file. Try another copy of it.
**W5. When a file is kept but has no readable text (scan or photo).** The teacher sees: This file was saved, but it has no text we can read, so it won't show up when you search.
**W6. When two people save at the same time.** The teacher sees: {Name} saved a newer version of this lesson at {time}. Reload to see their changes, or save yours as a new lesson.
**W7. When a save arrives from an out-of-date screen.** The teacher sees: This lesson has changed. Reload it and try again.
**W8. When a school admin tries to add an assignment to the shared library.** The admin sees: School admins can't add assignments to the shared library. Ask a teacher in the department to add it.
**W9. When AI cannot create the lesson.** The teacher sees: We couldn't create the lesson. You weren't charged. Try again.
**W10. When the AI cost is more than the balance.** The existing message is used: "There aren't enough AI credits to do this. Top up your credits, then try again." (Only needed if you choose Q12 B, which would need its own wording.)
**W11. After copying a lesson.** The teacher sees: Copy created. It's saved as a draft in your lessons.
**W12. After adding to a department.** The teacher sees: Added to the {department} department.
**W13. After copying a library assignment to a course.** The teacher sees: Copied to your course as a draft assignment.
**W14. The word added to a copy's title** is "(copy)", the same as assignment copies today.
**W15. When a limit is reached.** The teacher sees: You've reached the limit of {limit} {lessons or assignments}. Delete some, then try again.
**W16. Activity log labels.** The kind of thing changed shows as: Lesson, and: Library assignment. The new actions show as: Lesson copied, Library assignment removed.
**W17. When a department is deleted and still has lessons or library assignments.** The count line shows: {n} lessons and {m} library assignments. The existing department delete wording stays.
**W18. A label for AI lessons in lists.** The teacher sees: Created with AI. Uploaded lessons show: Uploaded.
**W19. When the PDF cannot be made right now (busy).** We reuse the wording assignment downloads show today, to be confirmed at build.

Screen texts (empty states, delete confirmation, success messages not listed) are approved with the screens, as before.

## Time

About 23 working days with the recommended answers (the safety tests alone are about 3 days, because proving a department member can never see another teacher's private data is the longest part). That figure already includes Q5 A (version history, 1.5 days). Q3 B (Word export) would add another 1.5 days; Q5 B or C would take 1.5 days off. The estimate is in `STEP0_PLAN.md` section 13.
