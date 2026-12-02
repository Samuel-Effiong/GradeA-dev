"""SM ruling on C2 point 1: department content is PROTECTed, so a school hard
delete is refused while a department holds any. The one code path that
hard-deletes schools (the live-QA license scenario cleanup) removes the
school's department content first, through every registered kind."""

import importlib

from django.test import TestCase

from billing.live_qa.scenarios_license import LicenseActor
from classrooms.models import School
from departments.models import Department
from departments.tests_factories import make_department, make_school_with_license
from tags.models import Tag, TagType

# Not built yet when the expectations are committed (red first).
service = importlib.import_module("departments.service")
tag_services = importlib.import_module("tags.services")


class SchoolContentCleanupTests(TestCase):
    def setUp(self):
        self.school, self.admin, self.license, (self.teacher,) = (
            make_school_with_license(teachers=1)
        )
        self.dept = make_department(self.school)
        tag_services.get_or_create_department_tag(
            self.admin, self.dept, TagType.UNIT, "Fractions"
        )

    def test_delete_school_content_empties_every_department(self):
        other = make_department(self.school)
        tag_services.get_or_create_department_tag(
            self.admin, other, TagType.UNIT, "Ratios"
        )
        removed = service.delete_school_content(self.school.pk)
        self.assertEqual(removed, 2)
        self.assertFalse(Tag.objects.filter(owner_type="DEPARTMENT").exists())
        self.assertEqual(Department.objects.filter(school=self.school).count(), 2)

    def test_the_live_qa_cleanup_deletes_a_school_with_department_tags(self):
        actor = LicenseActor(
            school=self.school,
            admin=self.admin,
            license_sub_id=self.license.pk,
            clock_id="clock",
            customer_id="customer",
            teacher_ids=[self.teacher.pk],
        )
        actor.cleanup()
        self.assertFalse(School.objects.filter(pk=self.school.pk).exists())
        self.assertFalse(Tag.objects.filter(owner_type="DEPARTMENT").exists())
