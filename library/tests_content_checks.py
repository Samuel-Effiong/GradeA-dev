"""How content enters the shared library (owner go 2026-12-18, 1A, 2A):

1. Members add only by copy-in (their own course assignments, which went
   through the assignment routes and their checks): the member "add new"
   POST is gone (405, as DRF answers a missing method). The school admin's
   add stays, gated by `library_admin_may_author`, and now runs the
   question checks.
2. A member's save (PATCH) runs the same question checks as a course
   assignment save (assignments.serializers): each question's shape, at
   least one question, total points and question count above 0, no two
   questions with one number (H-158), and every question of the
   assignment's type unless HYBRID. A save is partial, so the check reads
   the entry's stored values with the body laid over them. A save that
   sends none of those fields (title, tags, instructions) is not checked,
   so an old entry with bad content can still be renamed or tagged.

3. Copy-in refuses an assignment with no questions yet (null or an empty
   list, for example still being read): that item fails with
   ASSIGNMENT_NOT_READY_TO_COPY, the rest of the batch goes on.

The messages are the assignment save's own; the one new text is item 3's,
approved by the owner word for word (B, 2026-12-18).
"""

import copy
import importlib

from django.test import override_settings

from assignments.models import Assignment
from audit.models import AuditEvent
from classrooms.tests_e2_fixtures import make_assignment

from .tests_library import QUESTIONS, _Library, body, error

models = importlib.import_module("library.models")

flags_on = override_settings(DEPARTMENTS_ENABLED=True)

DUPLICATE = (
    "Two questions have the same number (1). Each question needs its own number."
)
NONE = "Ensure this field has at least 1 elements."
ZERO_POINTS = "Total points must be greater than 0"
ZERO_COUNT = "Question count must be greater than 0"
BAD_TYPE = "Invalid question_type `MCQ`."
MISMATCH = "assignment_type `ESSAY` requires all questions to have question_type"
REQUIRED = "This field is required."


def question(**changes):
    item = copy.deepcopy(QUESTIONS[0])
    item.update(changes)
    return item


@flags_on
class MemberAddIsGoneTests(_Library):
    def test_a_member_post_is_405(self):
        for user in (self.t1, self.t3):
            with self.subTest(user=user.pk):
                response = self.api(user).post(
                    self.list_url(), self.new_entry_body(), format="json"
                )
                self.assertEqual(response.status_code, 405, response.content[:300])
        self.assertFalse(models.LibraryEntry.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action="LIBRARY_ADD").exists())

    def test_the_member_list_still_answers(self):
        self.entry()
        response = self.api(self.t2).get(self.list_url())
        self.assertEqual(response.status_code, 200, response.content[:300])

    def test_copy_in_of_a_good_assignment_is_unchanged(self):
        entry = self.entry()
        self.assertEqual(entry.questions, QUESTIONS)
        self.assertEqual(entry.title, "Fractions quiz")


@flags_on
class CopyInNotReadyTests(_Library):
    NOT_READY = (
        "This assignment isn't ready to copy yet. Wait until its questions are "
        "ready, then try again."
    )

    def test_an_assignment_with_no_questions_fails_that_item_only(self):
        empty = make_assignment(self.course1, "Still reading", questions=[])
        unread = make_assignment(self.course1, "Not read yet")
        Assignment.objects.filter(pk=unread.pk).update(questions=None)
        response = self.copy_in(self.t1, [empty.pk, self.a1.pk, unread.pk])
        self.assertEqual(response.status_code, 200, response.content[:400])
        results = body(response)["results"]
        self.assertEqual([r["ok"] for r in results], [False, True, False])
        for result in (results[0], results[2]):
            self.assertEqual(result["reason_code"], "ASSIGNMENT_NOT_READY_TO_COPY")
            self.assertEqual(result["error"], self.NOT_READY)
        self.assertEqual(
            list(models.LibraryEntry.objects.values_list("title", flat=True)),
            ["Fractions quiz"],
        )


@flags_on
class AdminAddChecksTests(_Library):
    def setUp(self):
        super().setUp()
        self.dept.library_admin_may_author = True
        self.dept.save(update_fields=["library_admin_may_author"])

    def post(self, **extra):
        return self.api(self.admin).post(
            self.admin_list_url(), self.new_entry_body(**extra), format="json"
        )

    def test_valid_content_is_accepted(self):
        response = self.post()
        self.assertEqual(response.status_code, 201, response.content[:300])

    def test_invalid_questions_are_refused_with_the_assignment_messages(self):
        bad_shape = question()
        del bad_shape["question_text"]
        cases: dict[str, dict] = {
            DUPLICATE: {"questions": [question(), question()]},
            NONE: {"questions": []},
            ZERO_POINTS: {"total_points": 0},
            ZERO_COUNT: {"question_count": 0},
            BAD_TYPE: {"questions": [question(question_type="MCQ")]},
            MISMATCH: {"assignment_type": "ESSAY"},
            REQUIRED: {"questions": [bad_shape]},
        }
        for message, extra in cases.items():
            with self.subTest(message=message):
                response = self.post(**extra)
                self.assertEqual(response.status_code, 400, response.content[:300])
                self.assertIn(message, response.content.decode())
        self.assertFalse(models.LibraryEntry.objects.exists())

    def test_questions_are_required(self):
        payload = self.new_entry_body()
        del payload["questions"]
        response = self.api(self.admin).post(
            self.admin_list_url(), payload, format="json"
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(REQUIRED, response.content.decode())

    def test_a_title_is_still_required(self):
        response = self.post(title=" ")
        self.assertEqual(response.status_code, 400, response.content[:300])

    def test_with_authoring_off_the_admin_is_still_refused(self):
        self.dept.library_admin_may_author = False
        self.dept.save(update_fields=["library_admin_may_author"])
        response = self.post()
        self.assertEqual(response.status_code, 403, response.content[:300])
        self.assertEqual(error(response)["reason_code"], "LIBRARY_ADMIN_MAY_NOT_ADD")


@flags_on
class MemberSaveChecksTests(_Library):
    def setUp(self):
        super().setUp()
        self.e = self.entry()

    def patch(self, payload, version=None):
        self.e.refresh_from_db()
        return self.api(self.t2).patch(
            self.detail_url(self.e),
            payload,
            format="json",
            HTTP_IF_MATCH='"%d"' % (version or self.e.version),
        )

    def test_each_check_refuses_and_changes_nothing(self):
        bad_shape = question()
        del bad_shape["question_text"]
        cases: dict[str, dict] = {
            DUPLICATE: {"questions": [question(), question()]},
            NONE: {"questions": []},
            ZERO_POINTS: {"total_points": 0},
            ZERO_COUNT: {"question_count": 0},
            BAD_TYPE: {"questions": [question(question_type="MCQ")]},
            MISMATCH: {
                "assignment_type": "ESSAY",
                "questions": [question(question_text="Explain.")],
            },
            REQUIRED: {"questions": [bad_shape]},
        }
        for message, payload in cases.items():
            with self.subTest(message=message):
                response = self.patch(payload)
                self.assertEqual(response.status_code, 400, response.content[:300])
                self.assertIn(message, response.content.decode())
        self.e.refresh_from_db()
        self.assertEqual((self.e.version, self.e.questions), (1, QUESTIONS))

    def test_the_check_reads_the_stored_values_under_the_body(self):
        # Only the type is sent; the stored questions are OBJECTIVE.
        refused = self.patch({"assignment_type": "ESSAY"})
        self.assertEqual(refused.status_code, 400, refused.content[:300])
        self.assertIn(MISMATCH, refused.content.decode())
        # Stored questions with a duplicate number are caught when only the
        # count is sent.
        models.LibraryEntry.objects.filter(pk=self.e.pk).update(
            questions=[question(), question()]
        )
        stored = self.patch({"question_count": 2})
        self.assertEqual(stored.status_code, 400, stored.content[:300])
        self.assertIn(DUPLICATE, stored.content.decode())
        hybrid = self.patch({"assignment_type": "HYBRID", "questions": QUESTIONS})
        self.assertEqual(hybrid.status_code, 200, hybrid.content[:300])

    def test_a_valid_content_save_is_accepted(self):
        response = self.patch(
            {"questions": [question(question_text="3+3?")], "total_points": 10}
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(body(response)["questions"][0]["question_text"], "3+3?")

    def test_saves_without_question_fields_are_not_blocked_by_old_bad_content(self):
        models.LibraryEntry.objects.filter(pk=self.e.pk).update(
            questions=[question(), question()], total_points=0, question_count=0
        )
        for payload in (
            {"title": "Renamed"},
            {"tag_ids": []},
            {"instructions": "New instructions."},
        ):
            with self.subTest(payload=payload):
                response = self.patch(payload)
                self.assertEqual(response.status_code, 200, response.content[:300])
