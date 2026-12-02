"""D/F2 C2: department tags (FR-C-02, BE-C-02, A3; plan STEP0 §5).

A department tag belongs to one department. Live members and the school's
admin see it; members with editing on and the admin change it; a member
with editing off reads only (403 DEPARTMENT_EDIT_RESTRICTED, F1's W10 text);
anyone else gets the house 404. Department tags go on department content
only (plan §5.2), never on a teacher's own assignment. `Tag.department` is
PROTECT: the department delete moves or removes the tags explicitly.
"""

import importlib

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase, override_settings
from django.urls import reverse

from audit.enums import AuditAction
from audit.models import AuditEvent
from billing.testing.zero_credit import assert_operation_is_zero_credit
from departments import service as department_service
from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from departments.wording import EDITING_OFF
from tags._c1_test_fixtures import World, client_for, data, envelope
from tags.models import AssignmentTag, LinkSource, OwnerType, Tag, TagType

# Not built yet when the expectations are committed (red first).
services = importlib.import_module("tags.services")

DEPARTMENT = "DEPARTMENT"  # OwnerType.DEPARTMENT (C2)
NOT_FOUND = "We couldn't find that item. It may have been deleted."
both_on = override_settings(TAGS_ENABLED=True, DEPARTMENTS_ENABLED=True)


def dept_url(name, department, tag=None, admin=False):
    prefix = "admin-department-tag" if admin else "department-tag"
    kwargs = {"department_id": str(department.pk)}
    if tag is not None:
        kwargs["tag_id"] = str(tag.pk)
    return reverse(f"{prefix}-{name}", kwargs=kwargs)


class _DeptWorld(TestCase):
    def setUp(self):
        self.school, self.admin, self.license, staff = make_school_with_license(
            teachers=3
        )
        self.editor, self.reader, self.outsider = staff
        self.dept = make_department(self.school, "Maths")
        self.other_dept = make_department(self.school, "Science")
        add_member(self.dept, self.editor)
        add_member(self.other_dept, self.editor)
        add_member(self.dept, self.reader, can_edit=False)
        self.far_school, self.far_admin, _, (self.far_teacher,) = (
            make_school_with_license(teachers=1)
        )
        self.far_dept = make_department(self.far_school, "Maths")
        add_member(self.far_dept, self.far_teacher)

    def dtag(self, name, department=None, tag_type=TagType.UNIT, actor=None):
        tag, _ = services.get_or_create_department_tag(
            actor or self.editor, department or self.dept, tag_type, name
        )
        return tag


class DepartmentTagModelTests(_DeptWorld):
    def test_a_department_tag_has_a_department_and_no_teacher(self):
        tag = self.dtag("Fractions")
        self.assertEqual(tag.owner_type, DEPARTMENT)
        self.assertEqual(tag.department_id, self.dept.pk)
        self.assertIsNone(tag.teacher_id)
        self.assertEqual(tag.created_by_id, self.editor.pk)

    def test_the_owner_check_allows_exactly_one_owner(self):
        bad = (
            {
                "owner_type": DEPARTMENT,
                "department": self.dept,
                "teacher": self.editor,
            },
            {"owner_type": DEPARTMENT},
            {
                "owner_type": OwnerType.TEACHER,
                "teacher": self.editor,
                "department": self.dept,
            },
        )
        for fields in bad:
            with self.subTest(fields=sorted(fields)):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Tag.objects.create(
                        tag_type=TagType.UNIT, name="X", normalized_name="x", **fields
                    )

    def test_the_same_name_reuses_the_department_tag_and_departments_stay_apart(self):
        first = self.dtag("Fractions")
        again, created = services.get_or_create_department_tag(
            self.admin, self.dept, TagType.UNIT, "  fractions "
        )
        self.assertFalse(created)
        self.assertEqual(again.pk, first.pk)
        elsewhere = self.dtag("Fractions", department=self.other_dept)
        own = services.get_or_create_tag(self.editor, TagType.UNIT, "Fractions")[0]
        self.assertEqual(len({first.pk, elsewhere.pk, own.pk}), 3)

    def test_the_department_key_is_unique_in_the_database(self):
        self.dtag("Fractions")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tag.objects.create(
                owner_type=DEPARTMENT,
                **{"department": self.dept},
                tag_type=TagType.UNIT,
                name="Fractions",
                normalized_name="fractions",
            )

    def test_a_raw_department_delete_is_refused_while_it_has_tags(self):
        # PROTECT (plan §5.1): only the department delete service, which
        # moves or removes the tags first, can remove it. A school hard
        # delete with department tags is refused the same way.
        self.dtag("Fractions")
        with self.assertRaises(ProtectedError), transaction.atomic():
            self.dept.delete()
        with self.assertRaises(ProtectedError), transaction.atomic():
            self.school.delete()


class DepartmentTagServiceTests(_DeptWorld):
    def test_rename_into_a_name_the_department_has_is_refused(self):
        self.dtag("Fractions")
        decimals = self.dtag("Decimals")
        services.get_or_create_tag(self.editor, TagType.UNIT, "Percent")
        with self.assertRaises(services.CodedError) as caught:
            services.rename_tag(decimals, "FRACTIONS", actor=self.editor)
        self.assertEqual(caught.exception.reason_code, "DEPARTMENT_TAG_NAME_TAKEN")
        # A teacher's own tag of that name is no clash.
        services.rename_tag(decimals, "Percent", actor=self.editor)
        decimals.refresh_from_db()
        self.assertEqual(decimals.name, "Percent")

    def test_events_name_the_actor_and_the_department(self):
        tag = self.dtag("Fractions", actor=self.admin)
        services.rename_tag(tag, "Ratios", actor=self.editor)
        services.delete_tag(tag, expected_count=0, actor=self.editor)
        rows = AuditEvent.objects.filter(target_id=str(tag.pk)).order_by("occurred_at")
        self.assertEqual(
            [(e.action, str(e.actor_id)) for e in rows],
            [
                (AuditAction.TAG_CREATE, str(self.admin.pk)),
                (AuditAction.TAG_RENAME, str(self.editor.pk)),
                (AuditAction.TAG_DELETE, str(self.editor.pk)),
            ],
        )
        for event in rows:
            self.assertEqual(str(event.department_id), str(self.dept.pk))
            self.assertEqual(str(event.school_id), str(self.school.pk))
            self.assertNotIn("Fractions", str(event.metadata))

    def test_a_department_tag_never_goes_on_a_teachers_assignment(self):
        w = World()
        course = w.course(self.editor)
        assignment = w.assignment(course)
        tag = self.dtag("Fractions")
        with self.assertRaises(services.Http404):
            services.set_assignment_tags(assignment, [tag.pk], teacher=self.editor)
        self.assertFalse(AssignmentTag.objects.exists())

    def test_resolve_in_scope_crosses_between_a_teacher_and_a_department(self):
        own = services.get_or_create_tag(self.editor, TagType.SUBJECT, "Algebra")[0]
        into_dept = services.resolve_in_scope(own, self.dept, actor=self.editor)
        self.assertEqual(
            (into_dept.owner_type, into_dept.department_id, into_dept.name),
            (DEPARTMENT, self.dept.pk, "Algebra"),
        )
        self.assertEqual(
            services.resolve_in_scope(into_dept, self.dept, actor=self.editor).pk,
            into_dept.pk,
        )
        back = services.resolve_in_scope(into_dept, self.reader)
        self.assertEqual(
            (back.owner_type, back.teacher_id), (OwnerType.TEACHER, self.reader.pk)
        )
        self.assertEqual(services.resolve_in_scope(into_dept, self.editor).pk, own.pk)


class DepartmentDeleteTagTests(_DeptWorld):
    """The department delete handles tags itself; they are never counted as
    content (W17 counts lessons and library assignments only)."""

    def link(self, tag, assignment, source=LinkSource.USER):
        # Department content (lessons, library entries) arrives in S1/S7;
        # until then the link mechanics are exercised on AssignmentTag rows
        # written directly.
        return AssignmentTag.objects.create(
            assignment=assignment, tag=tag, source=source
        )

    def assignments(self, n):
        w = World()
        course = w.course(self.editor)
        return [w.assignment(course) for _ in range(n)]

    def test_the_move_is_zero_credit(self):  # BE-D-06, FR-B-10
        tag = self.dtag("Fractions")
        assert_operation_is_zero_credit(
            self,
            "tag.department_move",
            lambda: services.move_department_tags(self.dept, self.other_dept),
        )
        tag.refresh_from_db()
        self.assertEqual(tag.department_id, self.other_dept.pk)

    def test_a_department_with_only_tags_deletes_without_a_choice(self):
        self.dtag("Fractions")
        result = department_service.delete_department(self.admin, self.dept)
        self.assertTrue(result["deleted"])
        self.assertFalse(Tag.objects.filter(**{"department_id": self.dept.pk}).exists())
        event = AuditEvent.objects.get(action=AuditAction.DEPARTMENT_DELETE)
        self.assertEqual(event.metadata["item_count"], 0)

    def test_delete_removes_the_links_never_the_items(self):
        tag = self.dtag("Fractions")
        (item,) = self.assignments(1)
        self.link(tag, item)
        department_service.delete_department(self.admin, self.dept, content="delete")
        self.assertFalse(Tag.objects.filter(pk=tag.pk).exists())
        item.refresh_from_db()

    def test_reassign_joins_same_name_tags_and_keeps_one_link_per_item(self):
        moving = self.dtag("Fractions")
        lonely = self.dtag("Decimals")
        there = self.dtag("FRACTIONS", department=self.other_dept)
        both, only_here, only_there = self.assignments(3)
        self.link(moving, both, LinkSource.USER)
        self.link(there, both, LinkSource.TOPIC_BACKFILL)
        self.link(moving, only_here, LinkSource.TOPIC_BACKFILL)
        self.link(there, only_there, LinkSource.TOPIC_BACKFILL)
        department_service.delete_department(
            self.admin, self.dept, content="reassign", target_id=self.other_dept.pk
        )
        self.assertFalse(Tag.objects.filter(pk=moving.pk).exists())
        lonely.refresh_from_db()
        self.assertEqual(lonely.department_id, self.other_dept.pk)
        links = {
            link.assignment_id: link.source
            for link in AssignmentTag.objects.filter(tag=there)
        }
        self.assertEqual(
            links,
            {
                both.pk: LinkSource.USER,  # USER wins
                only_here.pk: LinkSource.TOPIC_BACKFILL,
                only_there.pk: LinkSource.TOPIC_BACKFILL,
            },
        )
        self.assertEqual(AssignmentTag.objects.filter(assignment=both).count(), 1)


@both_on
class DepartmentTagApiTests(_DeptWorld):
    def call(self, user, method, url, body=None):
        client = client_for(user)
        if method in ("get", "delete"):
            return getattr(client, method)(url)
        return getattr(client, method)(url, body or {}, format="json")

    def assertNotFound(self, response):
        self.assertEqual(response.status_code, 404, response.content[:300])
        self.assertIn(NOT_FOUND, response.content.decode())

    def test_members_and_the_admin_list_the_department_tags_with_suggestions(self):
        self.dtag("Fractions")
        self.dtag("Fourier")
        self.dtag("Algebra", tag_type=TagType.SUBJECT)
        self.dtag("Fractions", department=self.other_dept)
        for user, admin in (
            (self.editor, False),
            (self.reader, False),
            (self.admin, True),
        ):
            with self.subTest(user=user.user_type, admin=admin):
                response = self.call(
                    user, "get", dept_url("list", self.dept, admin=admin) + "?q=fo"
                )
                self.assertEqual(response.status_code, 200, response.content[:300])
                rows = data(response)
                rows = rows["results"] if isinstance(rows, dict) else rows
                self.assertEqual([r["name"] for r in rows], ["Fourier"])
                self.assertEqual(rows[0]["usage_count"], 0)

    def test_create_then_reuse(self):
        url = dept_url("list", self.dept)
        first = self.call(
            self.editor, "post", url, {"tag_type": "UNIT", "name": "Fractions"}
        )
        self.assertEqual(first.status_code, 201, first.content[:300])
        again = self.call(
            self.admin,
            "post",
            dept_url("list", self.dept, admin=True),
            {"tag_type": "UNIT", "name": "fractions"},
        )
        self.assertEqual(again.status_code, 200, again.content[:300])
        self.assertEqual(data(first)["id"], data(again)["id"])

    def test_people_outside_the_department_get_the_house_404(self):
        tag = self.dtag("Fractions")
        cases = (
            (self.outsider, False),  # same school, not a member
            (self.far_teacher, False),  # another school
            (self.far_admin, True),  # another school's admin
        )
        for user, admin in cases:
            for name, method, kwargs in (
                ("list", "get", {}),
                ("list", "post", {}),
                ("detail", "patch", {"tag": tag}),
                ("detail", "delete", {"tag": tag}),
                ("impact", "get", {"tag": tag}),
                ("merge", "post", {"tag": tag}),
            ):
                with self.subTest(user=user.email, name=name, method=method):
                    url = dept_url(name, self.dept, admin=admin, **kwargs)
                    self.assertNotFound(self.call(user, method, url, {"name": "X"}))
        tag.refresh_from_db()
        self.assertEqual(tag.name, "Fractions")

    def test_the_wrong_prefix_for_the_role_is_403(self):
        self.assertEqual(
            self.call(
                self.editor, "get", dept_url("list", self.dept, admin=True)
            ).status_code,
            403,
        )
        self.assertEqual(
            self.call(self.admin, "get", dept_url("list", self.dept)).status_code, 403
        )

    def test_a_member_with_editing_off_reads_but_cannot_change(self):
        tag = self.dtag("Fractions")
        kept = self.dtag("Ratios")
        self.assertEqual(
            self.call(
                self.reader, "get", dept_url("impact", self.dept, tag=tag)
            ).status_code,
            200,
        )
        writes = (
            ("post", dept_url("list", self.dept), {"tag_type": "UNIT", "name": "New"}),
            ("patch", dept_url("detail", self.dept, tag=tag), {"name": "Other"}),
            (
                "delete",
                dept_url("detail", self.dept, tag=tag) + "?expected_count=0",
                None,
            ),
            (
                "post",
                dept_url("merge", self.dept, tag=tag),
                {"into_tag_id": str(kept.pk), "expected_count": 0},
            ),
        )
        for method, url, body in writes:
            with self.subTest(method=method, url=url):
                response = self.call(self.reader, method, url, body)
                self.assertEqual(response.status_code, 403, response.content[:300])
                self.assertEqual(
                    envelope(response)["reason_code"], "DEPARTMENT_EDIT_RESTRICTED"
                )
                self.assertIn(EDITING_OFF, response.content.decode())
        self.assertEqual(
            sorted(
                Tag.objects.filter(**{"department": self.dept}).values_list(
                    "name", flat=True
                )
            ),
            ["Fractions", "Ratios"],
        )

    def test_ids_never_cross_scopes(self):
        dept_tag = self.dtag("Fractions")
        sibling = self.dtag("Fractions", department=self.other_dept)
        own = services.get_or_create_tag(self.editor, TagType.UNIT, "Fractions")[0]
        # A department tag through the teacher's own routes.
        self.assertNotFound(
            self.call(self.editor, "get", f"/api/v1/tags/{dept_tag.pk}/impact")
        )
        # A teacher tag, or another department's tag, through a department route.
        for tag in (own, sibling):
            with self.subTest(tag=tag.pk):
                self.assertNotFound(
                    self.call(
                        self.editor, "get", dept_url("impact", self.dept, tag=tag)
                    )
                )
        # The teacher's own list never shows department tags.
        rows = data(self.call(self.editor, "get", "/api/v1/tags"))
        rows = rows["results"] if isinstance(rows, dict) else rows
        self.assertEqual([r["id"] for r in rows], [str(own.pk)])

    def test_rename_and_delete_through_the_routes(self):
        tag = self.dtag("Fractions")
        renamed = self.call(
            self.editor,
            "patch",
            dept_url("detail", self.dept, tag=tag),
            {"name": "Ratios"},
        )
        self.assertEqual(renamed.status_code, 200, renamed.content[:300])
        self.assertEqual(data(renamed)["name"], "Ratios")
        gone = self.call(
            self.admin,
            "delete",
            dept_url("detail", self.dept, tag=tag, admin=True) + "?expected_count=0",
        )
        self.assertEqual(gone.status_code, 204, gone.content[:300])
        self.assertFalse(Tag.objects.filter(pk=tag.pk).exists())

    def test_a_name_clash_uses_the_department_wording(self):
        self.dtag("Fractions")
        tag = self.dtag("Decimals")
        response = self.call(
            self.editor,
            "patch",
            dept_url("detail", self.dept, tag=tag),
            {"name": "fractions"},
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertEqual(envelope(response)["reason_code"], "DEPARTMENT_TAG_NAME_TAKEN")

    def assertDark(self, response):
        unknown = client_for().get("/api/v1/no-such-route")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.content, unknown.content)

    @override_settings(DEPARTMENTS_ENABLED=False)
    def test_dark_while_departments_are_off(self):
        self.assertDark(self.call(self.editor, "get", dept_url("list", self.dept)))

    @override_settings(TAGS_ENABLED=False)
    def test_dark_while_tags_are_off(self):
        self.assertDark(
            self.call(self.admin, "get", dept_url("list", self.dept, admin=True))
        )
