"""Moving an assignment to another course recalculates both courses' stored
final grades (owner, 2026-12-13). Nothing did: the old course kept counting
the moved work and the new one did not count it until some later save. The
plain points-weighted grade changes too, so this holds with
GRADE_CATEGORIES_ENABLED on or off."""

import logging
import threading
from unittest.mock import patch

from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django_celery_beat.models import PeriodicTask
from rest_framework.test import APIClient

from assignments.models import Assignment
from audit.enums import AuditAction
from audit.models import AuditEvent
from classrooms import grade_categories
from classrooms.models import Course, CourseCategory, StudentCourse
from tags.models import TagType
from tags.services import get_or_create_tag

from .tests_e2_fixtures import (
    categories_off,
    categories_on,
    enroll,
    future,
    grade,
    make_assignment,
    make_course,
    make_student,
    make_teacher,
    past,
)

RECALCULATE = "classrooms.grade_categories.recalculate_course"


class MoveFixture:
    """`both` is in both courses; `old_only` and `new_only` in one each. The
    moved assignment is past due and scored 50 by both of its students."""

    def build(self):
        self.teacher = make_teacher()
        self.old, self.new = make_course(self.teacher), make_course(self.teacher)
        self.both, self.old_only, self.new_only = (make_student() for _ in range(3))
        for name in ("both", "old_only", "new_only"):
            student = getattr(self, name)
            student.last_name = name  # no two alike in one course
            student.save()
        self.moved = make_assignment(self.old, due_date=past())
        stays, other = make_assignment(self.old), make_assignment(self.new)
        for student in (self.both, self.old_only):
            enroll(student, self.old)
            grade(student, self.moved, 50)
            grade(student, stays, 100)
        for student in (self.both, self.new_only):
            enroll(student, self.new)
            grade(student, other, 80)

    def grades(self):
        """(both, old_only) in the old course, (both, new_only) in the new."""
        stored = {
            (row.course_id, row.student_id): row.final_grade
            for row in StudentCourse.objects.all()
        }
        return [
            stored[course.pk, student.pk]
            for course, student in (
                (self.old, self.both),
                (self.old, self.old_only),
                (self.new, self.both),
                (self.new, self.new_only),
            )
        ]

    def changes(self):
        events = AuditEvent.objects.filter(action=AuditAction.GRADE_CHANGE)
        return sorted(
            (e.metadata["course_id"], e.metadata["student_id"])
            for e in events
            if e.target_type == "StudentCourse"
        )


class MoveRecalculatesBothCourses(MoveFixture, TestCase):
    def setUp(self):
        self.build()
        self.assertEqual(self.grades(), [75, 75, 80, 80])

    def move(self):
        client = APIClient()
        client.force_authenticate(self.teacher)
        with self.captureOnCommitCallbacks(execute=True):
            response = client.patch(
                reverse("assignment-detail", kwargs={"pk": self.moved.pk}),
                {"course": str(self.new.pk)},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.content[:300])

    def pairs(self, *rows):
        return sorted((str(course.pk), str(student.pk)) for course, student in rows)

    @categories_on
    def test_with_categories_on(self):
        """The new-only student now has missing work, so 80 of 200."""
        self.move()
        self.assertEqual(self.grades(), [100, 100, 65, 40])
        self.assertEqual(
            self.changes(),
            self.pairs(
                (self.old, self.both),
                (self.old, self.old_only),
                (self.new, self.both),
                (self.new, self.new_only),
            ),
        )

    @categories_off
    def test_with_categories_off(self):
        """The plain grade: missing work is never counted."""
        self.move()
        self.assertEqual(self.grades(), [100, 100, 65, 80])
        self.assertEqual(
            self.changes(),
            self.pairs(
                (self.old, self.both), (self.old, self.old_only), (self.new, self.both)
            ),
        )

    @categories_on
    def test_each_course_once_when_the_category_changes_too(self):
        exam = CourseCategory.objects.create(
            course=self.new, name="Exam", weight_percent=100
        )
        self.moved.course, self.moved.category = self.new, exam
        with patch(RECALCULATE, wraps=grade_categories.recalculate_course) as recompute:
            with self.captureOnCommitCallbacks(execute=True):
                self.moved.save()
        self.assertCountEqual(
            [call.args[0] for call in recompute.call_args_list],
            [self.old.pk, self.new.pk],
        )
        # Only the moved work has a category in the new course.
        self.assertEqual(self.grades(), [100, 100, 50, 0])

    @categories_on
    def test_a_failed_recalculation_stops_neither_the_move_nor_the_other_course(self):
        real = grade_categories.recalculate_course
        new = [100, 100, 65, 40]
        for failing, expected in (
            (self.old, [75, 75, *new[2:]]),
            (self.new, [*new[:2], 80, 80]),
        ):
            with self.subTest(failing="old" if failing is self.old else "new"):
                sid = transaction.savepoint()

                def recalculate(course_id, failing=failing, **kwargs):
                    if course_id == failing.pk:
                        raise RuntimeError(f"secret {self.both.email}")
                    return real(course_id, **kwargs)

                with (
                    patch(RECALCULATE, side_effect=recalculate),
                    self.assertLogs(level="ERROR") as logs,
                ):
                    self.move()  # answers 200
                self.moved.refresh_from_db()
                self.assertEqual(self.moved.course_id, self.new.pk)
                self.assertEqual(self.grades(), expected)
                (record,) = logs.records
                line = logging.Formatter().format(record)
                self.assertIn(str(failing.pk), line)
                self.assertIn("error=RuntimeError", line)
                self.assertNotIn("secret", line)
                self.assertNotIn(self.both.email, line)
                transaction.savepoint_rollback(sid)

    def test_an_edit_that_moves_nothing_recalculates_nothing(self):
        for flag in (categories_on, categories_off):
            with self.subTest(flag=flag.options), flag, patch(RECALCULATE) as recompute:
                assignment = Assignment.objects.get(pk=self.moved.pk)
                assignment.title = "Renamed"
                with self.captureOnCommitCallbacks(execute=True):
                    assignment.save()
                    # A course set in memory but not named is not saved.
                    assignment.course = self.new
                    assignment.save(update_fields=["title"])
                recompute.assert_not_called()

    @categories_on
    def test_the_missing_work_task_follows_the_new_course(self):
        Course.objects.filter(pk=self.new.pk).update(missing_counts_as_zero=False)
        assignment = make_assignment(self.old, due_date=future())
        tasks = PeriodicTask.objects.filter(
            name=grade_categories.missing_work_task_name(assignment.pk)
        )
        self.assertEqual(tasks.count(), 1)
        for course, count in ((self.new, 0), (self.old, 1)):
            assignment.course = Course.objects.get(pk=course.pk)
            assignment.save()
            self.assertEqual(tasks.count(), count)


@categories_on
@override_settings(TAGS_ENABLED=True)
class MovesAtTheSameTimeAsOtherEdits(MoveFixture, TransactionTestCase):
    """The move is inside a transaction, as an edit with new text saves it."""

    def setUp(self):
        self.build()
        self.errors = []

    def run_together(self, *targets):
        def guarded(target):
            try:
                target()
            except Exception as exc:
                self.errors.append(repr(exc))
            finally:
                connection.close()

        threads = [threading.Thread(target=guarded, args=[t]) for t in targets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(self.errors, [])

    def test_two_opposite_moves_do_not_deadlock(self):
        """Each thread stops after its first course until the other has done
        one too: holding one course's grades while waiting for the other's
        would deadlock here every time."""
        back = make_assignment(self.new)
        grade(self.both, back, 20)
        meet, real = threading.Barrier(2), grade_categories.recalculate_course
        seen = threading.local()

        def recalculate(*args, **kwargs):
            result = real(*args, **kwargs)
            if not getattr(seen, "first", False):
                seen.first = True
                try:
                    meet.wait(timeout=2)
                except threading.BrokenBarrierError:
                    pass
            return result

        def move(assignment, course):
            with transaction.atomic():
                assignment.course = course
                assignment.save()

        with patch(RECALCULATE, side_effect=recalculate):
            self.run_together(
                lambda: move(self.moved, self.new), lambda: move(back, self.old)
            )
        # both: old (100 + 20) / 200, new (80 + 50) / 200
        grades = self.grades()
        self.assertEqual((grades[0], grades[2]), (60, 65))

    def move_while(self, edit):
        """Move, and before that commits, run `edit` (or wait 2 seconds for
        it: it may have to wait for the commit)."""
        moved, edited = threading.Event(), threading.Event()

        def move():
            with transaction.atomic():
                self.moved.course = self.new
                self.moved.save()
                moved.set()
                edited.wait(timeout=2)

        def other():
            moved.wait(timeout=10)
            edit()
            edited.set()

        self.run_together(move, other)

    def test_a_move_and_new_categories_do_not_deadlock(self):
        """New categories lock the course, then its grades. The move's commit
        needs the course row (its foreign key), so it must not be holding
        grades by then."""
        self.move_while(
            lambda: grade_categories.set_course_categories(
                self.new,
                [{"name": "Exam", "weight_percent": 100}],
                actor=self.teacher,
            )
        )
        # Nothing in the new course has a category yet.
        self.assertEqual(self.grades(), [100, 100, None, None])

    def test_a_move_and_a_new_subject_do_not_deadlock(self):
        """A course edit locks its subject tag, then the course."""
        subject = get_or_create_tag(self.teacher, TagType.SUBJECT, "Biology")[0]

        def edit():
            client = APIClient()
            client.force_authenticate(self.teacher)
            response = client.patch(
                reverse("course-detail", kwargs={"pk": self.new.pk}),
                {"subject_tag_id": str(subject.pk)},
                format="json",
            )
            self.assertEqual(response.status_code, 200, response.content[:300])

        self.move_while(edit)
        self.assertEqual(self.grades(), [100, 100, 65, 40])
        self.new.refresh_from_db()
        self.assertEqual(self.new.subject_tag_id, subject.pk)
