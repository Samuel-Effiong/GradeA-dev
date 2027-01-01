"""Epic H slice 1b: teacher chats are kept 12 months, and erasing a student
removes the turns that name them (owner, 2026-12-31)."""

from datetime import timedelta
from unittest import mock

from dateutil.relativedelta import relativedelta
from django.test import TestCase
from django.utils import timezone

from ai_processor.chat_privacy import delete_turns_naming
from ai_processor.models import AssistantType, ChatMessage, ChatSession, RoleType
from ai_processor.tasks import delete_old_teacher_chat_messages
from classrooms.models import StudentCourse
from students import data_erase
from tags._c1_test_fixtures import World
from users.models import CustomUser, UserTypes

TEACHER = AssistantType.TEACHER_ADMIN_ANALYTICS
SCHOOL_ADMIN = AssistantType.SCHOOL_ADMIN_ANALYTICS


def chat(user, *turns, kind=TEACHER):
    """Turns of (question, answer) in the user's chat."""
    session, _ = ChatSession.objects.get_or_create(user=user, assistant_type=kind)
    for question, answer in turns:
        for role, text in ((RoleType.USER, question), (RoleType.ASSISTANT, answer)):
            ChatMessage.objects.create(session=session, role=role, content=text)
    return session


def questions(session):
    return list(
        ChatMessage.objects.filter(session=session, role=RoleType.USER).values_list(
            "content", flat=True
        )
    )


class _Case(TestCase):
    def setUp(self):
        self.w = World().build()
        self.student = self._student("Leo", "Parkinson")

    def _student(self, first, last):
        student = self.w.user(UserTypes.STUDENT, first)
        CustomUser.objects.filter(pk=student.pk).update(last_name=last)
        student.refresh_from_db()
        return student


class NameSearchTest(_Case):
    def _kept(self, student, *turns):
        ChatMessage.objects.all().delete()
        session = chat(self.w.teacher, *turns)
        deleted = delete_turns_naming(student, [self.w.teacher.pk])
        left = questions(session)
        self.assertEqual(deleted, 2 * (len(turns) - len(left)))
        self.assertEqual(ChatMessage.objects.count(), 2 * len(left))
        return left

    def test_the_question_or_the_answer_can_name_them(self):
        kept = self._kept(
            self.student,
            ("How is leo doing?", "Well."),
            ("Who is failing?", "<p><strong>Leo Parkinson</strong>: 46.00</p>"),
            ("Who else?", "Parkinson&#39;s average is 46."),
            ("What about LEO's quiz?", "Missing."),
            ("Class average?", "73.10"),
        )
        self.assertEqual(kept, ["Class average?"])

    def test_only_whole_words_count(self):
        same = ("Any Leonardo or Galileo project?", "No, but Cleo has one.")
        self.assertEqual(self._kept(self.student, same), [same[0]])

    def test_accents_and_double_names(self):
        student = self._student("José", "García López")
        kept = self._kept(
            student,
            ("How is jose?", "x"),
            ("How is Lopez?", "x"),
            ("How is GARCÍA LÓPEZ?", "x"),
            ("How is Jos?", "x"),
        )
        self.assertEqual(kept, ["How is Jos?"])

    def _check(self, student, stay=(), go=()):
        kept = self._kept(student, *((text, "x") for text in (*stay, *go)))
        self.assertEqual(kept, list(stay))

    def test_an_everyday_word_is_a_name_only_where_a_capital_says_so(self):
        self._check(
            self._student("Will", "Marks"),
            stay=(
                "Who will fail?",
                "Will Leo pass?",
                "Two are late. Will they pass?",
                "<p>Two lost marks.</p><h3>Marks by unit</h3>",
                "<table><tr><th>Marks lost</th><td>12</td></tr></table>",
                "<ul><li>Will need help with fractions</li></ul>",
                "1. Will it rain?",
            ),
            go=(
                "How is Will?",
                "Will",
                "<tr><td>Will</td><td>46.00</td></tr>",
                "<ul><li><strong>Will</strong>: 46.00</li></ul>",
                "<p>Will's average is 46.</p>",
                "<p>Will (46.00) is the lowest.</p>",
                "Leo and Will are late.",
                "will marks is late",
                "Marks, Will",
            ),
        )

    def test_a_function_word_counts_only_beside_the_other_name(self):
        self._check(
            self._student("An", "Long"),
            stay=(
                "An average of 73 is good. An A is rare.",
                "<h3>An Overview</h3><p>An average class.</p>",
                "<table><tr><th>An item</th><td>3</td></tr></table>",
                "Is there An error?",
                "How long is the quiz? Long answers only.",
            ),
            go=(
                "How is An Long?",
                "how is an long",
                "<tr><td>Long, An</td><td>46</td></tr>",
                "<tr><td>An</td><td>46</td></tr>",
                "An's average is 46.",
            ),
        )
        self._check(
            self._student("An", "Nguyen"),
            stay=("An average of 73.", "In Unit 3, two are late."),
            go=("An Nguyen is late.", "How is nguyen?"),
        )

    def test_what_is_missed_for_such_names(self):
        """Known, and told to the owner."""
        self._check(
            self._student("Will", "Marks"),
            stay=("how is will doing", "Will is late.", "Will and Leo are late."),
        )
        self._check(self._student("An", "Nguyen"), stay=("How is An doing?",))

    def test_the_email_counts_and_an_empty_name_matches_nothing(self):
        student = self._student("", "")
        kept = self._kept(student, ("Hi", "Yes"), (f"Write to {student.email}", "x"))
        self.assertEqual(kept, ["Hi"])

    def test_a_turn_does_not_run_into_the_next_chat(self):
        one = chat(self.w.teacher, ("Class average?", "Leo: 46"))
        two = chat(self.w.other_teacher, ("Average?", "73"))
        ids = [self.w.teacher.pk, self.w.other_teacher.pk]
        self.assertEqual(delete_turns_naming(self.student, ids), 2)
        self.assertEqual((questions(one), questions(two)), ([], ["Average?"]))


class EraseTest(_Case):
    TURNS = (("How is Leo?", "46"), ("Average?", "73"))

    def setUp(self):
        super().setUp()
        for course in (self.w.course_a, self.w.course_b):
            StudentCourse.objects.create(student=self.student, course=course)
        self.stranger = self.w.user(UserTypes.TEACHER, "Una")
        self.mine = chat(self.w.teacher, *self.TURNS)
        self.other = chat(self.w.other_teacher, *self.TURNS)
        self.strangers = chat(self.stranger, *self.TURNS)
        self.admins = chat(self.w.school_admin, *self.TURNS, kind=SCHOOL_ADMIN)

    def _left(self):
        return [
            len(questions(s))
            for s in (self.mine, self.other, self.strangers, self.admins)
        ]

    def test_a_full_erase_covers_every_teacher_of_the_student(self):
        result = data_erase.erase_student(
            self.student.pk, data_erase.EraseScope("full"), by=self.w.school_admin
        )
        self.assertEqual(self._left(), [1, 1, 2, 2])
        self.assertGreaterEqual(result["item_count"], 4)

    def test_a_teachers_erase_covers_their_own_chat_only(self):
        scope = data_erase.erase_scope(self.w.teacher, self.student)
        data_erase.erase_student(self.student.pk, scope, by=self.w.teacher)
        self.assertEqual(self._left(), [1, 2, 2, 2])

    def test_a_failure_later_in_the_erase_brings_the_chat_back(self):
        with mock.patch.object(
            data_erase, "_delete_account", side_effect=RuntimeError("injected")
        ), self.assertRaises(RuntimeError):
            data_erase.erase_student(
                self.student.pk, data_erase.EraseScope("full"), by=self.w.school_admin
            )
        self.assertEqual(self._left(), [2, 2, 2, 2])


class RetentionTest(_Case):
    def _aged(self, user, age, kind=TEACHER):
        session = chat(user, ("Q", "A"), kind=kind)
        ChatMessage.objects.filter(session=session).update(
            timestamp=timezone.now() - age
        )
        return session

    def test_only_teacher_messages_older_than_12_months_go(self):
        old = self._aged(self.w.teacher, relativedelta(months=12, days=1))
        recent = self._aged(self.w.other_teacher, relativedelta(months=11, days=20))
        admin = self._aged(
            self.w.school_admin, relativedelta(months=30), kind=SCHOOL_ADMIN
        )
        with mock.patch("ai_processor.chat_privacy._DELETE_BATCH", 1):
            summary = delete_old_teacher_chat_messages()
        self.assertEqual([len(questions(s)) for s in (old, recent, admin)], [0, 1, 1])
        self.assertIn("2", summary)
        self.assertTrue(ChatSession.objects.filter(pk=old.pk).exists())

    def test_nothing_old_is_no_error(self):
        self._aged(self.w.teacher, timedelta(days=1))
        self.assertIn("0", delete_old_teacher_chat_messages())
