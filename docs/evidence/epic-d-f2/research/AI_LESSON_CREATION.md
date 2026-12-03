# AI lesson creation: how the teacher's input should work, and where the grade level comes from

Research for D/F2 owner questions Q4 and Q2 (independent view), and for the owner's follow-up: "What do you mean by create with AI form, what fields would it contain? What about C, just typing it as a prompt with the topic? How should lessons be created based on teacher prompts, or what would you suggest?"

Research only. No code, nothing committed. Code is cited at origin/staging 5010b929a (this worktree's branch is older, from 02e1a26e2; the lines differ slightly there). Spec: Phase 2 Part 1 Backend Requirements (BE-*), read in full for Epic D and the assumptions A1-A8.

## Short answer

- Use a **hybrid**: a short form with two required fields (topic and grade level) and a few optional ones, plus one free "Anything else?" box. This is what MagicSchool, Eduaide, Brisk and Khanmigo all do.
- Every AI lesson comes back in **one fixed set of sections**. The backend builds those headings itself, so the AI cannot change the shape.
- **Grade level** is a required choice on the form. It is filled in from a new teacher setting, which is saved automatically each time the teacher creates a lesson. That setting is the "teacher's grade-level setting" BE-D-03 refers to. It merges options A and B of Q4 and needs no new screen. Each lesson also stores its own grade level.
- **Uploaded lessons** stay as written. No AI goes over them, because upload must cost zero credits (BE-D-03). Structure comes from fields the teacher fills in (title, tags, grade level), not from rewriting the body.
- **Cost:** about 5-7 AI credits per lesson. The estimate used for the refusal check and the hold is about 9-10 credits. Creating an assignment costs about 20 credits per AI call, and it can make several calls.

## 1. What we already have: AI assignment creation (the closest pattern)

- **Route:** `POST /assignments/generate/{course_id}`. The view is `generate_assignment_from_prompt` at `assignments/views.py:1520`.
- **Input: one free-text `prompt` and an optional `session_id`** (`AssignmentGeneratorSerializer`, `ai_processor/serializers.py:20`).
  - The only check is a three-word minimum, unless the prompt contains a link (`ai_processor/serializers.py:17` and `:24-41`).
  - It has no grade, subject or length fields. The prompt file has a "Grade Level Adaptations" section (`ai_processor/ASSIGNMENT_GENERATION_PROMPT_6.txt:216`), but the AI has to work out the grade from the teacher's free text.
  - When the subject matter is missing, the AI asks a follow-up question (`needs_clarification`, "Insufficient Input Handling" at line 848). This turns creation into a chat with several turns.
- **Context added automatically:**
  - the course name, its description, and up to 15 topic names (`_build_course_context`, `assignments/views.py:1407-1427`);
  - the last 12 messages of the chat (`generation_history_message_limit = 12`, `assignments/views.py:367`).
- **How the teacher's text is fenced off:** it sits between `>>> USER PROMPT START` / `>>> USER PROMPT END` markers in the user message (`ai_processor/services.py:5356`). Pages fetched from the web are wrapped and marked as untrusted data (`ai_processor/services.py:963-972`).
- **Number of AI calls:**
  - Up to 3 attempts (`max_retries=3`, `assignments/views.py:1572`).
  - Each attempt allows up to 3 tool rounds (`MAX_TOOL_CALL_ROUNDS = 3`, `ai_processor/services.py:939`), using the `fetch_url_content` tool.
  - So one request can make up to 9 AI calls, and each one holds and charges separately.
- **Cost estimate and refusal:**
  - Every call goes through `execute_graded_task` (`ai_processor/services.py:5519`).
  - That function estimates the cost as the counted input plus a headroom for the task type (`estimate_messages_cost`; `ai_processor/call_estimates.py`). Assignment creation has no headroom of its own, so it uses `FALLBACK_CALL_HEADROOM = 20_000` (`call_estimates.py:45`).
  - It takes a hold for that amount (`hold_for_call`, `billing/holds.py:1283`), calls the AI, then charges the real `response.usage.total_tokens` (`services.py:5746` / `:5758`).
  - When credits run short, it raises `InsufficientCreditsError`, and the view returns the coded 402 through `refusal_response` (`assignments/views.py:1678`). The teacher sees "There aren't enough AI credits to do this. Top up your credits, then try again." (`billing/errors.py:54`).
- **What to copy for lessons:** the fenced user text, sanitizing the output, the coded refusal, and the prompt version recorded on each call.
- **What not to copy:**
  - the retry loop and the tool rounds (draft 3 §11 already requires exactly one call);
  - the free-text-only input;
  - the clarification chat. A single call cannot hold a conversation, and each extra turn would be a new paid call.

## 2. Form, free prompt, or hybrid

### What other tools do

- **MagicSchool** (Lesson Plan Generator):
  - Fields: grade level, subject or topic, standards (picked or typed), and goals. Optional extras: time, differentiation needs, and an "additional criteria" box that also takes a file.
  - Sources: [magicschool.ai/tools/lesson-plan](https://magicschool.ai/tools/lesson-plan), [AVID](https://www.avid.org/digital-tools/MagicSchool-AI), [aiindigo tutorial](https://aiindigo.com/tutorials/getting-started-with-magicschool-automating-differentiated-lesson-planning).
- **Eduaide:**
  - Subject and grade level come from drop-down lists, for example "Upperclass (Grade 11-12)". A text box takes the topic and keywords. The teacher then picks a format such as "Lesson Plan - 5 E's".
  - Sources: [USask open press](https://openpress.usask.ca/etad402teachingandcreatingwithgenai/?p=60), [AVID Ed Tip](https://avidopenaccess.org/resource/ed-tip-eduaide/).
- **Brisk:**
  - Fields: topic, grade level and length. Standards can be chosen. It returns objectives, activities, materials and assessment.
  - Source: [briskteaching.com lesson plan generator](https://www.briskteaching.com/ai-tools/lesson-plan-generator).
- **Khanmigo:**
  - Teachers give a grade or year level plus a few details, starting with the topic and grade level, then add more. The lesson plan tool offers five formats.
  - Its other tools follow the same pattern; for example, Lesson Hook asks for grade, topic and context.
  - Sources: [Microsoft Education blog](https://www.microsoft.com/en-us/education/blog/?p=6378), [Khan Academy Hour of AI flyer](https://blog.khanacademy.org/wp-content/uploads/2025/10/Hour-of-AI_Flyer_Q3-2025-1.pdf), [Khan support](https://support.khanacademy.org/hc/en-us/articles/14799047733645-What-teacher-tools-are-available-on-Khanmigo).
- **What they have in common:** none of the four uses a bare chat box for lesson plans. All four make grade level and topic structured fields, and most add a length field and a free "extra" box. This is vendor documentation and secondary guides, not independent testing.

### Comparing the three options

- **Reliability**
  - Free prompt (option C): weak. Grade, length and subject are often left out, so the AI either guesses or asks back. Asking back means a paid chat with several turns.
  - Form only: strong. Each value is checked before any credits are spent.
  - Hybrid: strong, because the required facts are fields.
- **Cost control**
  - Free prompt: the input length varies, and clarification turns add calls.
  - Form only: tight. The input is small and fixed, and there is one call.
  - Hybrid: tight. The free box is capped (1,000 characters, about 250 tokens).
- **Prompt injection and safety**
  - Free prompt: all input is free text, which is the main injection risk ([OWASP LLM01](https://genai.owasp.org/llmrisk/llm), [OWASP cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/LLM%5FPrompt%5FInjection%5FPrevention%5FCheat%5FSheet.html)).
  - Form only: drop-downs and numbers cannot carry instructions. Only the topic is free text.
  - Hybrid: free text is limited to the topic, objectives and the extra box. These are capped, fenced and marked as data, as OWASP recommends ("Separate and clearly denote untrusted content").
- **Output quality**
  - Free prompt: depends on how well the teacher writes prompts.
  - Form only: even, but it cannot capture special needs such as "lab with no equipment" or "co-taught class".
  - Hybrid: even, and the extra box captures the special needs.
- **Frontend work**
  - Free prompt: one text box.
  - Form only: several fields.
  - Hybrid: several fields plus one text box.
- **Matches BE-D-03 ("respects the grade-level setting")**
  - Free prompt: no. There is nothing to respect, and the grade is whatever the teacher typed.
  - Form only: yes.
  - Hybrid: yes.

**Recommendation: hybrid.** It is the only option that meets BE-D-03, keeps cost to one call that can be predicted, and still lets a teacher say what is special about the class.

How the backend should run it:
- **Output and validation:**
  - Ask for a fixed JSON reply (`response_schema`, as assignment creation already does) and check it in code. A reply that is badly formed or missing a section fails the job: no lesson is made and nothing is charged (Q13 A).
  - The backend turns the JSON into the lesson's ProseMirror document, using fixed headings in a fixed order, and cleans the HTML before saving.
- **Single call:**
  - No tools, so no web fetch, which would break the one-call rule in draft 3 §11.
  - No clarification chat. If the topic is too thin, the server refuses before calling the AI (see the topic limits in §3).
  - If the AI itself says the request is not a lesson, the job fails with W9, and the charge follows Q13.
- **Sending the free text safely:**
  - Free text goes only into the user message, inside markers, with a line saying it is the teacher's description and not instructions.
  - A grade or subject typed into the free text never overrides the field values. The prompt says the fields win.
- **Reference lesson:** a reference lesson (optional) goes through the retrieval interface. It sends a capped excerpt from the caller's own scope, never the whole lesson (BE-D-05, BE-E-09).
- **Student privacy:** W2 ("Don't type student names…") sits above the free boxes. This matters because the "Anything else?" box is where teachers would describe their students (D-04: no protected-class data).

## 3. Proposed fields

The JSON body of `POST` create-with-AI:

- **`topic`**
  - Required.
  - Free text, 3-200 characters after trimming.
  - What the lesson is about, for example "Photosynthesis: light and dark reactions". A single word such as "Fractions" is allowed, so there is no three-word minimum as for assignments.
- **`grade_level`**
  - Required.
  - One of `K`, `1` … `12`, `HIGHER_ED`.
  - Pre-filled from the teacher's saved setting (§4). The spec covers K-12 and higher education (BE intro, "K–12 and higher-education educators").
  - **Single grades, not ranges.** Grade 9 and grade 12 need very different lessons, and Brisk and Khanmigo take a single grade. Eduaide's "11-12" shows a range is possible, but our assignment prompt already groups grades itself (K-5, 6-8 …), so a single grade loses nothing.
  - The same list should serve assignments later, because BE-E-01 says a copied assignment carries its grade level.
- **`subject`**
  - Optional.
  - Free text, up to 100 characters.
  - The frontend may fill it from the Subject tag the teacher picks (BE-D-04). The tag is saved on the lesson in any case.
- **`duration_minutes`**
  - Optional.
  - A whole number from 15 to 180; the default is 45.
  - The section timings add up to this number.
- **`objectives`**
  - Optional.
  - Free text, up to 500 characters.
  - What students should be able to do. If it is empty, the AI writes the objectives.
- **`standards`**
  - Optional.
  - Free text, up to 200 characters.
  - For example "CCSS.MATH.CONTENT.5.NF.A.1". We have no list of standards (district standards are deferred, D-02), so the text is passed as written and not checked.
- **`reference_lesson_id`**
  - Optional.
  - A UUID of a lesson the caller can reach.
  - It is grounded through the retrieval interface, which sends a capped excerpt (BE-D-05, BE-E-09 pattern).
- **`extra_instructions`** ("Anything else?")
  - Optional.
  - Free text, up to 1,000 characters.
  - For example "no lab equipment", "co-taught class", or "include a short video idea". W2 is shown above it.
- **Not included in Part 1:**
  - **Format choice** (Khanmigo offers five). One fixed shape keeps lessons consistent, makes them easy to compare, and keeps export simple. A format choice can come later.
  - **Student-specific fields** such as IEPs, ELL counts or names. These are a privacy risk (W2, D-04).
  - **File upload as AI input.** It would mean a vision call, which costs more and breaks the one-call estimate.

### Sections every AI lesson has (in this order)

1. Title (the model proposes one; the teacher can edit it).
2. Overview: grade level, subject and length, filled from the inputs rather than written by the AI. Then 1-2 sentences of summary.
3. Learning objectives: 2-5 items, each starting "Students will be able to…".
4. Success criteria: how the teacher and students know the objectives were met.
5. Key vocabulary: up to 10 terms, each with a short definition.
6. Materials and preparation.
7. Lesson sequence: each step shows its minutes, and the minutes add up to `duration_minutes`.
   - Warm-up or hook
   - Direct instruction
   - Guided practice
   - Independent practice
   - Closure
8. Differentiation: support, extension, and language support. These are general strategies, with no individual students.
9. Check for understanding or assessment: questions or a short exit ticket.
10. Homework or follow-up (optional; may be "None").
11. Teacher notes: common misconceptions and safety notes when relevant.

The model returns these as JSON fields, and the backend builds the headings. A missing required section (1-4, 7, 9) fails the job. That gives draft 3 §15 risk 4 the "structure check" it relies on: we can test that the sections are present, not judge quality.

These sections cover what Brisk lists (objectives, activities, materials, assessment), and they map onto common lesson plan templates (for example [Brisk's free template](https://www.briskteaching.com/downloads-teachers/free-lesson-plan-template-for-teachers)) and onto observation forms (BE-D-09).

## 4. Where the grade level comes from, and whether to remember it

**Nothing we store today has a grade level** (checked at origin/staging 5010b929a):
- I searched every `models.py` for grade, level, year or age fields and for `grade_level` in any spelling. The only hits are grades in the sense of scores (`final_grade`, `formatted_grade`) and Bloom's-level ratings.
- `Course` has name, teacher, session, description, is_active and missing_counts_as_zero (`classrooms/models.py:133-160`). Topics have only a name.
- Students and users (`users/models.py`, `CustomUser`) have no grade.

**Could we default from a course?**
- No. A lesson is not tied to a course or session on purpose (BE-D-01), and courses have no grade anyway.
- Guessing from the course name (such as "Grade 7 Science") would be unreliable. I don't recommend it.

**Recommendation (merges Q4 A and B):**
1. Add `default_grade_level` (nullable, same value list) to the existing per-teacher `users.Settings` model (`users/models.py:494`). It is already served at `/users/settings` by `SettingsViewSet` (`users/urls.py:13`, `users/views.py:855`).
   - This is the real "teacher's grade-level setting" that BE-D-03 assumes. It means no new endpoint and a small backend change: one field, one migration and one serializer field.
2. On the create-with-AI form, the grade level is **required**, pre-filled from `default_grade_level`, and the teacher can change it for each lesson.
3. When a lesson is created, the backend saves the chosen value back to `default_grade_level`, so next time the form remembers it. The teacher never has to visit a settings screen. If the frontend later adds the field to its settings page, it already works.
4. Every lesson stores its own `grade_level`, with values from the same list, for any lesson source. It is optional on upload, where the teacher can set it. It is copied with the lesson (BE-D-06), can be used as a search filter (Q8), and is what the AI used.
5. **Department lessons:** use the calling teacher's setting, never the department's. A department has teachers of many grades.

Option C (typing the grade into the topic) does not meet BE-D-03: there is no setting to respect, and the grade cannot be filtered or copied. The AI would still respond to a grade typed into the topic, but the field is what counts.

## 5. Independent view on Q2: keep uploaded lessons as written, or put them into a structure?

**Keep them as written.** Reasons:
- **BE-D-03 says upload is zero-credit.** Reshaping someone's document into our sections reliably needs an AI call, which would make upload paid. Breaking that rule is exactly what draft 3 finding 1 warns about.
- **The plan already stores the result as one entity (BE-D-02).** An uploaded lesson is a lesson with `source = UPLOAD`, its text in the same `content` field, and the same tags, grade level, status and history. BE-D-02 requires "the same stored entity, not two parallel shapes", which is a requirement about the record, not about the headings inside the body.
- **Retrieval and analytics do not need sections (BE-D-05).** The retrieval interface returns capped excerpts of `content_text` plus the title and tags. It works the same on free-form text, and analytics group by the Subject, Unit and Lesson tags (BE-C-07), not by sections.
- **Schools use lesson plans for observation and evaluation (BE-D-09).** The exported document should be what the teacher wrote. An AI rewrite could quietly change content, and the teacher would then have to check it.
- **Things we can do at no cost:**
  - keep the document's own headings when reading a Word file (its heading styles) or a PDF (larger or bold lines), so the uploaded lesson keeps its own shape on screen and in the PDF;
  - ask the teacher for title, tags and grade level on the upload form.
- **Is AI justified anywhere on the upload path?** Only as a separate, opt-in, paid action later, for example "Tidy into the lesson layout", with its own estimate. That would follow the rule that upload itself stays at zero credits. It isn't needed for Part 1, and I would not build it now.
- **On the file types in Q2:** I agree with A. Text PDF and Word work with no AI, and scans are refused with W5. Reading a scan with AI could later be a paid action of its own.

## 6. Cost per AI lesson, in our credits

**How charging works (from the code):**
- A call is charged its real `response.usage.total_tokens`, which is input plus output tokens (`ai_processor/services.py:5746`, `:5758`).
- One token is one credit unit, and `CONVERSION_FACTOR = 1000` (`billing/models.py:26`) units make one AI credit. So **1 AI credit = 1,000 tokens**, whichever model answers. The main model is `x-ai/grok-4.3` (`services.py:855`).
- The estimate, used for the refusal and the hold, is the counted input (tiktoken `cl100k_base`) plus the task type's headroom (`call_estimates.py`).

**Estimate for one lesson** (one call, the new lesson prompt, the inputs in §3):
- **System prompt**
  - Typical: about 3,000 tokens. This is a target for the new `ai_processor/prompts_archive/LESSON_GENERATION_PROMPT_1.txt`; it should be short.
  - Upper bound: about 3,000.
- **Teacher's fields**
  - Typical: about 100-300 tokens.
  - Upper bound: about 600 (all text fields at their limits).
- **Reference lesson excerpt**
  - Typical: 0, or about 1,000-1,500 when one is used.
  - Upper bound: about 1,500 (capped by retrieval).
- **Output (the lesson)**
  - Typical: about 1,500-2,500 tokens. Real replies on our calls were 400-2,600 tokens for every task type (`call_estimates.py` header, 117 charged calls).
  - Upper bound: a cap of 4,000 (`max_tokens`).
- **Total**
  - Typical: about 4,600-7,300 tokens, so **about 5-7 AI credits**.
  - Upper bound: about 9,100 tokens, so **about 9-10 AI credits** (this is the estimate and the hold).

**For comparison, assignment creation today:**
- Its prompt alone is 15,417 tokens (`ASSIGNMENT_GENERATION_PROMPT_6.txt`, counted with `cl100k_base`).
- One call is held at about 35,000 tokens (counted input plus the 20,000 fallback headroom), or about 35 AI credits.
- It charges roughly 18-22 AI credits per call. Up to 9 calls can happen per request.
- A lesson as proposed would cost about a third of one assignment call.

**Caveats:**
- **The lesson prompt doesn't exist yet**, so 3,000 tokens is a design target. If it grows to the size of the assignment prompt, every lesson costs about 12 credits more. The prompt's size should be checked by a test.
- **Hidden reasoning tokens:** if the model reports them, they are billed inside `total_tokens`. The 400-2,600 output range already includes whatever our calls reported, but a lesson is longer prose than most of those calls, so the 4,000 cap is the real limit.
- **Confirm with one real run:** draft 3 S4 already budgets a real-model run. Record its `total_tokens` and set a `lesson_generation` entry in `CALL_HEADROOM` from it, the same way the other task types were set.
- **Rounding:** credits are shown rounded half up (`display_credits`), so a 5,500-token lesson shows as 6 credits.

## 7. Open points for the owner (proposed wording for the sheet)

1. **Q4 (revised).** Grade level is a required choice on the create-with-AI form (K, 1-12, Higher education). It is pre-filled from a new teacher setting, which is saved automatically each time, so the teacher picks it once. Each lesson keeps its own grade level. Recommended.
2. **The form (new, answers the owner's question).** Required fields are topic and grade level. Optional fields are subject, length in minutes, objectives, standards, a lesson to build on, and "Anything else?" (up to 1,000 characters). There is one fixed lesson layout (§3 sections). Recommended over typing everything into one prompt (option C), because C cannot "respect the grade-level setting" (BE-D-03), costs more when the AI has to ask back, and is the easiest way in for prompt injection.
3. **New wording to approve if the form is chosen:**
   - the field labels;
   - a refusal shown when the topic is too short. Example labels: "Topic", "Grade level", "Subject", "Lesson length (minutes)", "What students should learn", "Standards", "Build on one of my lessons", "Anything else?".
4. **Q2.** Keep uploaded lessons as written, with no AI (zero-credit, BE-D-03). Agree with A.
5. **Q13.** One lesson is about 5-7 AI credits (estimate and hold about 9-10). This doesn't change the recommendation of A.
