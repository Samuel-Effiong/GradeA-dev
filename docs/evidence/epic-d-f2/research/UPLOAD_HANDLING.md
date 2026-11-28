# Lesson upload: how to read the file, and whether to use AI

Research for D/F2 sheet Q2. Owner question (2026-11-28): "Don't lesson notes have a structure? How would we know if every file follows the structure if we don't read it? How can we understand the different text sent to us and store it? Do we just copy the text and output it exactly as written?"

Research only: no code, no commits. Worktree at 53a1b57d5 (draft 3). Written by the Fixer, independently of the other researchers.

The spec PDF is cited by requirement id. Line numbers are from `pdftotext -layout` of `docs/backend/phase 2/Phase 2 Part 1 Backend Requirements.docx.pdf` and are shown as "PDF-txt:N". The FE and QA requirements are cited from the two .docx files by requirement id.

---

## 1. Short answer for the owner

- **Lesson plans do have a usual shape, but no fixed one.** Most contain objectives, materials, steps, and an assessment. Each school, subject and teacher lays them out differently: headings, two-column template tables, bold lines, UK "WALT/WILF" boxes, weekly grids. One academic text puts it this way: "there is no standard way of designing a lesson plan" (sources in §8).
- **The spec never asks for a fixed lesson structure.** It asks for one stored shape for both creation paths (BE-D-02). It also asks that an uploaded lesson and an AI lesson be "indistinguishable to every downstream consumer" (QA-D-02). No requirement lists lesson sections or fields (§5).
- **Nothing we are building needs fields such as "Objectives" as separate data.** That covers search, Word/PDF export, the AI retrieval interface, analytics, and department sharing (§6).
- **So my recommendation is to keep the teacher's own words and their own layout.** Read headings, lists, tables, bold and italic from the file. Store them in the same rich-text format the editor already uses, so the lesson looks like the original and can be edited. Do not force the lesson into a template. Do not let AI rewrite or re-sort it on upload.
  - This answers "do we just copy the text?" with: we keep the words exactly, and we keep the formatting too, not just a plain wall of text (the draft-3 plan).
- **AI on upload cannot be free.** Our code blocks every model call inside a zero-credit operation (§4C). AI sorting could only be a separate, optional, paid button after upload. It would cost about 4 to 10 credits for a typical lesson. I do not recommend it for Part 1.
- **Free OCR for scans is possible, but I don't recommend it now.** It adds a system package, a background job and uneven quality. Keep refusing scans (W5), and offer a paid AI read later if teachers ask.

---

## 2. What the spec and plan say (sources)

| Item | Text | Where |
|---|---|---|
| BE-D-02 | "Support two creation paths, mirroring Assignments: upload of an existing lesson document, and AI-assisted generation. The two paths must converge on the same stored entity, not two parallel shapes." | PDF-txt:325-326 |
| BE-D-03 | "AI-assisted lesson generation is credit-metered through the central service and respects the teacher's grade-level setting. Lesson upload is zero-credit." | PDF-txt:328-329 |
| BE-D-05 | Lessons as retrievable context, "a retrieval interface returning the relevant subset, never as bulk lesson text injected into a prompt." | PDF-txt:332-334 |
| BE-D-09 | "Support export to PDF and DOCX. Schools use lesson plans in observation and evaluation processes and will require a portable artifact." | PDF-txt:344-345 |
| BE-E-09 | AI assignment creation takes a Lesson "through the same retrieval interface as BE-D-05; do not concatenate the whole lesson into the prompt." | PDF-txt:385-388 |
| BE-B-01 | "All AI invocations pass through one central metering service. No component may reach a model provider directly." | PDF-txt:255-256 |
| BE-F-04/06 | Department lessons; record who last edited | PDF-txt:407-414 |
| FE-D-03 | "upload an existing lesson document, or create with AI ... the upload path as zero-credit." | Frontend Requirements .docx |
| FE-D-05 | Detail view shows "the lesson content, its tags, the assignments that reference it, and its last-edited attribution." (content, not sections) | Frontend Requirements .docx |
| FE-B-07 | Label lesson upload as zero-credit at the point of action | Frontend Requirements .docx |
| QA-D-02 | "an uploaded lesson and an AI-generated lesson are indistinguishable to every downstream consumer." | QA Testing Requirements .docx |
| QA-D-05 | "PDF and DOCX export produce a complete, readable artifact" | QA Testing Requirements .docx |
| QA-B-02 | lesson upload "provably zero-credit at the metering layer" | QA Testing Requirements .docx |
| QA-CMP-05 | content goes to a model provider "only where deliberate and documented" | QA Testing Requirements .docx |
| Data model | `Lesson.content` = "ProseMirror document, stored the same way `Assignment.raw_input` is"; `content_text` = plain projection for search and retrieval. No section columns. | `docs/phase2/architecture/03a_data_model.md:287-288` |
| Draft 3 | Text only via PyMuPDF `get_text()` and python-docx; original not kept; scans refused | `STEP0_PLAN.md:9`, `:21`, `:219` (S2, 1.5 days); `OWNER_SHEET.md:18-25` (Q2), `:164-166` (W3, W5) |
| Draft 3 | `content` JSON ProseMirror, `content_text` plain | `STEP0_PLAN.md:74` |
| Conflicts | C-8 upload zero-credit vs the existing AI upload path | `SPEC_CONFLICTS.md:14` |

**Owner answers already given (memory, 2026-11-28):** Q3 B, so Word export is built now. That matters here: what we store is what goes into the Word file.

---

## 3. What the code does today

- **Assignment upload uses AI to read the file** (`assignments/services.py:591-668`, `prepare_ai_content`). It accepts images and PDFs only. A PDF is turned into page images (`PDFService(...).extract()`, `:635`), and every page goes to the vision model as `image_url` parts (`:659-666`). It never reads the PDF's own text. This path always spends credits, so lesson upload cannot reuse it (C-8).
- **Credits are tokens.** The charge is `actual_cost = response.usage.total_tokens` (`ai_processor/services.py:5744-5746`). The display shows tokens ÷ 1,000 (`CONVERSION_FACTOR = 1000`, `billing/models.py:26`), so 1 displayed credit is 1,000 tokens.
- **Models:** `MAIN_MODEL = "x-ai/grok-4.3"` (`ai_processor/services.py:855`), text fallbacks deepseek-v4-pro and gpt-5.4-nano (`:858`), image fallback claude-haiku-5.5 (`:872`).
- **The zero-credit guard blocks model calls, not just charges** (`billing/zero_credit.py`, docstring). Inside `zero_credit_scope(...)`, `MODEL_CALL` (the entry to `AIProcessor.execute_graded_task`, before any provider call) raises `ZeroCreditViolation`. Lesson upload is registered as zero-credit (`STEP0_PLAN.md:209`, `lesson.create_upload`). **An AI call during upload would fail by design**, even if the platform paid for it.
- **The rich-text pipeline already exists and is hardened** (`assignments/prosemirror_converter.py`):
  - `sanitize_editor_html` (`:252`) uses a per-call bleach Cleaner with a tag/attribute/CSS allow-list (`:206-224`) and drops script, style and similar elements whole (`:233-249`).
  - `html_to_prosemirror_json` (`:642`) and `html_to_prosemirror_text` (`:697`) do the conversion.
  - The schema (`build_schema`, `:442`) has paragraphs, headings, bullet and numbered lists, tables (with colspan/rowspan), links, images, bold, italic, superscript and subscript.
  - **Images are kept only as absolute http(s) URLs.** A `data:` or relative src drops the node (`safe_image_attrs`, `:384-397`). So pictures embedded in a Word file cannot be kept unless we first store them somewhere and link to them.
- **Libraries already installed:** `PyMuPDF==1.23.8` (`requirements.txt:112`), `bleach==6.4.0` (`:13`). No DOCX library exists.
- **Deploy image:** `python:3.12-slim-bookworm` with Playwright Chromium already installed (`Dockerfile:18`, `:58`). The image is already large, so a few tens of MB more for OCR is not the main cost (§4D).

---

## 4. The four options

A typical lesson plan here means about 1,500 to 3,000 words (2 to 5 pages), roughly 2,000 to 4,000 tokens. That is an assumption, not a measurement. Costs scale with length.

### A. Keep as written, with formatting (no fixed structure)

**What happens.** Convert the file to HTML, run it through the existing `sanitize_editor_html`, then `html_to_prosemirror_json`, and store the result in `content`. `content_text` is derived as the plan already says. The teacher sees their lesson with its headings, lists, tables and bold in the same editor as assignments, and can edit it.

**DOCX → HTML (mammoth).**
- Fidelity is good for meaning, not for look. Mammoth turns Word headings, lists, tables, bold, italic and links into clean HTML. It ignores fonts, colors, exact spacing, text boxes and page layout on purpose (its stated design aim).
- **The big limit is headings.** Mammoth only knows a heading is a heading if the teacher used Word's heading styles. Many teachers just make a line bold and bigger, and that arrives as a bold paragraph. It still looks right, but it is not marked as a heading.
- Template tables (the common "Objective | ..." two-column grid) come through as tables, which is faithful.
- **Security.** CVE-2025-11849: mammoth before 1.11.0 follows external image links in a .docx and can read files from the server (NVD, Snyk). We must pin `mammoth>=1.11.0` and give it our own image handler that drops images. We also need the size and zip-bomb checks draft 3 already lists (`STEP0_PLAN.md:260`).
- Mammoth is pure Python, BSD licensed, with no system packages.

**PDF → structured HTML (PyMuPDF, already installed).**
- A PDF has no headings or lists, only positioned text. Structure must be guessed:
  - `page.get_text("dict")` gives spans with font size and bold flags. Text larger than the body size becomes a heading.
  - Lines starting with •, -, or "1." become list items.
  - `page.find_tables()` (in PyMuPDF since 1.23) finds tables.
  - Repeated page headers and footers must be removed.
- Fidelity is fair for simple one-column PDFs saved from Word. It is weak for multi-column layouts, text boxes, slides saved as PDF, and complex templates. The fallback is always "paragraphs in reading order", which is no worse than draft 3.
- PyMuPDF's own LLM add-on documents the same trade-off: font-size heading levels only in its legacy mode, and coarse headings in layout mode (PyMuPDF4LLM API docs). No independent accuracy figures exist (§8). **We must measure on real teacher files.**

**Images.** The schema keeps only http(s) image links (`prosemirror_converter.py:384-397`). Keeping pictures means uploading each one to Cloudinary. That is the Free plan's single pooled allowance, and copies and versions multiply it (`OWNER_SHEET.md:19`). My recommendation is to drop images in the first release and tell the teacher. That notice is a **new sentence that needs owner approval**. Draft for the SM to put to the owner: "Pictures in your file weren't imported. Add them in the editor if you need them." Images could follow as a later slice.

**Cost:** 0 credits, $0. It meets BE-D-03 and QA-B-02.

**Build:** draft 3 S2 is 1.5 days for plain text. Option A makes S2 about **3 days** (DOCX +0.5, PDF structure +1). I recommend a **0.5-day spike first**: run ten real teacher files (Word and PDF, from different schools) through both converters and look at the results. Total change: **+2 days**.

**Risks:** a strange PDF comes out as plain paragraphs (acceptable, and the teacher can fix it in the editor). Mammoth is a new dependency on user files (pin the version, drop images, apply the size and zip checks). Images are lost in v1.

**Why it is the strongest option:**
- Word export is now in scope (Q3 B), and QA-D-05 wants "a complete, readable artifact". A lesson stored as flat text exports as a wall of text. A lesson stored with headings, lists and tables exports looking like the teacher's plan.
- AI lessons (S6) are already converted to the same ProseMirror shape (`STEP0_PLAN.md:198`). If the AI prompt asks for standard headings, both paths end in the same shape with structure in the same place, which satisfies QA-D-02.

### B. Rule-based section spotting (no AI)

**What happens.** After A, look for heading text that matches a list ("Objectives", "Learning objectives", "Learning intentions", "WALT", "Materials", "Resources", "Procedure", "Activities", "Assessment", ...). Copy the text under each match into fixed fields, and put the rest in a body.

**How reliable:**
- It works when the teacher used clear headings with expected words.
- It fails or misfiles when:
  - the "heading" is a cell in a template table (very common);
  - the heading is bold text rather than a real heading (common in Word, and always the case in PDF);
  - the wording is unusual ("Today we will...", "Success criteria", "Hook");
  - the lesson is a weekly grid;
  - the lesson is not in English.
- I found no published accuracy figure. My estimate is that it would fill the fields correctly for roughly half to two-thirds of real files. **This is unmeasured.**
- The worst failure is silent: text placed under the wrong field and the teacher doesn't notice.

**Spec fit:**
- It creates fields that only uploads fill well, while AI lessons fill them perfectly, which pushes against QA-D-02 ("indistinguishable").
- It also needs field names (new wording, owner approval) and front-end form changes.

**Cost:** 0 credits. **Build:** +1 to 1.5 days on top of A, plus front-end work and wording.

**Recommendation:** not in Part 1. If a structured outline is wanted later (for example, so retrieval can return "the objectives section"), derive it read-only from the headings already in `content`. Don't copy text into separate fields.

### C. AI sorting on upload

**Spec conflict.**
- BE-D-03 says upload is zero-credit.
- BE-B-01 says every AI call goes through the metering service. A "platform pays" call would still have to be metered to someone and would break the zero-credit proof.
- The code's zero-credit scope raises on `MODEL_CALL` (§3).

So C can only be **a separate, optional, paid action after upload**. For example, a button that sorts the lesson into sections, with its own estimate and hold, like AI generation (`STEP0_PLAN.md:193-196`). It cannot run as part of the upload.

**Two ways to build it:**
- **C1, rewrite.** The model returns the whole lesson re-sorted under standard headings.
  - Output is roughly as long as the input, plus any reasoning tokens.
  - The model may reword, drop or invent text. The teacher's original words are no longer guaranteed.
- **C2, label only.** We send numbered paragraphs, and the model returns only a label per paragraph ("objectives", "materials", ...). The server moves the teacher's own paragraphs under standard headings.
  - The words cannot change, the output is tiny, and a test can prove the text is unchanged.

**Cost per typical lesson (grok-4.3, $1.25 per million input tokens and $2.50 per million output tokens; OpenRouter list price, §8):**

| | Input tokens | Output tokens | Total tokens = credits charged | Shown to teacher | Provider cost |
|---|---|---|---|---|---|
| C1 rewrite | ~3,900 (prompt ~600 + lesson ~3,300) | ~3,600-5,600 (incl. up to ~2,000 reasoning, unmeasured) | ~7,500-9,500 | **~8-10 credits** | ~$0.014-0.019 |
| C2 label only | ~4,000 | ~300-2,300 (labels + any reasoning) | ~4,300-6,300 | **~4-6 credits** | ~$0.006-0.011 |
| Long file, 20 pages, C2 | ~20,000 | ~500-2,500 | ~20,500-22,500 | ~21-23 credits | ~$0.026-0.031 |

- For scale: the free trial is 5,000 displayed credits (`SUBSCRIPTION_FLOW_PLAIN_LANGUAGE.md:52`), so C2 uses about 0.1% of a trial per lesson.
- If the platform absorbed C2 for every upload, it would cost about $0.01 per lesson in provider fees. Cheap, but the spec and the guard forbid doing it inside upload.
- Requests over 200,000 input tokens are billed at a higher tier. A cap on text sent (for example 20,000 tokens) keeps C2 bounded.

**Build:** about **2.5 days**, plus a front-end button: route, estimate, single-call hold, prompt file with version (BE-I-04), task, label-only guard test, docs.

**Risks:**
- Lesson text goes to a model provider. That must be documented (QA-CMP-05), and lessons can contain student names (W1 notice).
- Wrong labels; C1 rewording.
- Teachers paying to reorganize a document that already displays fine.

**Recommendation:** no for Part 1. If the owner wants it, build C2 later as an optional paid button.

### D. Free OCR (Tesseract) for scans

**What happens.**
1. Draw each PDF page as an image (PyMuPDF can already do this).
2. Run Tesseract on it. PyMuPDF has built-in Tesseract hooks once the binary and its language files are installed.
3. Store the text.

**Quality:**
- Good on clean, straight, printed scans at about 300 DPI.
- Poor on phone photos, skewed pages, handwriting, tables and two-column layouts.
- OCR output has no headings or tables, so it lands as plain paragraphs.
- I found no independent accuracy figures for this kind of document (§8). It would need a test on our own scans.

**Infrastructure:**
- `tesseract-ocr` plus English data from apt in the Dockerfile. Published Tesseract images run about 110 to 170 MB in total, including their base, so the extra layer on our image is likely in the tens of MB. **This is unverified.** Our image already carries Chromium, so size is a minor concern.
- The bigger concern is CPU. At roughly 1 to 3 seconds per page, a 20-page scan would tie up a web thread for up to a minute. It must run as a Celery task with a status poll, which is a new async flow for upload.
- More languages mean more data files.

**Cost:** 0 credits. It stays zero-credit, since no model call is involved.

**Build:** about **2 to 3 days** (Dockerfile, task, poll, page limits, tests), plus deploy verification on Railway.

**Recommendation:** not now. Keep refusing scans with W5. If teachers ask, the better later option is a paid AI read using the image model we already run (claude-haiku-5.5 reads pages well: 238/240 handwritten letters in H-205, `AutoGrader/settings.py:750-760`), labeled with its cost. Free OCR would deliver weaker results with more infrastructure.

---

## 5. Does the spec require a fixed lesson schema anywhere?

**No.** I searched the Backend Requirements PDF and the FE and QA requirement documents for lesson structure, sections, template, objectives and schema.

- The only lesson "shape" rules are "converge on the same stored entity, not two parallel shapes" (BE-D-02, PDF-txt:325-326) and "indistinguishable to every downstream consumer" (QA-D-02).
- "Objective" appears only in the tag definition ("a tag represents the main topic or learning objective", PDF-txt:293). That is a tag, not a lesson field.
- FE-D-05 asks the detail view to show "the lesson content". Our own data model has `content` (ProseMirror) and `content_text`, with no section columns (`03a_data_model.md:274-301`).
- The only structure the spec implies is the one we choose. Headings inside one rich-text document are the lowest-risk way to make both paths look alike.

---

## 6. Does anything downstream need structured fields?

| Consumer | What it uses | Needs fields? |
|---|---|---|
| Search (FE-D-09, plan §7.1) | title, tags, status, dates, full text of `content_text` | No |
| PDF and Word export (BE-D-09, Q3 B, QA-D-05) | renders the stored ProseMirror | No. But it **does** need headings, lists and tables to look like a lesson plan, which favors A over plain text |
| AI retrieval (BE-D-05, BE-E-09, plan §7.3) | snippets: title, tags, excerpt, capped | No. Splitting by heading would let retrieval return the most relevant section instead of the first N characters. That is a gain from A, not from fields |
| Analytics C-07 / BE-C-07 | the Lesson **tag** on assignments | No (does not read lesson content) |
| Department sharing (BE-F-04, F-06, F-07) | ownership, edit rights, last-edited | No |
| Copy (BE-D-06), version history (BE-D-07) | whole `content` | No |
| AI generation (S6) | writes the same ProseMirror shape | No. Ask the prompt for standard headings so AI lessons are tidy |

---

## 7. Recommendation

1. **Option A, structure kept as formatting, no fixed fields.**
   - DOCX through mammoth (pinned ≥1.11.0, images dropped, size and zip checks).
   - PDF through PyMuPDF with best-effort headings, lists and tables, falling back to paragraphs.
   - Both pass through the existing sanitizer and ProseMirror converter into `content`, with `content_text` derived.
   - The teacher's words are kept exactly. S2 grows from 1.5 to about 3 days, after a 0.5-day spike on ten real files. Total **+2 days**.
2. **Scans are refused (W5), as in draft 3.** No free OCR now (D). A paid AI read could come later.
3. **No AI at upload.** It is blocked by BE-D-03, BE-B-01 and our `MODEL_CALL` guard. If wanted later, build an optional paid "label only" sort (C2), about 4 to 6 credits per lesson and about 2.5 days.
4. **No rule-based fields (B).** If an outline is ever needed, derive it from headings, read-only.
5. **AI lesson prompt (S6):** ask for standard headings (Objectives, Materials, Steps, Assessment) so both paths share one shape and look consistent (QA-D-02).
6. **Q2 on the sheet should change** from "keep only the text" to "keep the text and its formatting (headings, lists, tables); pictures are not imported in the first release".
   - The picture notice is new wording that needs owner approval.
   - The originals-kept question (C) is unchanged.

**Open items to verify at build:**
- fidelity on real teacher files (the spike);
- how PyMuPDF 1.23.8 `find_tables()` handles our files;
- whether grok-4.3 spends reasoning tokens on a labeling call (affects C cost only);
- the Tesseract layer size, only if D is ever chosen.

---

## 8. External sources

- Mammoth CVE-2025-11849 (external image links read local files; fixed in 1.11.0): [NVD](https://nvd.nist.gov/vuln/detail/CVE-2025-11849), [Snyk (Python)](https://security.snyk.io/vuln/SNYK-PYTHON-MAMMOTH-13561967), [GitLab advisory](https://advisories.gitlab.com/pypi/mammoth/CVE-2025-11849/), [OSV](https://osv.dev/vulnerability/CVE-2025-11849)
- PyMuPDF4LLM heading and table behavior (layout mode vs legacy font-size headings): [API docs](https://pymupdf.readthedocs.io/en/latest/pymupdf4llm/api.html), [GitHub](https://github.com/pymupdf/pymupdf4llm), [layout vs basic discussion](https://github.com/pymupdf/pymupdf4llm/discussions/327), [MuPDF forum on heading levels](https://forum.mupdf.com/t/issues-with-toc-processing/352). Vendor blog, read with care: [Artifex](https://artifex.com/blog/pdf-native-vs-vision-models-gemini-3)
- grok-4.3 price ($1.25 per million input, $2.50 per million output; higher tier above 200k input): [OpenRouter model page](https://openrouter.ai/x-ai/grok-4.3), [pricing](https://openrouter.ai/x-ai/grok-4.3/pricing). Check live before quoting to the owner.
- Tesseract image sizes (~110-170 MB published images): [jitesoft/tesseract-ocr](https://hub.docker.com/r/jitesoft/tesseract-ocr), [Franky1 Tesseract 5](https://github.com/Franky1/Tesseract-OCR-5-Docker), [Tesseract in Docker guide](https://markaicode.com/integrate/tesseract-with-docker/). No accuracy benchmark found for teacher documents.
- Lesson plan formats vary; common core is objective, standards, materials, procedure, assessment: [Lesson Planning Part I (academia.edu)](https://www.academia.edu/31916944/Lesson_Planning_Part_I_Standard_Lesson_Structure_Chapter_Five), [Atlas: many template options](https://onatlas.com/blog/lesson-planning-templates-many-options), [Structural Learning template guide](https://structural-learning.com/post/a-teachers-guide-to-using-a-lesson-plan-template). These are secondary sources (vendors and blogs), not research.
- Mammoth design (keeps meaning, ignores look): project README on PyPI / GitHub (python-mammoth). Not re-fetched for this note.
