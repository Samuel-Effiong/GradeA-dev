"""Sign-in days (feature adoption, owner 2026-12-16, 2C/3B/7A).

A teacher's sign-in records the UTC day once, on every sign-in road that
stamps last_login (password, password reset, Google). Students and admins
are not recorded. A failed write never fails the sign-in. Days older than
13 months are deleted by a monthly job.

    python manage.py test users.tests_sign_in_days
"""

from datetime import UTC, date, datetime
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from freezegun import freeze_time
from rest_framework import status

from users.models import UserTypes
from users.services import stamp_last_login
from users.tests_last_login_stamp import LOCMEM_CACHE, PASSWORD, GoogleSignInStampTests

User = get_user_model()
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


def make(email, user_type=UserTypes.TEACHER):
    return User.objects.create_user(
        email=email,
        password=PASSWORD,
        first_name="Sign",
        last_name="Day",
        user_type=user_type,
        is_active=True,
    )


def sign_in_days():
    return apps.get_model("users", "SignInDay").objects


def days(user):
    return list(sign_in_days().filter(user=user).values_list("day", flat=True))


@override_settings(CACHES=LOCMEM_CACHE)
@freeze_time(NOW)
class ASignInRecordsTheDayTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def sign_in(self, email):
        response = self.client.post(
            reverse("login"), {"email": email, "password": PASSWORD}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def test_a_teachers_password_sign_in_records_today_once(self):
        teacher = make("days.teacher@x.example")
        self.sign_in(teacher.email)
        self.sign_in(teacher.email)
        self.assertEqual(days(teacher), [date(2026, 12, 16)])

    def test_another_day_is_another_row(self):
        teacher = make("days.two@x.example")
        stamp_last_login(teacher)
        with freeze_time(datetime(2026, 12, 17, 1, 0, tzinfo=UTC)):
            stamp_last_login(teacher)
        self.assertEqual(
            sorted(days(teacher)), [date(2026, 12, 16), date(2026, 12, 17)]
        )

    def test_students_and_admins_are_not_recorded(self):
        for user_type in (
            UserTypes.STUDENT,
            UserTypes.SCHOOL_ADMIN,
            UserTypes.SUPER_ADMIN,
        ):
            user = make(f"days.{user_type.lower()}@x.example", user_type)
            stamp_last_login(user)
            self.assertEqual(days(user), [], user_type)

    def test_a_failed_write_never_fails_the_sign_in(self):
        teacher = make("days.fail@x.example")
        with patch(
            "users.models.SignInDay.objects.bulk_create", side_effect=RuntimeError
        ):
            self.sign_in(teacher.email)
        teacher.refresh_from_db()
        self.assertIsNotNone(teacher.last_login)
        self.assertEqual(days(teacher), [])


@freeze_time(NOW)
class AGoogleSignInRecordsTheDayTest(GoogleSignInStampTests):
    def test_a_google_sign_in_stamps_last_login(self):
        teacher = make("days.google@gmail.com")
        response = self.google_sign_in(teacher.email)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(days(teacher), [date(2026, 12, 16)])


@freeze_time(NOW)
class OldDaysAreDeletedTest(TestCase):
    def test_days_older_than_13_months_go_and_the_rest_stay(self):
        import importlib

        delete_old_sign_in_days = importlib.import_module(
            "users.tasks"
        ).delete_old_sign_in_days
        teacher = make("days.old@x.example")
        for day in (date(2025, 11, 15), date(2025, 11, 16), date(2026, 12, 1)):
            sign_in_days().create(user=teacher, day=day)
        delete_old_sign_in_days()
        self.assertEqual(sorted(days(teacher)), [date(2025, 11, 16), date(2026, 12, 1)])

    def test_it_runs_monthly(self):
        entry = settings.CELERY_BEAT_SCHEDULE["delete-old-sign-in-days"]
        self.assertEqual(entry["task"], "users.tasks.delete_old_sign_in_days")
