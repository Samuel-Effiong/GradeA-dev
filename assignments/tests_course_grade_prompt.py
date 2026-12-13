"""The AI writes new assignments for the course's grade level (owner GO
2026-12-13; plan team/PLAN_COURSE_SUBJECT_2026-12-13.md §7).

One short system message right after the course context, with a label from our
own list only. With no grade, the messages are exactly what they were. The
teacher's instructions win, then the level of a draft already in the
conversation, then the course's grade.
"""

import importlib

from ai_processor.services import ai_processor
from assignments.tests_e4_reference import (
    DONE,
    GenerateRouteBase,
    _completion,
    _Mocked,
    _tool_call,
)
from lessons.models import GradeLevel
from tags.services import get_or_create_tag

ai_services = importlib.import_module("ai_processor.services")

GRADE_5 = (
    "This course is for Grade 5. Write the assignment for that level, unless "
    "the teacher's instructions in this conversation name another grade; then "
    "follow the teacher. When changing a draft already in this conversation, "
    "keep that draft's level unless the teacher asks for another."
)
HISTORY = [
    {"role": "user", "content": "Previous teacher message:\nMake it Grade 8."},
    {"role": "assistant", "content": "Previous draft"},
]


class GradeMessageTests(_Mocked):
    def ask(self, **kwargs):
        self.execute.reset_mock()
        self.execute.return_value = DONE
        ai_processor.generate_assignment_from_prompt(object(), "Make a quiz.", **kwargs)
        return self.first_messages()

    def test_it_comes_right_after_the_course_context(self):
        messages = self.ask(
            course_context="Course name: Biology",
            chat_history=HISTORY,
            reference=("Fractions", "Halves."),
            grade_level="5",
        )
        at = messages.index({"role": "system", "content": GRADE_5})
        self.assertIn("Course name: Biology", messages[at - 1]["content"])
        self.assertIn("prior context", messages[at + 1]["content"])
        self.assertEqual(messages[at + 2 : at + 4], HISTORY)
        self.assertEqual(sum(m["content"] == GRADE_5 for m in messages), 1)

    def test_it_is_the_only_difference(self):
        shared = {"course_context": "Course name: Biology", "chat_history": HISTORY}
        without = self.ask(**shared)
        self.assertEqual(self.ask(**shared, grade_level=None), without)
        with_grade = self.ask(**shared, grade_level="5")
        with_grade.remove({"role": "system", "content": GRADE_5})
        self.assertEqual(with_grade, without)

    def test_every_grade_reads_as_a_sentence(self):
        for grade in GradeLevel:
            label = {
                "HIGHER_ED": "higher education",
                "K": "Kindergarten",
            }.get(grade.value, f"Grade {grade.value}")
            with self.subTest(grade=grade.value):
                self.assertTrue(
                    self.ask(grade_level=grade.value)[1]["content"].startswith(
                        f"This course is for {label}. Write"
                    )
                )

    def test_it_stays_for_every_round_and_every_try(self):
        self.execute.side_effect = [
            _completion(tool_calls=[_tool_call("c1", ["https://a.example/x"])]),
            DONE,
        ]
        ai_processor.generate_assignment_from_prompt_with_retry(
            object(), "Use https://a.example/x", grade_level="5"
        )
        self.assertEqual(self.execute.call_count, 2)
        for call in self.execute.call_args_list:
            self.assertIn(
                {"role": "system", "content": GRADE_5}, call.kwargs["messages"]
            )


class GradeRouteTests(GenerateRouteBase):
    def test_each_turn_sends_the_courses_grade_at_that_time(self):
        response, call = self.post({"prompt": "Make a quiz."})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIsNone(call.call_args.kwargs["grade_level"])
        for grade in ("5", "HIGHER_ED"):
            self.course.grade_level = grade
            self.course.save()
            response, call = self.post(
                {
                    "prompt": "Make another quiz.",
                    "session_id": response.data["session_id"],
                }
            )
            self.assertEqual(response.status_code, 201, response.content)
            self.assertEqual(call.call_args.kwargs["grade_level"], grade)

    def test_the_subject_is_not_sent(self):
        self.course.subject_tag = get_or_create_tag(
            self.teacher, "SUBJECT", "SUBJECT-NAME-MARKER"
        )[0]
        self.course.save()
        _, call = self.post({"prompt": "Make a quiz."})
        self.assertNotIn("SUBJECT-NAME-MARKER", str(call.call_args))
