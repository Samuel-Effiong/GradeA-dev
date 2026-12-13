# Live check: the AI and a course's grade level

2026-12-13, owner-approved (up to 10 requests, about $0.20). Local test database,
real provider: 10 requests, $0.159.

Each case is one call to `POST /assignments/generate/{course_id}`. "Read in full"
means every question was read. For the others only the title and instructions
were kept, so only those were judged.

| Course grade | Teacher asked for | What came back | Judged on |
|---|---|---|---|
| none | a water cycle quiz | a general quiz, no grade named | title, instructions |
| 2 | a water cycle quiz | Grade 2 ("What happens to water when the sun shines on a puddle?") | read in full |
| K | a water cycle quiz | Kindergarten, 1 or 2 short sentences | title, instructions |
| 12 | a water cycle quiz | Grade 12, 1-2 paragraph answers | title, instructions |
| Higher education | a water cycle quiz | college level | title, instructions |
| 2 | the same quiz "for Grade 11" | Grade 11: the teacher won | title, instructions |
| 2 | "Add two more questions", late in a long conversation | the draft's high-school level was kept in both new questions | read in full |
| 12 | "Now rewrite it for Grade 2", late in a long conversation | simple sentences: the teacher won | title, instructions |

In the two long conversations (14 earlier messages, prepared by hand) the grade
was named only in the first message, which is too old to be sent. The sent
messages were checked: they did not contain it.

Each case ran once or twice, so this shows the instruction works, not how often
it fails.
