"""Grading a paper before the time it was scheduled for (2026-12-14).

A run that starts clears the paper's schedule, so the teacher sees none. The
waiting message must go too, or it still runs at its time: marked and charged
again, with nothing on the page to say so.
"""

import json
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from assignments.tasks import grade_engine_async
from students.tests_regrade_marks_afresh import API, AfreshBase


class GradedBeforeItsTime(AfreshBase):
    def setUp(self):
        super().setUp()
        self.ai_says(8, 10, 6)

    def schedule(self):
        at = timezone.now() + timedelta(hours=1)
        self.ok(
            self.client_for(self.teacher).post(
                f"{API}submissions/{self.ann_lab.pk}/schedule-grade-async",
                {"schedule_time": at.isoformat()},
                format="json",
            )
        )
        self.ann_lab.refresh_from_db()
        self.assertIsNotNone(self.ann_lab.scheduled_grading_at)

    def waiting(self):
        return PeriodicTask.objects.filter(
            name__startswith=f"grade-submission-{self.ann_lab.pk}-"
        )

    def fire(self):
        """The scheduled time comes: beat sends whatever is still waiting."""
        for task in self.waiting():
            self.deliver((json.loads(task.args), json.loads(task.kwargs), task.name))
        self.ann_lab.refresh_from_db()

    def shown(self):
        """The schedule as the teacher's page has it."""
        page = self.get(self.teacher, f"submissions/{self.ann_lab.pk}")
        return page["scheduled_grading_at"]

    def check_graded_once(self):
        self.ann_lab.refresh_from_db()
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (1, 8))
        self.assertIsNone(self.shown())
        self.fire()
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (1, 8))
        self.assertFalse(self.waiting().exists())

    def test_by_grade_async(self):
        self.schedule()
        self.queued(self.ann_lab)
        self.check_graded_once()

    def test_by_grade_all(self):
        self.schedule()

        def run(*args, **kwargs):
            return self.deliver((args, kwargs, "grade-all-run"))

        with patch.object(grade_engine_async, "delay", side_effect=run):
            self.ok(
                self.client_for(self.teacher).post(
                    f"{API}assignments/{self.lab.pk}/grade-all"
                )
            )
        self.check_graded_once()

    def test_a_later_schedule_set_after_it_runs(self):
        self.schedule()
        self.queued(self.ann_lab)
        self.schedule()
        self.fire()
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))

    def test_another_papers_schedule_is_left(self):
        self.schedule()
        self.queued(self.paper(self.bob, self.lab))
        self.assertEqual(self.waiting().count(), 1)
        self.assertIsNotNone(self.shown())

    def test_the_synchronous_route_leaves_the_schedule_shown_and_waiting(self):
        """As before: it clears nothing, so the page still says when."""
        self.schedule()
        self.sync(self.ann_lab)
        self.assertIsNotNone(self.shown())
        self.assertEqual(self.waiting().count(), 1)

    def test_the_scheduled_run_leaves_its_own_row_to_beat(self):
        self.schedule()
        self.fire()
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (1, 8))
        self.assertIsNone(self.shown())
        self.assertEqual(self.waiting().count(), 1)

    def test_an_automatic_run_that_skips_keeps_the_regrade_waiting(self):
        """It finds the paper graded and does nothing, so the re-grade the
        teacher scheduled must still happen."""
        self.sync(self.ann_lab)
        self.schedule()
        self.deliver(
            (
                [str(self.teacher.pk), str(self.ann_lab.pk)],
                {"only_if_ungraded": True},
                "auto-run",
            )
        )
        self.assertEqual(self.provider.call_count, 1)
        self.fire()
        self.assertEqual((self.provider.call_count, self.ann_lab.score), (2, 10))
