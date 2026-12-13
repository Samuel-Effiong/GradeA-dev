"""An edit that sends new text AND a new course moves the assignment (owner,
2026-12-13). PATCH kept the old course, could save the new course's category
on it, and answered 502 after the AI call when a topic of the new course was
sent. PATCH and update-async now save the same thing; a topic or category of
the wrong course is refused before any AI call; and a PATCH that fails leaves
the assignment as it was."""

from unittest.mock import patch

from django.urls import reverse
from rest_framework.test import APITestCase

from assignments.models import Assignment
from assignments.tasks import update_assignment_background_task
from assignments.tests_typed_assignment_format import EXTRACT, TYPED, payload
from classrooms.models import CourseCategory, Topic
from classrooms.tests_e2_fixtures import (
    categories_on,
    fund_wallet,
    make_assignment,
    make_course,
    make_teacher,
)

ROUTES = ("assignment-detail", "assignment-update-async")
PLACE = ("course_id", "topic_id", "category_id")


def category(course):
    return CourseCategory.objects.create(course=course, name="Exam", weight_percent=100)


@categories_on
class MoveWithNewText(APITestCase):
    def setUp(self):
        self.teacher = make_teacher()
        self.old, self.new = make_course(self.teacher), make_course(self.teacher)
        self.old_topic = Topic.objects.create(name="Old", course=self.old)
        self.new_topic = Topic.objects.create(name="New", course=self.new)
        self.client.force_authenticate(self.teacher)

    def make(self, **fields):
        return make_assignment(self.old, topic=self.old_topic, **fields)

    def edit(self, route, assignment, **body):
        """The request, and the background task when the route queues one."""
        url = reverse(route, kwargs={"pk": assignment.pk})
        body = {
            key: str(value.pk) if hasattr(value, "pk") else value
            for key, value in body.items()
        }
        with patch("assignments.views.launch_processing_task") as launch:
            launch.return_value.id = "task"
            response = self.client.patch(
                url, {"raw_input": TYPED, **body}, format="json"
            )
        if launch.called:
            update_assignment_background_task.apply(
                args=list(launch.call_args.args[2:]), kwargs=launch.call_args.kwargs
            ).get()
        return response

    def place(self, assignment):
        return Assignment.objects.values_list(*PLACE).get(pk=assignment.pk)

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_the_new_course_topic_and_category_are_saved(self, _ai):
        fund_wallet(self.teacher)
        old_exam, new_exam = category(self.old), category(self.new)
        for route in ROUTES:
            with self.subTest(route=route):
                assignment = self.make(category=old_exam)
                response = self.edit(
                    route,
                    assignment,
                    course=self.new,
                    topic=self.new_topic,
                    category=new_exam,
                )
                self.assertIn(response.status_code, (200, 202), response.content[:300])
                self.assertEqual(
                    self.place(assignment),
                    (self.new.pk, self.new_topic.pk, new_exam.pk),
                )
                assignment.refresh_from_db()
                self.assertEqual(assignment.question_count, 1)

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_the_old_topic_and_category_can_be_left_behind(self, _ai):
        """The new course has no categories, so the old one is dropped."""
        fund_wallet(self.teacher)
        old_exam = category(self.old)
        for route in ROUTES:
            with self.subTest(route=route):
                assignment = self.make(category=old_exam)
                response = self.edit(route, assignment, course=self.new, topic=None)
                self.assertIn(response.status_code, (200, 202), response.content[:300])
                self.assertEqual(self.place(assignment), (self.new.pk, None, None))

    @patch(EXTRACT, side_effect=lambda *a, **k: payload())
    def test_text_alone_moves_nothing(self, _ai):
        fund_wallet(self.teacher)
        exam = category(self.old)
        for route in ROUTES:
            with self.subTest(route=route):
                assignment = self.make(category=exam)
                before = self.place(assignment)
                response = self.edit(route, assignment)
                self.assertIn(response.status_code, (200, 202), response.content[:300])
                self.assertEqual(self.place(assignment), before)

    @patch(EXTRACT)
    def test_the_wrong_course_is_refused_before_the_ai(self, ai):
        fund_wallet(self.teacher)
        old_exam, new_exam = category(self.old), category(self.new)
        topic_error = "Topic must belong to the selected course."
        refusals = {
            "the old topic, kept": ({"category": new_exam}, topic_error),
            "the old topic, sent": (
                {"category": new_exam, "topic": self.old_topic},
                topic_error,
            ),
            "the old category": (
                {"category": old_exam, "topic": self.new_topic},
                "object does not exist.",
            ),
            "no category": (
                {"topic": self.new_topic},
                "Choose a category for this assignment.",
            ),
        }
        for route in ROUTES:
            for name, (body, error) in refusals.items():
                with self.subTest(route=route, refused=name):
                    assignment = self.make(category=old_exam)
                    before = self.place(assignment)
                    response = self.edit(route, assignment, course=self.new, **body)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(error, response.content.decode())
                    self.assertEqual(self.place(assignment), before)
        ai.assert_not_called()

    def test_a_patch_that_fails_changes_nothing(self):
        """No credits, then an AI answer that can't be saved."""
        old_exam, new_exam = category(self.old), category(self.new)
        unusable = payload()
        unusable["questions"][0]["points"] = unusable["total_points"] = 0
        for status in (402, 502):
            with self.subTest(status=status), patch(EXTRACT, return_value=unusable):
                assignment = self.make(category=old_exam)
                before = self.place(assignment)
                response = self.edit(
                    "assignment-detail",
                    assignment,
                    course=self.new,
                    topic=self.new_topic,
                    category=new_exam,
                )
                self.assertEqual(response.status_code, status, response.content[:300])
                self.assertEqual(self.place(assignment), before)
            fund_wallet(self.teacher)
