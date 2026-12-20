"""D/F2 Phase 2/3 matrix (STEP0_PLAN §9 P0 list, §13): the rows S6 and S7
tests did not already cover, against the API and the services.

Rows already covered elsewhere, by test: 3-5 at the access layer and on the
lists (lessons.tests_s6_department ReadTests/ApiTests), 9 restricted writes
(S6 EditTests, library CopyIn/Edit/DeleteTests), 14 library copy-out
(library CopyOutTests), 19 (library AdminAuthoringTests, admin copy-out 403),
20 (S6 RegistryTests, library RegistryTests), 26 (library CopyInTests), 27
for lessons and library saves, 28 for lessons (S6). Row 12 (search) is S3's.
Row 21 and the canaries live in departments.tests_differential.
"""

import importlib
import threading
import uuid
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from assignments.models import Assignment
from audit.models import AuditEvent
from billing.license_service import LicenseSubscriptionService
from classrooms.tests_e2_fixtures import make_assignment, make_course
from departments import service as department_service
from departments.tests_differential import normalize
from departments.tests_factories import (
    add_member,
    make_department,
    make_licensed_teacher,
    make_school_with_license,
)
from lessons.tests_s6_department import _DeptWorld
from library.testing import make_entry
from library.tests_library import _Library
from tags._c1_test_fixtures import World
from tags.models import AssignmentTag, TagType
from tags.services import get_or_create_tag

s6 = importlib.import_module("lessons.tests_s6_department")
lt = importlib.import_module("library.tests_library")
lessons_service = importlib.import_module("lessons.service")
library_service = importlib.import_module("library.service")
library_access = importlib.import_module("library.access")
dept_access = importlib.import_module("departments.access")
library_models = importlib.import_module("library.models")
Http404 = lessons_service.Http404


def same_body(case, response, missing):
    """`response` is the house 404 and reads exactly like `missing`, the
    answer for an id that does not exist (existence is not disclosed)."""
    case.assertEqual(response.status_code, 404, response.content[:300])
    case.assertEqual(
        (response.status_code, normalize(response.content.decode())),
        (missing.status_code, normalize(missing.content.decode())),
    )


def lesson_url(name, pk):
    """`name` may end in a query string."""
    name, mark, query = name.partition("?")
    return reverse(name, kwargs={"pk": pk}) + mark + query


LESSON_DOWNLOADS = ("lesson-download?file_type=pdf", "lesson-download?file_type=docx")
LESSON_READS = ("lesson-detail", *LESSON_DOWNLOADS)


# --- lessons ---------------------------------------------------------------------


@s6.all_on
class LessonRowsTests(_DeptWorld):
    def personal(self, owner):
        return lessons_service.create_lesson(
            owner, title="Private plan", content=s6.doc(), source="UPLOAD"
        )

    def assert_every_route_hides(self, user, lesson):
        api = s6.client(user)
        ghost = uuid.uuid4()
        for name in LESSON_READS:
            with self.subTest(user=user.pk, route=name):
                same_body(
                    self,
                    api.get(lesson_url(name, lesson.pk)),
                    api.get(lesson_url(name, ghost)),
                )
        url, missing = lesson_url("lesson-detail", lesson.pk), lesson_url(
            "lesson-detail", ghost
        )
        patch = {"title": "X"}
        same_body(
            self,
            api.patch(url, patch, format="json", HTTP_IF_MATCH='"1"'),
            api.patch(missing, patch, format="json", HTTP_IF_MATCH='"1"'),
        )
        same_body(self, api.delete(url), api.delete(missing))
        same_body(
            self,
            api.post(lesson_url("lesson-copy", lesson.pk), {}, format="json"),
            api.post(lesson_url("lesson-copy", ghost), {}, format="json"),
        )

    def test_a_colleagues_personal_lesson_is_the_house_404(self):  # row 2
        own = self.personal(self.editor2)
        for colleague in (self.editor, self.reader):
            self.assert_every_route_hides(colleague, own)
        own.refresh_from_db()
        self.assertEqual((own.title, own.version), ("Private plan", 1))

    def test_strangers_get_the_missing_body_on_every_lesson_route(self):  # 3-5
        lesson = self.make()
        for label, user in self.strangers().items():
            if user.user_type == "SCHOOL_ADMIN":
                continue
            with self.subTest(user=label):
                self.assert_every_route_hides(user, lesson)
        api = s6.client(self.far_admin)
        same_body(
            self,
            api.get(s6.admin_detail(self.dept, lesson)),
            api.get(
                reverse(
                    "admin-department-lesson-detail",
                    kwargs={"department_id": self.dept.pk, "pk": uuid.uuid4()},
                )
            ),
        )

    def test_the_school_admin_cannot_reach_a_teachers_personal_lesson(self):  # 6
        own = self.personal(self.editor)
        api = s6.client(self.admin)
        url = s6.admin_detail(self.dept, own)
        missing = reverse(
            "admin-department-lesson-detail",
            kwargs={"department_id": self.dept.pk, "pk": uuid.uuid4()},
        )
        same_body(self, api.get(url), api.get(missing))
        same_body(
            self,
            api.patch(url, {"title": "X"}, format="json", HTTP_IF_MATCH='"1"'),
            api.patch(missing, {"title": "X"}, format="json", HTTP_IF_MATCH='"1"'),
        )
        same_body(self, api.delete(url), api.delete(missing))
        # The teacher routes refuse the admin by role, the same for any id.
        for name in LESSON_READS:
            with self.subTest(route=name):
                got = api.get(lesson_url(name, own.pk))
                ghost = api.get(lesson_url(name, uuid.uuid4()))
                self.assertGreaterEqual(got.status_code, 400)
                self.assertEqual(
                    (got.status_code, normalize(got.content.decode())),
                    (ghost.status_code, normalize(ghost.content.decode())),
                )
        own.refresh_from_db()
        self.assertEqual(own.version, 1)

    def test_a_non_member_write_is_404_where_a_restricted_one_is_403(self):  # 9
        lesson = self.make()
        url = lesson_url("lesson-detail", lesson.pk)
        restricted = s6.client(self.reader).patch(
            url, {"title": "X"}, format="json", HTTP_IF_MATCH='"2"'
        )
        self.assertEqual(restricted.status_code, 403)
        for verb in ("patch", "delete"):
            with self.subTest(verb=verb):
                api = s6.client(self.outsider)
                kwargs = (
                    {"data": {"title": "X"}, "format": "json", "HTTP_IF_MATCH": '"2"'}
                    if verb == "patch"
                    else {}
                )
                s6.assert_not_found(self, getattr(api, verb)(url, **kwargs))
        lesson.refresh_from_db()
        self.assertEqual((lesson.title, lesson.version), ("Fractions", 2))

    def test_removed_then_readded_gets_no_department_lesson_back(self):  # row 11
        lesson = self.make()
        lesson = lessons_service.update_lesson(
            lesson, self.editor2, expected_version=2, title="Halves"
        )
        name = lesson.last_edited_by_name
        LicenseSubscriptionService.remove_teacher_from_license(
            self.license, self.editor2
        )
        self.editor2.refresh_from_db()
        self.editor2.school = self.school
        self.editor2.save()
        LicenseSubscriptionService._enroll_teacher_internal(self.license, self.editor2)
        api = s6.client(self.editor2)
        s6.assert_not_found(self, api.get(lesson_url("lesson-detail", lesson.pk)))
        s6.assert_not_found(self, api.get(s6.member_list(self.dept)))
        lesson.refresh_from_db()
        self.assertEqual(lesson.last_edited_by_name, name)  # text only

    def test_copy_out_after_the_membership_ended_is_404(self):  # row 14
        lesson = self.make()
        self.dept.memberships.filter(teacher=self.reader).delete()
        before = s6.models.Lesson.objects.count()
        s6.assert_not_found(
            self,
            s6.client(self.reader).post(
                lesson_url("lesson-copy", lesson.pk), {}, format="json"
            ),
        )
        self.assertEqual(s6.models.Lesson.objects.count(), before)

    def test_a_former_member_cannot_read_the_version_history(self):  # row 31
        lesson = self.make()
        api = s6.client(self.reader)
        urls = (
            reverse("lesson-version-list", kwargs={"pk": lesson.pk}),
            reverse("lesson-version-detail", kwargs={"pk": lesson.pk, "number": 1}),
        )
        for url in urls:
            self.assertEqual(api.get(url).status_code, 200, url)
        self.dept.memberships.filter(teacher=self.reader).delete()
        missing = uuid.uuid4()
        for url, missing_url in zip(
            urls,
            (
                reverse("lesson-version-list", kwargs={"pk": missing}),
                reverse("lesson-version-detail", kwargs={"pk": missing, "number": 1}),
            ),
            strict=True,
        ):
            with self.subTest(url=url):
                same_body(self, api.get(url), api.get(missing_url))


# --- rows 5, 7 and 8 over every D/F2 route ------------------------------------

#: Route name prefixes of every lesson, department-lesson, version and
#: library route (the D0 route walk, departments.tests_matrix_fixture).
SWEPT = (
    "lesson",
    "department-lesson",
    "admin-department-lesson",
    "department-library",
    "admin-department-library",
    "library-",
)
#: An individual teacher's own lessons: lists answer 200 and empty (BE-G-07).
OWN_LISTS = {"lesson-list", "lesson-search"}
#: Left out of row 7, each with its reason.
ROW7_EXCLUDED = {"lesson-upload": "makes the teacher's own lesson, no department"}
#: S4's teacher routes check the form first: row 7 sends a valid one that
#: names the department's lesson (both) or the department (the start).
GENERATE_FORM = {"topic": "Fractions", "grade_level": "5"}
VERBS = ("get", "post", "put", "patch", "delete")


def swept_routes():
    """[(name, kwarg names, methods)] for every D/F2 route."""
    import re

    from django.urls import get_resolver

    from departments.tests_matrix_fixture import _walk

    found = {}
    for route_path, name, callback in _walk(get_resolver().url_patterns):
        if not name or not name.startswith(SWEPT) or "format" in route_path:
            continue
        actions = getattr(callback, "actions", None)
        if actions:
            methods = tuple(v for v in VERBS if v in actions)
        else:
            view = getattr(callback, "view_class", None) or callback.cls
            allowed = getattr(view, "http_method_names", VERBS)
            methods = tuple(v for v in VERBS if v in allowed and hasattr(view, v))
        kwargs = tuple(sorted(re.findall(r"<(?:\w+:)?(\w+)>", route_path)))
        found.setdefault(name, (kwargs, set()))[1].update(methods)
    return sorted((n, k, tuple(sorted(m))) for n, (k, m) in found.items())


@s6.all_on
class RouteSweepTests(_DeptWorld):
    def setUp(self):
        super().setUp()
        self.lesson = self.make()
        self.entry = make_entry(self.dept, self.editor, raw_input="Q1")
        self.kwargs = {
            "pk": self.lesson.pk,
            "department_id": self.dept.pk,
            "number": 1,
            "entry_id": self.entry.pk,
        }

    def call(self, user, name, kwarg_names, verb, body=None):
        url = reverse(name, kwargs={k: self.kwargs[k] for k in kwarg_names})
        api = s6.client(user)
        if name == "lesson-download":  # both file types answer alike
            pdf, docx = (
                api.get(f"{url}?file_type={file_type}") for file_type in ("pdf", "docx")
            )
            self.assertEqual(pdf.status_code, docx.status_code)
            return docx
        if verb == "get":
            return api.get(url)
        return getattr(api, verb)(
            url, body if body is not None else {}, format="json", HTTP_IF_MATCH='"2"'
        )

    def test_the_sweep_covers_every_route_kind(self):
        names = {name for name, _k, _m in swept_routes()}
        for expected in (
            "lesson-detail",
            "lesson-download",
            "lesson-version-restore",
            "lesson-generate-estimate",
            "lesson-generate",
            "admin-department-lesson-generate",
            "department-lesson-list",
            "admin-department-lesson-version-detail",
            "department-library-copy-in",
            "admin-department-library-detail",
            "library-copy-out",
        ):
            self.assertIn(expected, names)

    def test_an_individual_teacher_gets_404_or_an_empty_list(self):  # row 7
        own_course = make_course(self.individual)
        for name, kwarg_names, methods in swept_routes():
            if name in ROW7_EXCLUDED:
                continue
            for verb in methods:
                with self.subTest(route=name, verb=verb):
                    if name == "library-copy-out":
                        response = self.call(
                            self.individual,
                            name,
                            kwarg_names,
                            verb,
                            {
                                "entry_ids": [str(self.entry.pk)],
                                "course_id": str(own_course.pk),
                            },
                        )
                        self.assertEqual(response.status_code, 200)
                        payload = s6.data(response)
                        self.assertEqual(payload["succeeded_count"], 0)
                        self.assertFalse(payload["results"][0]["ok"])
                        continue
                    if name in ("lesson-generate", "lesson-generate-estimate"):
                        targets = [
                            {"reference_lesson_id": str(self.lesson.pk)},
                            {"department_id": str(self.dept.pk)},
                        ]
                        for target in targets:
                            ghost = {key: str(uuid.uuid4()) for key in target}
                            real, missing = (
                                self.call(
                                    self.individual,
                                    name,
                                    kwarg_names,
                                    verb,
                                    {**GENERATE_FORM, **ids},
                                )
                                for ids in (target, ghost)
                            )
                            same_body(self, real, missing)
                        continue
                    response = self.call(self.individual, name, kwarg_names, verb)
                    if name in OWN_LISTS:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(s6.rows_of(response), [])
                    elif name.startswith("admin-"):
                        # The school admin prefix refuses every teacher by
                        # role before any lookup (row 8's rule), for any id.
                        self.assertEqual(response.status_code, 403)
                    else:
                        self.assertEqual(
                            response.status_code, 404, response.content[:200]
                        )
        self.lesson.refresh_from_db()
        self.entry.refresh_from_db()
        self.assertEqual((self.lesson.version, self.entry.version), (2, 1))

    def test_a_student_gets_403_on_every_route(self):  # row 8
        student = World().build().student
        for name, kwarg_names, methods in swept_routes():
            for verb in methods:
                with self.subTest(route=name, verb=verb):
                    response = self.call(student, name, kwarg_names, verb)
                    self.assertEqual(response.status_code, 403, response.content[:200])

    def test_another_schools_admin_gets_the_house_404_on_every_admin_route(self):
        # Row 5: not only the read, every admin route for the lesson.
        api = s6.client(self.far_admin)
        ghost = uuid.uuid4()

        def both(name, verb, **kwargs):
            real = reverse(name, kwargs={"department_id": self.dept.pk, **kwargs})
            fake = reverse(
                name, kwargs={"department_id": self.dept.pk, **kwargs, "pk": ghost}
            )
            extra = {} if verb == "get" else {"HTTP_IF_MATCH": '"2"'}
            send = getattr(api, verb)
            body = {"title": "X"} if verb == "patch" else None
            if verb in ("patch", "post"):
                return send(real, body, format="json", **extra), send(
                    fake, body, format="json", **extra
                )
            return send(real, **extra), send(fake, **extra)

        for name, verb, kwargs in (
            ("admin-department-lesson-detail", "patch", {}),
            ("admin-department-lesson-detail", "delete", {}),
            ("admin-department-lesson-version-list", "get", {}),
            ("admin-department-lesson-version-detail", "get", {"number": 1}),
            ("admin-department-lesson-version-restore", "post", {"number": 1}),
        ):
            with self.subTest(route=name, verb=verb):
                same_body(self, *both(name, verb, pk=self.lesson.pk, **kwargs))
        # S4's admin start has no lesson id: the department is the target.
        with self.subTest(route="admin-department-lesson-generate"):
            same_body(
                self,
                *(
                    api.post(
                        reverse(
                            "admin-department-lesson-generate",
                            kwargs={"department_id": pk},
                        ),
                        GENERATE_FORM,
                        format="json",
                    )
                    for pk in (self.dept.pk, ghost)
                ),
            )
        # PDF and DOCX have no admin route: the teacher routes refuse an
        # admin by role, the same answer for this lesson as for no lesson.
        for name in LESSON_DOWNLOADS:
            with self.subTest(route=name):
                got = api.get(lesson_url(name, self.lesson.pk))
                missing = api.get(lesson_url(name, ghost))
                self.assertIn(got.status_code, (403, 404))
                self.assertEqual(
                    (got.status_code, normalize(got.content.decode())),
                    (missing.status_code, normalize(missing.content.decode())),
                )
        self.lesson.refresh_from_db()
        self.assertEqual((self.lesson.title, self.lesson.version), ("Fractions", 2))


# --- library ---------------------------------------------------------------------


@lt.flags_on
class LibraryRowsTests(_Library):
    def setUp(self):
        super().setUp()
        # A same-school teacher in another department, never in self.dept.
        self.outsider = make_licensed_teacher(self.school, self.license)
        add_member(self.other_dept, self.outsider)

    def test_a_non_member_write_is_404_where_a_restricted_one_is_403(self):  # 9
        entry = self.entry(self.t1)
        api = self.api(self.outsider)
        missing_dept = f"/api/v1/departments/{uuid.uuid4()}/library"
        # Members add by copy-in only (owner 2026-12-18).
        copy_in = {"assignment_ids": [str(self.a1.pk)]}
        same_body(
            self,
            api.post(f"{self.list_url()}/copy-in", copy_in, format="json"),
            api.post(f"{missing_dept}/copy-in", copy_in, format="json"),
        )
        same_body(
            self,
            api.patch(
                self.detail_url(entry),
                {"title": "X"},
                format="json",
                HTTP_IF_MATCH='"1"',
            ),
            api.patch(
                f"{missing_dept}/{entry.pk}",
                {"title": "X"},
                format="json",
                HTTP_IF_MATCH='"1"',
            ),
        )
        same_body(
            self,
            api.delete(self.detail_url(entry)),
            api.delete(f"{missing_dept}/{entry.pk}"),
        )
        restricted = self.api(self.t3).patch(
            self.detail_url(entry), {"title": "X"}, format="json", HTTP_IF_MATCH='"1"'
        )
        self.assertEqual(restricted.status_code, 403)
        entry.refresh_from_db()
        self.assertEqual((entry.title, entry.version), ("Fractions quiz", 1))
        self.assertEqual(library_models.LibraryEntry.objects.count(), 1)

    def test_every_write_takes_the_membership_lock_inside_it(self):  # row 10
        entry = self.entry(self.t1)
        seen = []
        real = dept_access.can_member_edit

        def spy(user, department, surface, lock=False):
            seen.append((surface, lock, connection.in_atomic_block))
            return real(user, department, surface, lock=lock)

        with mock.patch.object(dept_access, "can_member_edit", spy):
            library_service.update_entry(
                entry, self.t2, expected_version=1, fields={"title": "Halves"}
            )
            library_service.copy_in(self.t2, self.dept, [self.a2.pk])
            library_service.delete_entry(entry, self.t1)
        self.assertEqual(seen, [("library", True, True)] * 3)

    def test_a_member_removed_before_the_write_gets_404(self):  # row 10
        entry = self.entry(self.t1)
        self.dept.memberships.filter(teacher__in=[self.t1, self.t2]).delete()
        writes = {
            "save": lambda: library_service.update_entry(
                entry, self.t2, expected_version=1, fields={"title": "Z"}
            ),
            "remove": lambda: library_service.delete_entry(entry, self.t1),
            "copy in": lambda: library_service.copy_in(
                self.t1, self.dept, [self.a1.pk]
            ),
        }
        for label, write in writes.items():
            with self.subTest(write=label), self.assertRaises(Http404):
                write()
        entry.refresh_from_db()
        self.assertEqual((entry.title, entry.version), ("Fractions quiz", 1))
        self.assertEqual(library_models.LibraryEntry.objects.count(), 1)

    def test_removed_then_readded_gets_no_library_back(self):  # row 11
        entry = self.entry(self.t2, self.a2)
        LicenseSubscriptionService.remove_teacher_from_license(self.license, self.t2)
        self.t2.refresh_from_db()
        self.t2.school = self.school
        self.t2.save()
        LicenseSubscriptionService._enroll_teacher_internal(self.license, self.t2)
        api = self.api(self.t2)
        self.assertEqual(api.get(self.list_url()).status_code, 404)
        self.assertEqual(api.get(self.detail_url(entry)).status_code, 404)
        result = lt.body(self.copy_out(self.t2, [entry], self.course2))["results"][0]
        self.assertFalse(result["ok"])
        entry.refresh_from_db()
        self.assertEqual(entry.added_by_name, library_service._name(self.t2))

    @override_settings(TAGS_ENABLED=True)
    def test_tag_rename_by_a_non_member_changes_nothing(self):  # row 13
        tag = self.entry(self.t1).tags().get()
        self.api(self.outsider).patch(
            f"/api/v1/tags/{tag.pk}", {"name": "Leaked"}, format="json"
        )
        tag.refresh_from_db()
        self.assertEqual(tag.name, "Fractions")

    @override_settings(TAGS_ENABLED=True)
    def test_a_department_tag_never_shows_to_a_non_member(self):  # row 13
        entry = self.entry(self.t1)
        tag = entry.tags().get()
        self.assertEqual(tag.department_id, self.dept.pk)
        api = self.api(self.outsider)
        listed = api.get("/api/v1/tags", {"q": tag.name[:4]})
        self.assertEqual(listed.status_code, 200, listed.content[:300])
        self.assertNotIn(str(tag.pk), listed.content.decode())
        self.assertNotIn(tag.name, listed.content.decode())
        renamed = api.patch(f"/api/v1/tags/{tag.pk}", {"name": "X"}, format="json")
        self.assertEqual(renamed.status_code, 404, renamed.content[:300])
        for url in (
            f"/api/v1/tags/{tag.pk}/impact",
            f"/api/v1/departments/{self.dept.pk}/tags",
            f"/api/v1/departments/{self.dept.pk}/tags/{tag.pk}/impact",
            self.list_url(),
            self.detail_url(entry),
        ):
            with self.subTest(url=url):
                response = api.get(url)
                self.assertEqual(response.status_code, 404, response.content[:300])
                self.assertNotIn(tag.name, response.content.decode())

    def test_the_body_cannot_add_to_another_department(self):  # row 27
        # Members add by copy-in only (owner 2026-12-18); the admin's add
        # (authoring on) ignores a department in the body.
        self.dept.library_admin_may_author = True
        self.dept.save(update_fields=["library_admin_may_author"])
        created = self.api(self.admin).post(
            self.admin_list_url(),
            {**self.new_entry_body(), "department_id": str(self.other_dept.pk)},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.content[:300])
        entry = library_models.LibraryEntry.objects.get(pk=lt.body(created)["id"])
        self.assertEqual(entry.department_id, self.dept.pk)
        refused = self.api(self.t1).post(
            f"{self.list_url(self.other_dept)}/copy-in",
            {"assignment_ids": [str(self.a1.pk)]},
            format="json",
        )
        self.assertEqual(refused.status_code, 404)
        self.assertFalse(
            library_models.LibraryEntry.objects.filter(
                department=self.other_dept
            ).exists()
        )

    def test_entries_never_move_to_another_school(self):  # row 28
        entry = self.entry(self.t1)
        far_school, _admin, _license, _staff = make_school_with_license()
        far = make_department(far_school, "Maths")
        with self.assertRaises(lessons_service.CodedError):
            department_service.delete_department(
                self.admin, self.dept, content="reassign", target_id=far.pk
            )
        entry.refresh_from_db()
        self.assertEqual(entry.department_id, self.dept.pk)


class ConcurrentCopyOutTests(TransactionTestCase):  # row 18
    @lt.flags_on
    def test_two_copy_outs_at_once_never_leave_a_half_row(self):
        school, _admin, license_sub, (teacher,) = make_school_with_license(teachers=1)
        dept = make_department(school, "Maths")
        add_member(dept, teacher)
        # Hashed, as every assignment the API creates is (the unique rule).
        source = make_assignment(
            make_course(teacher), "Race quiz", questions=lt.QUESTIONS
        )
        source.raw_input_hash = "r" * 64
        source.save()
        unit = get_or_create_tag(teacher, TagType.UNIT, "Race")[0]
        AssignmentTag.objects.create(assignment=source, tag=unit)
        (row,) = library_service.copy_in(teacher, dept, [source.pk])
        self.assertTrue(row["ok"], row)
        entry = library_models.LibraryEntry.objects.get(pk=row["entry_id"])
        self.assertEqual(entry.tags().get().department_id, dept.pk)
        destination = make_course(teacher, "Destination")
        results, barrier = [], threading.Barrier(2)

        def copy():
            try:
                barrier.wait()
                results.extend(
                    library_service.copy_out(teacher, [row["entry_id"]], destination.pk)
                )
            except Exception as error:  # noqa: BLE001 - shown by the assert
                results.append({"ok": False, "error": repr(error)})
            finally:
                connection.close()

        threads = [threading.Thread(target=copy) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        made = Assignment.objects.filter(course=destination)
        ok = [r for r in results if r.get("ok")]
        self.assertEqual(len(results), 2, results)
        self.assertTrue(all("error" not in r for r in results), results)
        self.assertEqual(len(ok), 2, results)  # documented: two copies
        self.assertEqual(made.count(), len(ok))
        self.assertEqual(len(set(made.values_list("title", flat=True))), len(ok))
        for new in made:
            self.assertTrue(AssignmentTag.objects.filter(assignment=new).exists())
            self.assertTrue(
                AuditEvent.objects.filter(
                    action="LIBRARY_COPY", metadata__assignment_id=str(new.pk)
                ).exists()
            )
