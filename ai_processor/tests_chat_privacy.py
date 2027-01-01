"""Epic H slice 1b: teacher chats are kept 12 months, and erasing a student
removes the turns that name them (owner, 2026-12-31)."""

import time
from datetime import timedelta
from unittest import mock

from dateutil.relativedelta import relativedelta
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from ai_processor.chat_privacy import _NameSearch, delete_turns_naming
from ai_processor.models import AssistantType, ChatMessage, ChatSession, RoleType
from ai_processor.name_words import ALL_WORDS
from ai_processor.tasks import delete_old_teacher_chat_messages
from classrooms.models import StudentCourse
from students import data_erase
from tags._c1_test_fixtures import World
from users.models import CustomUser, UserTypes

TEACHER = AssistantType.TEACHER_ADMIN_ANALYTICS
SCHOOL_ADMIN = AssistantType.SCHOOL_ADMIN_ANALYTICS

#: What a class chat says with no student in it.
ORDINARY = (
    "An average of 73 is good. An A is rare. In Unit 3, two are late.",
    "They don't have missing work. It won't change. You can't tell yet.",
    "He's missing two quizzes, and she's late. That's rare. Who's next? What's due?",
    "Here's the list. There's one more. Let's look at it. It's in Unit 2.",
    "Will they pass? Will it rain? May I see it? Can you help? Do they know?",
    "Who will fail? Two may pass. Mark the quiz. Grace is given for late work.",
    "The quiz is due in May. The June test and the April essay are graded.",
    "It was due on Friday, May 5. On Sunday, August 2, it closed.",
    "The French quiz was hard. The Spanish and English classes did better.",
    "In Math, the Art of Problem Solving unit went well. Science and History next.",
    "See Page 4 of the Paper. The Reading Test has one Part. Grade 9 did best.",
    "Two students lost marks. Mark: 18/20. Best: 95. Good: 12. Late: 3. Long: 2.",
    "Black History Month starts in February. The White House essay is due Monday.",
    "They read Animal Farm, The Scarlet Letter and The Great Gatsby this Spring.",
    "The Civil War unit and the World War II test are in Period 2.",
    "Most of them did well. All but one passed. No one failed. So far, so good.",
    "Next, reteach question 2. First, go over the Key Terms. Then, give a Short Quiz.",
    "How long is it? Long answers only. An Early Draft is fine. Even so, try again.",
    "Strong work in Chapter 3; Weak work in Chapter 4. Fair enough. Well done!",
    "Question: Will it count? Note: Good work is rare. Reminder: Hope is not a plan.",
    "Two are late \u2013 Will they pass? \u201cGood question,\u201d you\u2019d say. They don\u2019t know.",
    "<h2>Missing Work by Student</h2><p>None.</p><h3>Signs of Hope</h3><p>A few.</p>",
    "<h3>Marks by Unit</h3><h3>An Overview</h3><h3>Long Term Trends</h3>",
    "<p><strong>Summer Reading:</strong> Done.</p><p><em>Price:</em> none.</p>",
    "<ol><li>Will need help with fractions</li><li>Page 4 again</li></ol>",
    "<ul><li><strong>Strong:</strong> Unit 1</li><li><strong>Weak:</strong> Unit 2</li></ul>",
    "<table><tr><th>Grade</th><th>Mark</th><th>Page</th><th>Unit</th><th>Art</th></tr>"
    "<tr><td>Late</td><td>Good</td><td>No</td><td>May</td><td>French</td></tr></table>",
    "| Score | Class | Point |\n|---|---|---|\n| High | English | All |",
    "Students at risk: none. Trend: up. Means: 73.1 and 70.0. Weeks: 3.",
    "- Best results in Algebra\n- Good effort in Class\n1. Price of each Book",
    "You could give a Short Quiz on the Moon, the Sun and Fields of Force.",
    "The answer keys are ready. The quiz counts for 10%. Two left it blank.",
    "Try a shorter quiz. Find the angle. Sample: 12. Numbers: 3. Keys: on Page 4.",
    "Smith et al. wrote it. This WILL count, but ALL work is due. SEE PAGE 4.",
    "<h2>GOOD WORK AND HOPE</h2><td>US</td><td>IT</td><td>NO</td><td>ALL</td>",
    "Will submitted work count? Will missed quizzes matter? Will answered ones?",
    "Most questions are at Bloom's lowest level. See Bloom\u2019s Taxonomy.",
    "how is the class doing in may? who won? what does it mean by grade? read on",
    "The force is F = ma. The slope is \\\\tan(x), and the limit is \\\\lim. 10 points max.",
)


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


class NamesAndWordsTest(SimpleTestCase):
    def _check(self, first, last, go=(), stay=(), middle=""):
        student = CustomUser(first_name=first, middle_name=middle, last_name=last)
        search = _NameSearch(student)
        for expected, texts in ((True, go), (False, stay)):
            for text in texts:
                with self.subTest(name=(first, middle, last), text=text):
                    self.assertIs(search.found_in(text), expected)

    def test_no_word_that_is_a_name_matches_ordinary_text(self):
        """The rule: a sentence with no student in it is never deleted."""
        for word in sorted(ALL_WORDS):
            for first, last in ((word.capitalize(), "Qzx"), ("Qzx", word)):
                search = _NameSearch(CustomUser(first_name=first, last_name=last))
                found = [text for text in ORDINARY if search.found_in(text)]
                self.assertEqual(found, [], word)

    def test_what_is_said_of_a_thing_does_not_make_a_word_a_name(self):
        """ "Gold", "Light" and "Hope" open ordinary sentences too."""
        said = (
            "is a wave.",
            "is not a plan.",
            "is the thing with feathers.",
            "was used in class.",
            "was missing from the poem.",
            "has the highest density.",
            "has a price.",
            "has two properties.",
            "has 26 protons.",
            "is one theme of the poem.",
            "had faded by then.",
            "does not pass through glass.",
            "did not last.",
            "needs more water.",
            "improved over time.",
            "got better.",
            "passed through it.",
        )
        for word in sorted(ALL_WORDS):
            search = _NameSearch(CustomUser(first_name=word, last_name="Qzx"))
            text = " ".join(f"{word.capitalize()} {rest}" for rest in said)
            self.assertFalse(search.found_in(text), word)

    def test_what_is_said_of_a_student_does(self):
        for name in ("Grace", "Hope", "Hunter", "Victor", "Will"):
            self._check(
                name,
                "Qzx",
                go=(
                    f"{name} has the lowest average.",
                    f"{name} scored 46.",
                    f"{name} has 3 missing assignments.",
                    f"{name} has 12 late essays and {name} is 12 points behind.",
                    f"Two are late. {name} is late again.",
                    f"<li>{name} missed the quiz</li>",
                    f"{name} didn\u2019t submit it.",
                    f"{name} needs help with fractions.",
                    f"{name} got a 46 and {name} improved by 4.",
                ),
            )
        for name in ("April", "May", "Page", "Grade", "Mark", "An"):
            self._check(name, "Qzx", stay=(f"{name} has the lowest average.",))

    def test_names_in_capitals(self):
        self._check(
            "Will",
            "Rose",
            go=("WILL ROSE: 46", "ROSE, WILL", "<td>WILL</td>", "WILL: 46"),
            stay=("This WILL count.",),
        )
        self._check("Al", "Qzx", go=("Is Al late?",), stay=("Smith et al. say so",))

    def test_an_everyday_word_with_a_capital_a_sentence_does_not_explain(self):
        self._check(
            "Will",
            "Rose",
            go=(
                "How is Will?",
                "Is Will late?",
                "Will",
                "<tr><td>Will</td><td>46.00</td></tr>",
                "<ul><li><strong>Will</strong>: 46.00</li></ul>",
                "<p>Will's average is 46.</p>",
                "<p>Will\u2019s average is 46.</p>",
                "<p>Will (46.00) is the lowest.</p>",
                "Leo and Will are late.",
                "At risk: Will, Leo.",
                "Rose, Will",
                "Will Rose is late.",
            ),
            stay=("Will Leo pass?", "Two are late. Will they pass?", "Will it?"),
        )

    def test_a_word_that_heads_a_column(self):
        self._check(
            "Mark",
            "Qzx",
            go=("How is Mark doing?", "Mark's average is 46.", "Leo and Mark."),
            stay=("Mark: 18/20", "<th>Mark</th>", "Mark it again."),
        )

    def test_a_function_word_needs_the_other_name(self):
        self._check(
            "An",
            "Long",
            go=(
                "How is An Long?",
                "<tr><td>Long, An</td><td>46</td></tr>",
                "<tr><td>An</td><td>46</td></tr>",
                "An's average is 46.",
            ),
            stay=("How long an essay is it?", "An item", "Is there An error?"),
        )
        self._check(
            "An",
            "Nguyen",
            go=("An Nguyen is late.", "How is nguyen?"),
            stay=("An average of 73.",),
        )

    def test_dates_languages_and_school_words_need_the_other_name(self):
        for first in ("May", "April", "French", "Summer", "Grade", "Page"):
            self._check(
                first, "Qzx", go=(f"How is {first} Qzx?",), stay=(f"See {first} 5.",)
            )

    def test_an_apostrophe(self):
        for mark in "'\u2019":
            self._check("Don", "Qzx", stay=(f"They don{mark}t know. Don{mark}t ask.",))
            self._check("Won", "Qzx", stay=(f"It won{mark}t. Won{mark}t it?",))
            self._check("Qzx", "He", stay=(f"He{mark}s late. And He{mark}s right.",))
            self._check("Don", "Qzx", go=(f"Don{mark}s average", "How is don?"))
            for typed in "'\u2019":
                self._check("Qzx", f"O{typed}Brien", go=(f"Is O{mark}Brien late?",))

    def test_the_middle_name_between_two_words(self):
        self._check("An", "Do", middle="Thi", go=("An Thi Do: 46", "An Do: 46"))

    def test_each_part_of_a_longer_name(self):
        self._check("Ana Maria", "Smith-Jones", go=("Is Ana late?", "jones", "Maria"))
        self._check("Qzx", "van der Berg", stay=("The van is der best",))
        self._check("Qzx", "Jo-An", stay=("An average",))

    def test_a_very_long_line_does_not_hold_up_an_erase(self):
        search = _NameSearch(CustomUser(first_name="Will", last_name="Rose"))
        started = time.monotonic()
        for text in ("<" * 30_000 + "Will " * 6_000, "Mr Will Rate, " * 4_000):
            search.found_in(text)
        self.assertLess(time.monotonic() - started, 5)  # took 34 s; now under 1

    def test_what_is_missed(self):
        """Known, and told to the owner."""
        self._check(
            "Will",
            "Rose",
            stay=(
                "how is will doing",
                "Will and Leo are late.",
                "Will worked hard.",
                "Student Will has 46",
            ),
        )
        self._check("An", "Nguyen", stay=("How is An doing?",))
        self._check("May", "Qzx", stay=("How is May doing?", "May: 46"))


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
