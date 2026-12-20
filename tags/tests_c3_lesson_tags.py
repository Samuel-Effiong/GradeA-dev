"""Epic C3: LESSON tags (plan team/PLAN_C3_E4_2026-12-03.md §3.1-§3.7;
BE-C-01/03/04/05/06/08, FR-C-01/03/04/05/06/08; owner answers 2026-12-03:
Q1-Q5 A, W1-W3 approved).

* A LESSON tag points at one lesson (`Tag.lesson`, RESTRICT). One per scope
  per lesson: a teacher's own, or a department's for a published lesson of
  that department only. Its name is the lesson's title (up to 255
  characters); two lessons may share a title.
* It cannot be renamed (LESSON_TAG_RENAME_NOT_ALLOWED); its name follows the
  lesson, for owners who can read the lesson now (others keep the last title
  they saw).
* Lessons never carry a LESSON tag (Q2 A).
* Deleting a lesson that is a LESSON tag on items: LESSON_IN_USE (409) with
  the count, then a delete with `expected_tag_count` removes the tags (the
  items stay). The department delete and the school hard delete remove them
  too; the reassign moves them by lesson, never by name.
* Copies resolve a LESSON tag by lesson; a tag the destination may not point
  at is dropped and counted (`lesson_tags_dropped`, Q4 A).
* A department LESSON tag whose lesson is back in draft is seen by the
  lesson's creator alone, on every department tag route (`tags_of`).
"""

import importlib
import uuid

from django.db import IntegrityError, transaction
from django.http import Http404
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from assignments import copy as copying
from assignments.models import Assignment
from audit.enums import AuditAction, ReasonCode
from audit.models import AuditEvent
from AutoGrader.reason_codes import REASON_CODES, CodedError
from AutoGrader.testing.concurrency import run_concurrently
from billing.testing.zero_credit import assert_operation_is_zero_credit
from departments import service as department_service
from departments.models import DepartmentMembership
from lessons.tests_s6_department import _DeptWorld, doc
from library.tests_library import QUESTIONS
from tags._c1_test_fixtures import World, data, envelope
from tags.models import AssignmentTag, OwnerType, Tag, TagType

models = importlib.import_module("lessons.models")
lesson_service = importlib.import_module("lessons.service")
services = importlib.import_module("tags.services")
library_service = importlib.import_module("library.service")
normalize = importlib.import_module("tags.normalize")

API = "/api/v1/"
all_on = override_settings(
    LESSONS_ENABLED=True, DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True
)
PUBLISHED, DRAFT = "PUBLISHED", "DRAFT"
LESSON = "LESSON"


def lesson_tag(owner, actor, lesson):
    return services.get_or_create_lesson_tag(owner, actor, lesson.pk)[0]


class _World(_DeptWorld):
    """_DeptWorld (two departments of one school, a far school, an
    individual teacher) plus each member's course and assignments."""

    def setUp(self):
        super().setUp()
        self.w = World()
        self.course = self.w.course(self.editor)
        self.course2 = self.w.course(self.editor2)
        self.a1 = self.w.assignment(self.course, "Cells")
        self.a2 = self.w.assignment(self.course, "Genetics")
        self.b1 = self.w.assignment(self.course2, "Forces")
        # Copy-in takes assignments with questions only (owner 2026-12-18).
        Assignment.objects.filter(pk__in=[self.a1.pk, self.a2.pk, self.b1.pk]).update(
            questions=QUESTIONS
        )

    def own(self, teacher, title="My fractions"):
        return lesson_service.create_lesson(
            teacher,
            title=title,
            content=doc(),
            source=models.LessonSource.UPLOAD,
        )

    def attach(self, assignment, teacher, *tags):
        return services.set_assignment_tags(
            assignment, [t.pk for t in tags], teacher=teacher
        )

    def entry_with(self, *tags):
        """A library entry of self.dept carrying `tags` (department tags)."""
        source = self.w.assignment(self.course, "Shared")
        Assignment.objects.filter(pk=source.pk).update(questions=QUESTIONS)
        entry = library_service.copy_in(self.editor, self.dept, [source.pk])[0]
        entry = library_service.LibraryEntry.objects.get(pk=entry["entry_id"])
        library_service._set_tags(entry, tags)
        return entry


# --- the row ---------------------------------------------------------------------


@all_on
class RowTests(_World):
    def test_a_lesson_tag_points_at_its_lesson_and_takes_its_title(self):
        lesson = self.own(self.editor, "Equivalent fractions")
        tag, created = services.get_or_create_lesson_tag(
            self.editor, self.editor, lesson.pk
        )
        self.assertTrue(created)
        self.assertEqual(
            (tag.tag_type, tag.lesson_id, tag.name, tag.normalized_name),
            (LESSON, lesson.pk, "Equivalent fractions", "equivalent fractions"),
        )
        self.assertEqual((tag.owner_type, tag.teacher_id), ("TEACHER", self.editor.pk))
        again, created = services.get_or_create_lesson_tag(
            self.editor, self.editor, lesson.pk
        )
        self.assertEqual((again.pk, created), (tag.pk, False))

    def test_the_type_label_is_lesson(self):  # W3
        self.assertEqual(TagType(LESSON).label, "Lesson")

    def test_two_lessons_may_share_a_title(self):
        one = self.own(self.editor, "Fractions")
        two = self.own(self.editor, "Fractions")
        self.assertNotEqual(
            lesson_tag(self.editor, self.editor, one).pk,
            lesson_tag(self.editor, self.editor, two).pk,
        )

    def test_a_255_character_title_is_kept_whole(self):
        title = "F" * 255
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor, title))
        tag.refresh_from_db()
        self.assertEqual((tag.name, len(tag.normalized_name)), (title, 255))

    def test_a_title_that_normalizes_to_nothing_still_gets_a_key(self):
        lesson = self.own(self.editor, "Fractions")
        # The lesson service refuses a blank title, so the guard is reached
        # only through a title the tag rule strips (format characters).
        models.Lesson.objects.filter(pk=lesson.pk).update(title="​‍")
        tag = lesson_tag(self.editor, self.editor, lesson)
        self.assertEqual(tag.normalized_name, f"lesson-{lesson.pk}")

    def test_the_database_ties_the_type_to_the_lesson(self):
        lesson = self.own(self.editor)
        for kind, lesson_id in ((LESSON, None), (TagType.UNIT, lesson.pk)):
            with self.subTest(kind=kind), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    Tag.objects.create(
                        tag_type=kind,
                        name="X",
                        normalized_name="x",
                        teacher=self.editor,
                        lesson_id=lesson_id,
                    )

    def test_one_lesson_tag_per_teacher_per_lesson_in_the_database(self):
        lesson = self.own(self.editor)
        lesson_tag(self.editor, self.editor, lesson)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tag.objects.create(
                tag_type=LESSON,
                name="Other",
                normalized_name="other",
                teacher=self.editor,
                lesson=lesson,
            )

    def test_one_lesson_tag_per_department_per_lesson_in_the_database(self):
        lesson = self.make()
        lesson_tag(self.dept, self.editor, lesson)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tag.objects.create(
                tag_type=LESSON,
                owner_type=OwnerType.DEPARTMENT,
                name="Other",
                normalized_name="other",
                department=self.dept,
                lesson=lesson,
            )

    def test_two_department_lessons_may_share_a_title(self):
        one, two = self.make(title="Fractions"), self.make(title="Fractions")
        self.assertNotEqual(
            lesson_tag(self.dept, self.editor, one).pk,
            lesson_tag(self.dept, self.editor, two).pk,
        )

    def test_subject_and_unit_names_stay_unique_and_100_long(self):
        services.get_or_create_tag(self.editor, TagType.UNIT, "Cells")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tag.objects.create(
                tag_type=TagType.UNIT,
                name="CELLS",
                normalized_name="cells",
                teacher=self.editor,
            )
        with self.assertRaises(CodedError) as caught:
            services.get_or_create_tag(self.editor, TagType.UNIT, "x" * 101)
        self.assertEqual(caught.exception.reason_code, "TAG_NAME_TOO_LONG")

    def test_the_name_path_refuses_the_lesson_type(self):
        with self.assertRaises(ValueError):
            services.get_or_create_tag(self.editor, LESSON, "Fractions")

    def test_the_create_records_the_lesson_id_only(self):
        lesson = self.own(self.editor, "Secret title")
        tag = lesson_tag(self.editor, self.editor, lesson)
        event = AuditEvent.objects.get(
            action=AuditAction.TAG_CREATE, target_id=str(tag.pk)
        )
        self.assertEqual(
            event.metadata, {"tag_type": LESSON, "lesson_id": str(lesson.pk)}
        )
        self.assertNotIn("Secret", str(event.metadata))

    def test_the_new_operations_are_zero_credit(self):  # FR-B-10
        lesson = self.own(self.editor)
        tag = assert_operation_is_zero_credit(
            self,
            "tag.lesson_get_or_create",
            lambda: lesson_tag(self.editor, self.editor, lesson),
        )
        assert_operation_is_zero_credit(
            self,
            "tag.lesson_title_sync",
            lambda: lesson_service.update_lesson(
                lesson, self.editor, expected_version=1, title="Renamed"
            ),
        )
        self.attach(self.a1, self.editor, tag)
        assert_operation_is_zero_credit(
            self,
            "tag.lesson_unlink",
            lambda: lesson_service.delete_lesson(
                models.Lesson.objects.get(pk=lesson.pk),
                self.editor,
                expected_tag_count=1,
            ),
        )


# --- who may point a tag at which lesson -------------------------------------------


@all_on
class ScopeTests(_World):
    def test_a_teacher_points_at_lessons_they_can_read_only(self):
        mine = self.own(self.editor)
        published = self.make()
        self.assertEqual(
            lesson_tag(self.editor2, self.editor2, published).lesson_id, published.pk
        )
        draft_of_another = self.make(actor=self.editor, publish=False)
        for lesson in (draft_of_another, mine):
            with self.subTest(lesson=lesson.title), self.assertRaises(Http404):
                services.get_or_create_lesson_tag(self.editor2, self.editor2, lesson.pk)
        for stranger in self.strangers().values():
            with self.subTest(stranger=stranger.email), self.assertRaises(Http404):
                services.get_or_create_lesson_tag(stranger, stranger, published.pk)
        with self.assertRaises(Http404):
            services.get_or_create_lesson_tag(self.editor, self.editor, uuid.uuid4())
        self.assertFalse(Tag.objects.filter(teacher=self.editor2, lesson=mine).exists())

    def test_a_department_points_at_its_own_published_lessons_only(self):
        published = self.make()
        tag = lesson_tag(self.dept, self.editor, published)
        self.assertEqual(
            (tag.owner_type, tag.department_id, tag.lesson_id),
            ("DEPARTMENT", self.dept.pk, published.pk),
        )
        own_draft = self.make(publish=False)  # the editor's own draft
        other_department = self.make(owner=self.other_dept, actor=self.outsider)
        private = self.own(self.editor)
        for lesson in (own_draft, other_department, private):
            with self.subTest(lesson=lesson.pk), self.assertRaises(Http404):
                services.get_or_create_lesson_tag(self.dept, self.editor, lesson.pk)

    def test_lessons_never_carry_a_lesson_tag(self):  # Q2 A
        lesson = self.own(self.editor)
        other = self.own(self.editor, "Other")
        tag = lesson_tag(self.editor, self.editor, other)
        with self.assertRaises(Http404):
            lesson_service.update_lesson(
                lesson, self.editor, expected_version=1, tag_ids=[tag.pk]
            )
        published = self.make()
        dtag = lesson_tag(self.dept, self.editor, published)
        second = self.make(title="Decimals")
        with self.assertRaises(Http404):
            lesson_service.update_lesson(
                second, self.editor, expected_version=2, tag_ids=[dtag.pk]
            )

    def test_attaching_needs_the_lesson_now_but_kept_links_stay(self):  # Q5 A
        published = self.make()
        tag = lesson_tag(self.editor2, self.editor2, published)
        self.attach(self.b1, self.editor2, tag)
        other = self.w.assignment(self.course2, "Waves")
        DepartmentMembership.objects.filter(
            department=self.dept, teacher=self.editor2
        ).delete()
        with self.assertRaises(Http404):
            self.attach(other, self.editor2, tag)
        # The link already there is kept, and re-sending it is not an add.
        self.attach(self.b1, self.editor2, tag)
        self.assertTrue(
            AssignmentTag.objects.filter(assignment=self.b1, tag=tag).exists()
        )


# --- rename, merge, title sync -----------------------------------------------------


@all_on
class NameTests(_World):
    def test_a_lesson_tag_cannot_be_renamed(self):  # W2
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor))
        with self.assertRaises(CodedError) as caught:
            services.rename_tag(tag, "Something else")
        self.assertEqual(caught.exception.reason_code, "LESSON_TAG_RENAME_NOT_ALLOWED")
        spec = REASON_CODES[ReasonCode("LESSON_TAG_RENAME_NOT_ALLOWED")]
        self.assertEqual(spec.message, "A Lesson tag takes its name from its lesson.")
        self.assertEqual(spec.remediation, "Rename the lesson instead.")
        self.assertEqual(spec.http_status, 400)

    def test_merge_moves_items_between_two_lesson_tags(self):
        x = lesson_tag(self.editor, self.editor, self.own(self.editor, "X"))
        y = lesson_tag(self.editor, self.editor, self.own(self.editor, "Y"))
        self.attach(self.a1, self.editor, x)
        self.attach(self.a2, self.editor, x, y)
        self.assertEqual(services.merge_tags(x, y, 2), 2)
        self.assertEqual(AssignmentTag.objects.filter(tag=y).count(), 2)
        self.assertFalse(Tag.objects.filter(pk=x.pk).exists())

    def test_a_rename_reaches_every_owner_who_can_read_the_lesson(self):
        lesson = self.make(title="Fractions")
        mine = lesson_tag(self.editor, self.editor, lesson)
        theirs = lesson_tag(self.editor2, self.editor2, lesson)
        department = lesson_tag(self.dept, self.editor, lesson)
        lesson_service.update_lesson(
            lesson, self.editor, expected_version=2, title="Fractions, part 2"
        )
        for tag in (mine, theirs, department):
            tag.refresh_from_db()
            self.assertEqual(
                (tag.name, tag.normalized_name),
                ("Fractions, part 2", "fractions, part 2"),
            )

    def test_an_owner_who_cannot_read_it_keeps_the_last_title(self):  # Q5 note
        lesson = self.make(title="Fractions")
        gone = lesson_tag(self.editor2, self.editor2, lesson)
        department = lesson_tag(self.dept, self.editor, lesson)
        mine = lesson_tag(self.editor, self.editor, lesson)
        DepartmentMembership.objects.filter(
            department=self.dept, teacher=self.editor2
        ).delete()
        lesson = lesson_service.update_lesson(
            lesson, self.editor, expected_version=2, title="Ratios"
        )
        gone.refresh_from_db()
        self.assertEqual(gone.name, "Fractions")
        # Back to draft: only the creator reads it, so the department tag
        # freezes too, and the creator's own tag still follows.
        lesson_service.update_lesson(
            lesson,
            self.editor,
            expected_version=3,
            status=DRAFT,
            title="Ratios and rates",
        )
        department.refresh_from_db()
        mine.refresh_from_db()
        self.assertEqual(department.name, "Ratios")
        self.assertEqual(mine.name, "Ratios and rates")

    def test_a_title_that_grows_when_normalized_stays_within_255(self):  # A1
        # NFKC and lower() can lengthen text: "\ufb03" is "ffi", and "\u0130"
        # lower-cases to two characters. Neither the create nor the title
        # sync on a rename may fail (a lesson rename never fails over a tag).
        lesson = self.own(self.editor, "\ufb03" * 255)
        tag = lesson_tag(self.editor, self.editor, lesson)
        tag.refresh_from_db()
        self.assertEqual((len(tag.name), len(tag.normalized_name)), (255, 255))
        self.assertTrue(tag.normalized_name.startswith("ffiffi"))
        lesson = lesson_service.update_lesson(
            lesson, self.editor, expected_version=1, title="\u0130" * 255
        )
        tag.refresh_from_db()
        self.assertLessEqual(len(tag.name), 255)
        self.assertLessEqual(len(tag.normalized_name), 255)
        self.assertEqual(lesson.title, "\u0130" * 255)

    def test_a_member_s_own_tag_freezes_when_the_lesson_goes_to_draft(self):
        # A2: editor2 stays a member; the lesson goes back to draft and is
        # renamed by its creator. editor2 can no longer read it, so their
        # own tag keeps the published title; the creator's follows.
        lesson = self.make(title="Fractions")
        theirs = lesson_tag(self.editor2, self.editor2, lesson)
        mine = lesson_tag(self.editor, self.editor, lesson)
        lesson_service.update_lesson(
            lesson,
            self.editor,
            expected_version=2,
            status=DRAFT,
            title="Secret draft title",
        )
        theirs.refresh_from_db()
        mine.refresh_from_db()
        self.assertEqual(theirs.name, "Fractions")
        self.assertEqual(mine.name, "Secret draft title")
        self.assertTrue(
            DepartmentMembership.objects.filter(
                department=self.dept, teacher=self.editor2
            ).exists()
        )
        listed = APIClient()
        listed.force_authenticate(self.editor2)
        body = data(listed.get(f"{API}tags?tag_type=LESSON"))
        rows = body["results"] if isinstance(body, dict) else body
        self.assertEqual([row["name"] for row in rows], ["Fractions"])

    def test_a_restore_syncs_the_title_too(self):
        lesson = self.own(self.editor, "First")
        tag = lesson_tag(self.editor, self.editor, lesson)
        lesson = lesson_service.update_lesson(
            lesson, self.editor, expected_version=1, title="Second"
        )
        lesson_service.restore_lesson(lesson, self.editor, 1, expected_version=2)
        tag.refresh_from_db()
        self.assertEqual(tag.name, "First")


# --- deleting a lesson that is a tag ------------------------------------------------


@all_on
class DeleteTests(_World):
    def fresh(self, lesson):
        return models.Lesson.objects.get(pk=lesson.pk)

    def test_an_unused_lesson_tag_goes_with_its_lesson(self):
        lesson = self.own(self.editor)
        tag = lesson_tag(self.editor, self.editor, lesson)
        lesson_service.delete_lesson(self.fresh(lesson), self.editor)
        self.assertFalse(Tag.objects.filter(pk=tag.pk).exists())
        self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())

    def test_in_use_is_refused_with_the_count_then_confirmed(self):  # W1
        lesson = self.make()
        mine = lesson_tag(self.editor, self.editor, lesson)
        theirs = lesson_tag(self.editor2, self.editor2, lesson)
        self.attach(self.a1, self.editor, mine)
        self.attach(self.a2, self.editor, mine)
        self.attach(self.b1, self.editor2, theirs)
        with self.assertRaises(CodedError) as caught:
            lesson_service.delete_lesson(self.fresh(lesson), self.editor)
        self.assertEqual(caught.exception.reason_code, "LESSON_IN_USE")
        self.assertEqual(caught.exception.params, {"affected_count": 3})
        self.assertTrue(models.Lesson.objects.filter(pk=lesson.pk).exists())
        with self.assertRaises(CodedError) as caught:
            lesson_service.delete_lesson(
                self.fresh(lesson), self.editor, expected_tag_count=2
            )
        self.assertEqual(caught.exception.reason_code, "TAG_CHANGED_SINCE_CHECK")
        lesson_service.delete_lesson(
            self.fresh(lesson), self.editor, expected_tag_count=3
        )
        self.assertFalse(Tag.objects.filter(lesson_id=lesson.pk).exists())
        self.assertEqual(
            {a.pk for a in (self.a1, self.a2, self.b1)},
            set(
                self.a1.__class__.objects.filter(
                    pk__in=[self.a1.pk, self.a2.pk, self.b1.pk]
                ).values_list("pk", flat=True)
            ),
        )
        event = AuditEvent.objects.get(
            action=AuditAction.LESSON_DELETE, target_id=str(lesson.pk)
        )
        self.assertEqual(event.metadata["tag_links_removed"], 3)

    def test_the_wording_is_w1(self):
        spec = REASON_CODES[ReasonCode("LESSON_IN_USE")]
        self.assertEqual(
            spec.message, "This lesson is the Lesson tag on {affected_count} items."
        )
        self.assertEqual(
            spec.remediation,
            "Delete it anyway to remove that tag from them. The items are kept.",
        )
        self.assertEqual((spec.http_status, spec.retryable), (409, True))

    def test_the_admin_sees_the_same_count(self):
        lesson = self.make()
        self.attach(
            self.b1, self.editor2, lesson_tag(self.editor2, self.editor2, lesson)
        )
        with self.assertRaises(CodedError) as caught:
            lesson_service.delete_lesson(self.fresh(lesson), self.admin)
        self.assertEqual(caught.exception.params, {"affected_count": 1})
        lesson_service.delete_lesson(
            self.fresh(lesson), self.admin, expected_tag_count=1
        )
        self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())

    def test_a_department_delete_removes_the_lesson_tags_of_every_scope(self):
        lesson = self.make()
        self.attach(
            self.b1, self.editor2, lesson_tag(self.editor2, self.editor2, lesson)
        )
        entry = self.entry_with(lesson_tag(self.dept, self.editor, lesson))
        department_service.delete_department(self.admin, self.dept, content="delete")
        self.assertFalse(Tag.objects.filter(tag_type=LESSON).exists())
        self.assertTrue(self.b1.__class__.objects.filter(pk=self.b1.pk).exists())
        self.assertFalse(
            library_service.LibraryEntry.objects.filter(pk=entry.pk).exists()
        )
        event = AuditEvent.objects.get(action=AuditAction.DEPARTMENT_DELETE)
        self.assertEqual(event.metadata["tag_links_removed"], 2)

    def test_the_school_hard_delete_removes_them_too(self):
        lesson = self.make()
        self.attach(
            self.b1, self.editor2, lesson_tag(self.editor2, self.editor2, lesson)
        )
        department_service.delete_school_content(self.school.pk)
        self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())
        self.assertFalse(Tag.objects.filter(tag_type=LESSON).exists())

    def test_a_bare_delete_is_restricted(self):  # RESTRICT, not CASCADE
        lesson = self.own(self.editor)
        lesson_tag(self.editor, self.editor, lesson)
        from django.db.models import RestrictedError

        with self.assertRaises(RestrictedError), transaction.atomic():
            models.Lesson.objects.filter(pk=lesson.pk).delete()

    def test_a_teacher_account_delete_takes_their_lessons_and_tags(self):
        lesson = self.own(self.editor)
        self.attach(self.a1, self.editor, lesson_tag(self.editor, self.editor, lesson))
        published = self.make()
        lesson_tag(self.editor2, self.editor2, published)
        self.editor.delete()
        self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())
        self.assertFalse(Tag.objects.filter(lesson_id=lesson.pk).exists())
        self.assertTrue(models.Lesson.objects.filter(pk=published.pk).exists())
        self.assertTrue(Tag.objects.filter(teacher=self.editor2).exists())


@all_on
class ReassignTests(_World):
    def test_each_tag_stays_on_its_own_lesson_when_titles_clash(self):
        ours = self.make(title="Fractions")
        theirs = self.make(
            owner=self.other_dept, actor=self.outsider, title="Fractions"
        )
        ours_tag = lesson_tag(self.dept, self.editor, ours)
        theirs_tag = lesson_tag(self.other_dept, self.outsider, theirs)
        ours_entry = self.entry_with(ours_tag)
        department_service.delete_department(
            self.admin, self.dept, content="reassign", target_id=self.other_dept.pk
        )
        ours_tag.refresh_from_db()
        self.assertEqual(
            (ours_tag.department_id, ours_tag.lesson_id), (self.other_dept.pk, ours.pk)
        )
        self.assertTrue(Tag.objects.filter(pk=theirs_tag.pk, lesson=theirs).exists())
        ours_entry.refresh_from_db()
        self.assertEqual([t.lesson_id for t in ours_entry.tags()], [ours.pk])


# --- copies ---------------------------------------------------------------------


@all_on
class CopyTests(_World):
    def test_a_copy_between_own_courses_keeps_the_tag(self):
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor))
        self.attach(self.a1, self.editor, tag)
        other = self.w.course(self.editor, "Chemistry")
        new = copying.copy_assignment(self.a1, other, actor=self.editor)
        self.assertTrue(AssignmentTag.objects.filter(assignment=new, tag=tag).exists())
        self.assertEqual(new.lesson_tags_dropped, 0)

    def test_a_library_add_resolves_by_lesson_or_drops(self):  # plant 2
        published = self.make(title="Fractions")
        private = self.own(self.editor, "Fractions")  # the same title
        draft = self.make(actor=self.editor2, publish=False, title="Fractions")
        tags = [
            lesson_tag(self.editor, self.editor, published),
            lesson_tag(self.editor, self.editor, private),
        ]
        self.attach(self.a1, self.editor, *tags)
        # editor2's tag on their own draft, on their own assignment.
        self.attach(
            self.b1, self.editor2, lesson_tag(self.editor2, self.editor2, draft)
        )
        results = library_service.copy_in(self.editor, self.dept, [self.a1.pk])
        self.assertEqual(results[0]["lesson_tags_dropped"], 1)
        entry = library_service.LibraryEntry.objects.get(pk=results[0]["entry_id"])
        self.assertEqual(
            [(t.owner_type, t.department_id, t.lesson_id) for t in entry.tags()],
            [("DEPARTMENT", self.dept.pk, published.pk)],
        )
        results = library_service.copy_in(self.editor2, self.dept, [self.b1.pk])
        self.assertEqual(results[0]["lesson_tags_dropped"], 1)
        entry = library_service.LibraryEntry.objects.get(pk=results[0]["entry_id"])
        self.assertEqual(list(entry.tags()), [])
        # Never a department tag on a private lesson or another member's draft.
        self.assertFalse(
            Tag.objects.filter(
                owner_type=OwnerType.DEPARTMENT, lesson__in=[private, draft]
            ).exists()
        )
        event = AuditEvent.objects.filter(action=AuditAction.LIBRARY_ADD).latest(
            "occurred_at"
        )
        self.assertEqual(event.metadata["lesson_tags_dropped"], 1)

    def test_a_copy_out_resolves_to_the_teachers_own_tag(self):
        published = self.make(title="Fractions")
        entry = self.entry_with(lesson_tag(self.dept, self.editor, published))
        results = library_service.copy_out(self.editor2, [entry.pk], self.course2.pk)
        self.assertEqual(results[0]["lesson_tags_dropped"], 0)
        new = self.b1.__class__.objects.get(pk=results[0]["assignment_id"])
        tag = Tag.objects.get(assignment_links__assignment=new)
        self.assertEqual(
            (tag.owner_type, tag.teacher_id, tag.lesson_id),
            ("TEACHER", self.editor2.pk, published.pk),
        )

    def test_a_copy_out_drops_a_tag_whose_lesson_went_back_to_draft(self):
        published = self.make(title="Fractions")
        entry = self.entry_with(lesson_tag(self.dept, self.editor, published))
        lesson_service.update_lesson(
            published, self.editor, expected_version=2, status=DRAFT
        )
        results = library_service.copy_out(self.editor2, [entry.pk], self.course2.pk)
        self.assertEqual(results[0]["lesson_tags_dropped"], 1)
        self.assertFalse(Tag.objects.filter(teacher=self.editor2).exists())

    def test_bulk_copy_reports_the_count(self):
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor))
        self.attach(self.a1, self.editor, tag)
        other = self.w.course(self.editor, "Chemistry")
        results = copying.bulk_copy([self.a1.pk], other.pk, actor=self.editor)
        self.assertEqual(results[0]["lesson_tags_dropped"], 0)


# --- the department read rule (tags_of) ------------------------------------------


@all_on
class ReadRuleApiTests(_World):
    """A department LESSON tag whose lesson went back to draft: the
    lesson's creator sees it; another member and the admin get the house
    404 on every route (recheck point 1)."""

    def setUp(self):
        super().setUp()
        self.lesson = self.make(title="Fractions")
        self.tag = lesson_tag(self.dept, self.editor, self.lesson)
        self.unit, _ = services.get_or_create_department_tag(
            self.editor, self.dept, TagType.UNIT, "Units"
        )
        self.lesson = lesson_service.update_lesson(
            self.lesson, self.editor, expected_version=2, status=DRAFT
        )

    def api(self, user):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def base(self, user):
        if user == self.admin:
            return f"{API}school-admin/departments/{self.dept.pk}/tags"
        return f"{API}departments/{self.dept.pk}/tags"

    def listed(self, user):
        response = self.api(user).get(self.base(user))
        self.assertEqual(response.status_code, 200, response.content)
        body = data(response)
        rows = body["results"] if isinstance(body, dict) else body
        return {row["id"] for row in rows}

    def test_the_list(self):
        self.assertIn(str(self.tag.pk), self.listed(self.editor))
        for user in (self.editor2, self.admin):
            with self.subTest(user=user.user_type):
                self.assertEqual(self.listed(user), {str(self.unit.pk)})

    def test_every_by_id_route_is_the_house_404(self):
        tag = self.tag.pk
        routes = (
            ("patch", f"/{tag}", {"name": "X"}),
            ("delete", f"/{tag}?expected_count=0", None),
            ("get", f"/{tag}/impact", None),
            (
                "post",
                f"/{tag}/merge",
                {"into_tag_id": str(self.unit.pk), "expected_count": 0},
            ),
            (
                "post",
                f"/{self.unit.pk}/merge",
                {"into_tag_id": str(tag), "expected_count": 0},
            ),
        )
        for user in (self.editor2, self.admin):
            for method, path, body in routes:
                with self.subTest(user=user.user_type, method=method, path=path):
                    # Each route in its own rolled-back savepoint: a route
                    # that wrongly succeeds (a delete, a merge) cannot make
                    # the later ones 404 for the wrong reason.
                    with transaction.atomic():
                        client = self.api(user)
                        url = self.base(user) + path
                        if body is None:
                            response = getattr(client, method)(url)
                        else:
                            response = getattr(client, method)(url, body, format="json")
                        transaction.set_rollback(True)
                    self.assertEqual(response.status_code, 404, response.content)
        self.assertTrue(Tag.objects.filter(pk=tag).exists())

    def test_post_never_returns_a_hidden_tag(self):
        # The lesson is a draft now, so the department scope rule (a
        # published lesson of the department only) refuses it before the
        # get-or-create could find the hidden tag: the reply is never it.
        for user in (self.editor2, self.admin):
            with self.subTest(user=user.user_type):
                response = self.api(user).post(
                    self.base(user),
                    {"tag_type": LESSON, "lesson_id": str(self.lesson.pk)},
                    format="json",
                )
                self.assertEqual(response.status_code, 404, response.content)

    def test_the_creator_still_reaches_it(self):
        response = self.api(self.editor).get(
            f"{self.base(self.editor)}/{self.tag.pk}/impact"
        )
        self.assertEqual(response.status_code, 200, response.content)

    def library(self, user):
        if user == self.admin:
            return f"{API}school-admin/departments/{self.dept.pk}/library"
        return f"{API}departments/{self.dept.pk}/library"

    def test_a_library_entry_hides_it_from_others(self):
        entry = self.entry_with(self.tag, self.unit)
        for user, seen in (
            (self.editor, True),
            (self.editor2, False),
            (self.admin, False),
        ):
            with self.subTest(user=user.email):
                detail = self.api(user).get(f"{self.library(user)}/{entry.pk}")
                self.assertEqual(detail.status_code, 200, detail.content)
                ids = {t["id"] for t in data(detail)["tags"]}
                self.assertEqual(str(self.tag.pk) in ids, seen)
                self.assertIn(str(self.unit.pk), ids)
                listed = self.api(user).get(self.library(user))
                self.assertEqual(listed.status_code, 200, listed.content)
                body = data(listed)
                rows = body["results"] if isinstance(body, dict) else body
                ids = {t["id"] for row in rows for t in row["tags"]}
                self.assertEqual(str(self.tag.pk) in ids, seen)
                # The tag filter never reveals a hidden tag through its count.
                filtered = self.api(user).get(
                    self.library(user), {"tag_ids": [str(self.tag.pk)]}
                )
                self.assertEqual(filtered.status_code, 200, filtered.content)
                body = data(filtered)
                rows = body["results"] if isinstance(body, dict) else body
                self.assertEqual(len(rows), 1 if seen else 0)


# --- the routes -----------------------------------------------------------------


@all_on
class ApiTests(_World):
    def api(self, user):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def test_create_and_list_a_teachers_lesson_tag(self):
        lesson = self.own(self.editor, "Equivalent fractions")
        client = self.api(self.editor)
        response = client.post(
            f"{API}tags",
            {"tag_type": LESSON, "lesson_id": str(lesson.pk)},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = data(response)
        self.assertEqual(
            (body["tag_type"], body["name"], body["lesson_id"]),
            (LESSON, "Equivalent fractions", str(lesson.pk)),
        )
        again = client.post(
            f"{API}tags",
            {"tag_type": LESSON, "lesson_id": str(lesson.pk)},
            format="json",
        )
        self.assertEqual(again.status_code, 200)
        listed = data(client.get(f"{API}tags?tag_type=LESSON&q=equiv"))
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual([row["lesson_id"] for row in rows], [str(lesson.pk)])
        units = data(client.get(f"{API}tags?tag_type=UNIT"))
        rows = units["results"] if isinstance(units, dict) else units
        self.assertEqual(rows, [])

    def test_create_needs_a_lesson_it_can_read(self):
        client = self.api(self.editor2)
        missing = client.post(f"{API}tags", {"tag_type": LESSON}, format="json")
        self.assertEqual(missing.status_code, 400, missing.content)
        private = self.own(self.editor)
        response = client.post(
            f"{API}tags",
            {"tag_type": LESSON, "lesson_id": str(private.pk)},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_a_department_lesson_tag_on_both_sides(self):
        lesson = self.make()
        for user, base in (
            (self.editor, f"{API}departments/{self.dept.pk}/tags"),
            (self.admin, f"{API}school-admin/departments/{self.dept.pk}/tags"),
        ):
            with self.subTest(user=user.user_type):
                response = self.api(user).post(
                    base,
                    {"tag_type": LESSON, "lesson_id": str(lesson.pk)},
                    format="json",
                )
                self.assertIn(response.status_code, (200, 201), response.content)
                self.assertEqual(data(response)["lesson_id"], str(lesson.pk))
        self.assertEqual(Tag.objects.filter(department=self.dept).count(), 1)

    def test_rename_is_refused_with_its_code(self):
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor))
        response = self.api(self.editor).patch(
            f"{API}tags/{tag.pk}", {"name": "Other"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            envelope(response)["reason_code"], "LESSON_TAG_RENAME_NOT_ALLOWED"
        )

    def test_the_department_side_refuses_a_rename_too(self):
        tag = lesson_tag(self.dept, self.editor, self.make())
        response = self.api(self.editor).patch(
            f"{API}departments/{self.dept.pk}/tags/{tag.pk}",
            {"name": "Other"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(
            envelope(response)["reason_code"], "LESSON_TAG_RENAME_NOT_ALLOWED"
        )

    def test_students_never_see_lesson_tags(self):
        w = World().build()
        lesson = self.own(w.teacher)
        services.set_assignment_tags(
            w.a1, [lesson_tag(w.teacher, w.teacher, lesson).pk], teacher=w.teacher
        )
        student = self.api(w.student)
        detail = student.get(f"{API}assignments/{w.a1.pk}")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertNotIn("tags", data(detail))
        for row in data(student.get(f"{API}assignments"))["results"]:
            self.assertNotIn("tags", row)
        self.assertEqual(student.get(f"{API}tags?tag_type=LESSON").status_code, 403)
        self.assertNotIn(str(lesson.pk), detail.content.decode())

    def test_put_assignment_tags_takes_a_lesson_tag(self):
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor))
        response = self.api(self.editor).put(
            f"{API}assignments/{self.a1.pk}/tags",
            {"tag_ids": [str(tag.pk)]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(data(response)["tags"][0]["lesson_id"], str(tag.lesson_id))

    def test_the_lesson_delete_routes_count_then_confirm(self):
        lesson = self.make()
        self.attach(
            self.b1, self.editor2, lesson_tag(self.editor2, self.editor2, lesson)
        )
        for user, url in (
            (self.editor, f"{API}lessons/{lesson.pk}"),
            (
                self.admin,
                f"{API}school-admin/departments/{self.dept.pk}/lessons/{lesson.pk}",
            ),
        ):
            with self.subTest(user=user.user_type):
                response = self.api(user).delete(url)
                self.assertEqual(response.status_code, 409, response.content)
                body = envelope(response)
                self.assertEqual(body["reason_code"], "LESSON_IN_USE")
                self.assertEqual(body["params"], {"affected_count": 1})
                self.assertEqual(
                    body["error"], "This lesson is the Lesson tag on 1 items."
                )
        response = self.api(self.admin).delete(
            f"{API}school-admin/departments/{self.dept.pk}/lessons/{lesson.pk}"
            "?expected_tag_count=1"
        )
        self.assertEqual(response.status_code, 204, response.content)

    def test_a_bad_expected_tag_count_is_a_field_error(self):
        lesson = self.own(self.editor)
        response = self.api(self.editor).delete(
            f"{API}lessons/{lesson.pk}?expected_tag_count=-1"
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(models.Lesson.objects.filter(pk=lesson.pk).exists())

    def test_copy_replies_carry_the_dropped_count(self):
        tag = lesson_tag(self.editor, self.editor, self.own(self.editor))
        self.attach(self.a1, self.editor, tag)
        other = self.w.course(self.editor, "Chemistry")
        with override_settings(ASSIGNMENT_COPY_ENABLED=True):
            response = self.api(self.editor).post(
                f"{API}assignments/{self.a1.pk}/copy",
                {"course_id": str(other.pk)},
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(data(response)["lesson_tags_dropped"], 0)
        response = self.api(self.editor).post(
            f"{API}departments/{self.dept.pk}/library/copy-in",
            {"assignment_ids": [str(self.a1.pk)]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(data(response)["results"][0]["lesson_tags_dropped"], 1)


# --- plant 1: an attach racing the lesson delete ------------------------------------


@all_on
class DeleteAttachRaceTest(TransactionTestCase):
    """Never a link to a deleted LESSON tag: either the delete wins (the
    attach answers "not found") or the attach wins (the delete's count no
    longer matches: TAG_CHANGED_SINCE_CHECK). Real threads, 60 rounds."""

    ROUNDS = 60

    def test_never_a_link_to_a_deleted_lesson_tag(self):
        w = World().build()
        outcomes = {"delete_won": 0, "attach_won": 0}
        for round_number in range(self.ROUNDS):
            AssignmentTag.objects.all().delete()
            Tag.objects.all().delete()
            models.Lesson.objects.all().delete()
            lesson = lesson_service.create_lesson(
                w.teacher,
                title="Cells",
                content=doc(),
                source=models.LessonSource.UPLOAD,
            )
            tag = lesson_tag(w.teacher, w.teacher, lesson)

            def worker(i, tag=tag, lesson=lesson):
                if i == 0:
                    return lesson_service.delete_lesson(
                        models.Lesson.objects.get(pk=lesson.pk),
                        w.teacher,
                        expected_tag_count=0,
                    )
                return services.set_assignment_tags(w.a1, [tag.pk], teacher=w.teacher)

            results, errors = run_concurrently(worker, 2, test=self)
            unexpected = [e for e in errors if not isinstance(e, (Http404, CodedError))]
            self.assertEqual(unexpected, [], f"round {round_number}")
            for error in errors:
                if isinstance(error, CodedError):
                    self.assertEqual(error.reason_code, "TAG_CHANGED_SINCE_CHECK")
            self.assertEqual(len(errors), 1, f"round {round_number}: {errors}")
            links = AssignmentTag.objects.filter(tag_id=tag.pk).count()
            if Tag.objects.filter(pk=tag.pk).exists():
                outcomes["attach_won"] += 1
                self.assertEqual(links, 1, f"round {round_number}")
                self.assertTrue(models.Lesson.objects.filter(pk=lesson.pk).exists())
            else:
                outcomes["delete_won"] += 1
                self.assertEqual(links, 0, f"round {round_number}")
                self.assertFalse(models.Lesson.objects.filter(pk=lesson.pk).exists())
        print(f"\nC3_RACE lesson_delete_attach {outcomes}")
        # Both orderings must have been seen, or the race was not exercised.
        self.assertGreater(outcomes["delete_won"], 0, outcomes)
        self.assertGreater(outcomes["attach_won"], 0, outcomes)
