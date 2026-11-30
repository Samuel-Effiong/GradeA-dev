# Lessons and the department shared library: questions and wording for the owner

These are all the questions in one place. Each says what it means, where the answer comes from (the Backend Requirements, or "the spec is silent" when it is our own inference), the options and what each one costs, and what we recommend. You can answer in one reply, for example "Q1 A, Q2 B, rest recommended". There are 18 questions; the ones we have no strong view on are Q8, Q10 and Q18.

The plan is in `STEP0_PLAN.md`. In short: lessons (a teacher's own, or a department's) with upload, AI creation, copy, search, PDF; and the department's shared assignment library. Delivered in three parts (personal lessons, department lessons, the shared library). About 28.5 working days with our recommendations, 2 less without version history, 1.5 more with Word export.

## Owner answers (2026-11-28)

Q1 A (copy). Q2 A, revised after research (research/UPLOAD_HANDLING.md, US_LESSON_PRACTICE.md): keep the uploaded lesson as written with its formatting (headings, lists, tables, bold), no fixed sections and no AI; PDF and Word only; pictures not imported in v1; scans refused (W5); +2 days. Q3 B (Word export now, +1.5 days). Q4 A, revised after research (research/AI_LESSON_CREATION.md): a short create-with-AI form (required Topic and Grade level; optional Subject, Lesson length, What students should learn, Standards, Build on one of my lessons, Anything else?), single grades K, 1-12, Higher education, pre-filled from the teacher's last choice; AI output in 11 fixed sections. Q5 A. Q6 B. Q7 A. Q8 B. Q9 A. Q10 A. Q11 B. Q12 A. Q13 A (all three). Q14 A (department tags built here; C2 folded into D/F2). Q15 A (all three). Q16 B (only the author sees a draft). Q17 A. Q18 approved.

Wording: W3-W24 approved (2026-11-28). W1 and W2: option C, both notices dropped (2026-11-30; they were reminders only, nothing checks for names). All wording settled; build waits only for the owner's explicit go.

Tag merge added (owner, 2026-11-30): BE-C-05 merge, cut to a fast-follow by D-09, now built in D/F2 next to the department tags. Merge two tags of the same type in the same scope (a teacher's own, or a department's): every assignment and lesson on the old tag moves to the kept one (an item carrying both keeps one link), the old tag is removed, the count of affected items is shown first and checked on confirm (as delete does), and a TAG_MERGE audit event is written. Any new refusal text comes to the owner for approval before it ships. About +1.5 days.

Estimate with these answers: about 33.5 working days (28.5 + 1.5 Word export + 2 formatted upload + 1.5 tag merge). Build waits for wording approval and the owner's explicit go.

## Questions

**Q1. How does a teacher share a personal lesson with a department?**
What it means: a lesson has one owner (a teacher or a department). Sharing means putting it in the department. We have to choose whether that moves the lesson out of the teacher's own list or makes a second copy in the department.
Spec basis: BE assumption A4 says sharing is done by placing the lesson in a department, not by co-owning. It does not say move or copy.
Options:
- A. Copy. The department gets its own copy; the teacher keeps theirs. Later edits to one never change the other. Costs nothing in credits.
- B. Move. The lesson leaves the teacher's list and becomes the department's. No duplicates, but a teacher can lose the lesson they wrote, and moving it back needs another step.
- C. Both buttons ("Add a copy to the department" and "Move to the department").
Recommendation: A. It matches the "no residual reference" rule for copies (BE-D-06) and nobody loses their own work by mistake.

**Q2. Which files can a teacher upload as a lesson, and do we keep the original file?**
What it means: upload costs no AI credits (BE-D-03), so we can only read text from files without AI. Text PDFs and Word files can be read for free; scans and photos cannot. Separately, after upload we always keep the lesson's text; we could also keep the file itself for a "download original" link. Kept files use Cloudinary storage on the Free plan, which is one pooled allowance for storage, bandwidth and transformations; it only grows, and copies and versions multiply it.
Spec basis: BE-D-02 ("upload of an existing lesson document") and BE-D-03 (zero-credit). The spec is silent on file types and on keeping the original.
Options:
- A. PDF and Word (.docx); keep only the text; scans and photos are refused with a clear message. A scan could later be offered as a separate paid AI read.
- B. PDF only, keep only the text.
- C. PDF, Word and images, keep the original file; files we cannot read are kept and marked "no searchable text".
Recommendation: A. File size stays at the current 10 MB limit.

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
How much history (BE-D-07 does not say): a version is saved when a lesson is published and when a teacher saves a draft on purpose; automatic saves in the same minutes by the same person replace each other instead of piling up. We keep every published version and the last 50 drafts, and each version is capped at the lesson size limit (see Q18), so the history of one lesson cannot grow without bound. Say if you want different numbers.
Recommendation: A, as the last slice of the build, so it cannot delay the safety work. It protects shared department lessons from a bad edit, which is exactly where it matters.

**Q6. How is a shared-library assignment stored?**
What it means: the library holds assignments, but today every assignment must belong to a course. A library entry has no course.
Spec basis: the spec is silent. The architecture notes assumed we change assignments so a course can be empty. That is the open question 17 in the roadmap.
Options:
- A. Allow assignments without a course. Library entries become special assignments. Risk: every place in the product that reads an assignment's course (grading, downloads, analytics, many tests) could meet an assignment without one, and teachers' course-based protection does not cover such a row.
- B. Give the library its own table that holds a copy of the assignment content. Library entries then never appear in any course screen or grading path. We reuse the same field list as assignment copy so the two cannot drift.
Recommendation: B. It protects the rule that a department gives access to nothing else (BE-F-10) by design, and leaves the most-used table alone. Cost is about the same.

**Q7. Do additions to the shared library need an admin's approval? (one-line confirmation)**
What it means: an older founder checklist note (CL-A5) said teachers submit and the admin approves. The requirements say members add directly. We build what the requirements say and ask you only to confirm, because it was left open in the F1 notes.
Spec basis: BE-F-08 (members add directly, the admin may not create) against CL-A5. BE-F-08 binds.
Options:
- A. Confirmed: members add directly; the admin can restrict a member with the existing edit switch.
- B. Additions wait for admin approval (a new approval step and screens; more days).
Recommendation: A.

**Q8. How should lesson search work?**
What it means: search must work well with hundreds of lessons (FR-D-10). We can search titles only, or titles and the lesson text. We can also forgive typos, but that needs a database extension we have not checked on the live host.
Spec basis: FR-D-10 lists "title, subject, unit and last-edited date". Searching the lesson text and typo tolerance are not in it.
Options:
- A. Filters plus title search.
- B. A, plus searching the lesson text (no new extension).
- C. B, plus typo tolerance (needs the extension; we would check the host first).
Recommendation: B.

**Q9. What happens when two teachers edit the same lesson at the same time?**
What it means: the second person to save would overwrite the first without knowing. The requirement is that this never happens silently.
Spec basis: NFR-REL-08 (optimistic concurrency) and BE-F-06 ("without it, no teacher can tell whether the version in front of them is the one they wrote"). The behaviour on a conflict is not specified.
Options:
- A. The second save is refused with a message showing who saved and when; the teacher can reload to see it or save their version as a new lesson.
- B. Last save wins, with a note. (Not recommended: someone's work is lost.)
Recommendation: A. The front end must build the "reload or save as new" choice; we will tell them.

**Q10. Does a copy show where it came from?**
What it means: copies must have no link to the original (BE-D-06). We can still keep a record of "copied from" for people to read.
Spec basis: BE-D-06 says no residual reference to the source. Whether a note is allowed is silent.
Options:
- A. Nothing on the copy. The activity log records who copied what.
- B. A plain text note on the copy ("Copied from the Maths department").
Recommendation: A. It keeps the copy fully independent; the log is enough for questions.

**Q11. Who can delete a department lesson or a library entry?**
What it means: members can add and edit, and the school admin can create lessons. Deleting shared content is a different level of risk.
Spec basis: the spec is silent (BE-F-04 and BE-F-08 list add, edit and copy, never delete). Deleting is also missing from the activity log's list of actions today; we would add "Library entry removed".
Options:
- A. Any member who is allowed to edit.
- B. The person who added it, and the school admin.
- C. Only the school admin.
Recommendation: B.

**Q12. What can the school admin do in department lessons and the shared library?**
What it means: the spec says the admin may not create assignments in the library for now, and that this must be easy to change later. What else may the admin do?
Spec basis: BE-F-08, D-09. Reading and deleting by the admin are not mentioned. (Whether an admin can see a teacher's own non-department lessons is not asked: section 5.2 says a teacher sees only their own data, so the answer is no.)
Options:
- A. Department lessons: read, add and edit (BE-F-05). Library: read and remove entries, and add only when the setting is turned on (off now); no editing and no copying into a course (an admin has no courses).
- B. As A, but the admin may also edit library entries.
- C. Read only, in both places.
Recommendation: A. The admin can tidy up the library without editing teachers' work. Allowing the admin to create later is a single stored setting, not a code change.

**Q13. What does AI lesson creation cost the teacher, and when?**
What it means: three small points about money. (1) Before creating a lesson we estimate the cost; what if it is more than the balance? (2) If the AI fails and no lesson comes out, is the teacher charged? (3) When a school admin creates a department lesson with AI, whose credits pay?
Spec basis: (1) BE-B-04 (show whether it is enough), assumption A8 (advisory), BE-B-05; nothing is lost because no lesson exists yet. (2) BE-B-05 and B-06; silent on failed generation. (3) BE-F-05 and section 5.3 (credits are never pooled), BE-H-07.
Options:
- A. (1) Refuse before spending, with the existing "There aren't enough AI credits" message. (2) Charge nothing when no lesson is produced. (3) The admin's own balance.
- B. (1) Warn but let the teacher continue. (2) Charge for the call if it ran. (3) No AI creation for admins in Part 1. Each of the three can be changed on its own; say so in the answer.
Recommendation: A for all three. It matches what teachers see today, and the amounts are small.

**Q14. Department tags: build the small tag change inside this work?**
What it means: tags on department lessons and library entries belong to the department so every member can reuse them. The tag feature does not support that yet.
Spec basis: A3 (tags shared inside a department) and BE-C-02, BE-C-06 (tags must carry over on copy).
Options:
- A. Include the small tag change here (about 1.5 days, already in the estimate).
- B. Wait for a separate tag task first (delays this work).
Recommendation: A.

**Q15. When a teacher leaves a department or the school, what stays with them?**
What it means: three things. (1) Their own lessons (department lessons stay with the department). (2) Copies they took from a department or the library, which became their own. (3) The name shown as "last edited by" on department lessons they edited; we store the name as it was at the edit.
Spec basis: BE-F-12 covers only department content; BE-G-06 (a copy is independent); BE-F-06. The spec is silent on the three points.
Options:
- A. (1) They keep their own lessons. (2) They keep their copies. (3) The name stays as it was at the edit.
- B. Any of: (1) own lessons copied to the school (not recommended; may be private), (2) copies removed (contradicts "independent copy"), (3) show "Former member" instead of the name. Say which.
Recommendation: A for all three. The name is history that other members already saw.

**Q16. Can department members see each other's drafts?**
What it means: lessons are draft or published.
Spec basis: BE-D-07 (states); BE-F-04 (members access and edit department lessons). Silent on drafts.
Options:
- A. Members see drafts, marked as drafts.
- B. Only the author sees a draft until it is published.
Recommendation: A. It is a shared editing surface, and "last edited by" shows who is working on it.

**Q17. Where do lesson PDFs get made?**
What it means: our PDF maker cannot run on the background worker that Railway uses (it refuses to start there, on purpose, because it broke the worker before). Assignment PDFs already render in the website service.
Spec basis: BE-D-09; the worker decision of 2026-11-23.
Options:
- A. Make lesson PDFs in the website service and share its existing limit. When it is busy the teacher is asked to retry in a few seconds.
- B. Add a small separate worker service just for PDFs (an extra monthly cost; the owner ruled this out for quotes).
Recommendation: A.

**Q18. Limits.**
What it means: safety limits so one account cannot overload the system.
Spec basis: silent.
Options and recommendation: one file per lesson up to the upload size limit; lesson text up to 500 KB (which also caps each saved version); up to 2,000 lessons per teacher and 2,000 library entries per department; a copy of up to 50 assignments at once (the same as assignment bulk copy today). If a limit is reached, the teacher sees W15. These are generous; the real limit people feel is the 10 MB file size.

## Wording to approve

Each item says where the person sees it and gives the exact words. Please say "approved" or tell us what to change. Wording already approved for departments (for example the "editing turned off" sentence) is reused and not repeated here.

**W1. A notice when uploading a lesson, adding a lesson to a department, or adding an assignment to the shared library.** The teacher sees: Don't include student names or other student information here. This can be seen by your department.
**W2. The same notice on the create-with-AI form.** The teacher sees: Don't type student names or other student information here. What you write is sent to our AI service.
**W3. When the file type is not allowed.** The teacher sees: This file type isn't supported. Upload a PDF or a Word document.
**W4. When a file cannot be read at all.** The teacher sees: We couldn't open this file. Try another copy of it.
**W5. When a file has no readable text (a scan or photo).** The teacher sees: We couldn't find any text in this file. It may be a scan. Upload a PDF or Word document that contains text.
**W6. When two people save at the same time.** The teacher sees: {Name} saved a newer version of this lesson at {time}. Reload to see their changes, or save yours as a new lesson.
**W7. When a save arrives from an out-of-date screen.** The teacher sees: This lesson has changed. Reload it and try again.
**W8. When a school admin tries to add an assignment to the shared library.** The admin sees: School admins can't add assignments to the shared library. Ask a teacher in the department to add it.
**W9. When AI cannot create the lesson.** The teacher sees: We couldn't create the lesson. You weren't charged. Try again.
**W10. When the AI cost is more than the balance.** The existing message is used: "There aren't enough AI credits to do this. Top up your credits, then try again." (Only needed if you choose Q13 B part 1, which would need its own wording.)
**W11. After copying a lesson.** The teacher sees: Copy created. It's saved as a draft in your lessons.
**W12. After adding to a department.** The teacher sees: Added to the {department} department.
**W13. After copying a library assignment to a course.** The teacher sees: Copied to your course as a draft assignment.
**W14. The word added to a copy's title** is "(copy)", the same as assignment copies today.
**W15. When a limit is reached.** The teacher sees: You've reached the limit of {limit} {lessons or assignments}. Delete some, then try again.
**W16. Activity log labels.** The kind of thing changed shows as: Lesson, and: Library assignment. The new actions show as: Lesson copied, Library assignment removed.
**W17. When a department is deleted and still has lessons or library assignments.** The count line shows: {n} lessons and {m} library assignments. The existing department delete wording stays.
**W18. A label for AI lessons in lists.** The teacher sees: Created with AI. Uploaded lessons show: Uploaded.
**W19. When the PDF cannot be made right now (busy).** We reuse the wording assignment downloads show today, to be confirmed at build. The lesson page asks the teacher to try again in a few seconds.

**W20. A label for draft lessons (Q16 B: only the author sees a draft).** The author sees: Draft.
**W21. After uploading a file that had pictures.** The teacher sees: Pictures in your file weren't imported. Add them in the editor if you need them.
**W22. Create-with-AI form labels.** Topic; Grade level; Subject; Lesson length (minutes); What students should learn; Standards; Build on one of my lessons; Anything else?. Grade level choices: Kindergarten, Grade 1 to Grade 12, Higher education.
**W23. When the topic is too short.** The teacher sees: The topic is too short. Write at least 3 characters.
**W24. Section headings in every AI lesson.** Overview; Learning objectives; Success criteria; Key vocabulary; Materials and preparation; Lesson steps; Support for different learners; Check for understanding; Homework or follow-up; Teacher notes. (The title is written by the AI.) Each objective starts "Students will be able to".

Screen texts (empty states, delete confirmation, success messages not listed) are approved with the screens, as before.

## Time

About 28.5 working days with the recommended answers, in three parts: personal lessons about 14, department lessons about 6, shared library about 6.5 (26.5 in all), plus 2 for version history if Q5 A. Word export (Q3 B) adds 1.5. The safety tests are the long part (about 7 days spread over the three parts). Details in `STEP0_PLAN.md` section 13; the point-by-point comparison with the independent review is in `CROSS_REVIEW.md`.
