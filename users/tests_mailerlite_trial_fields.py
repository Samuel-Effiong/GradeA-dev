"""Two MailerLite fields for marketing (owner go, 2026-12-14):
`trial_activated_at` and `meta_client_user_agent`.

They are sent once, by the sync a teacher's first activation queues (the
first email verification, or a first Google sign-up), and only when the
teacher has a free trial. MailerLite keeps a field that is left out, so no
other sync may name them. MailerLite and Google are mocked throughout.
"""

import logging
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests
from celery.exceptions import Retry
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase

from billing.context import (
    clear_license_invitation_context,
    set_license_invitation_context,
)
from billing.models import PlanCategory, PlanTier, PlanType, SubscriptionPlan
from users.mailerlite_service import queue_sync
from users.models import CustomUser, UserTypes
from users.tasks import sync_user_to_mailerlite

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
#: The address Railway's edge saw, and one the caller put in front of it.
EDGE_SEEN = "81.2.69.160"
FORGED = "1.2.3.4"
#: X-Forwarded-For as it arrives: the caller's own part, the address the
#: edge observed, then the proxy behind it (NUM_PROXIES = 2 counts from the
#: right, as the throttles do).
CHAIN = f"{FORGED}, {EDGE_SEEN}, 10.0.0.7"
KEYS = {"trial_activated_at", "meta_client_user_agent", "meta_client_ip"}
EMAIL = "trial.teacher@gmail.com"


@override_settings(
    CACHES=LOCMEM,
    USE_BETA_PLAN_ON_SIGNUP=False,
    REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 2},
    MAILERLITE_API_KEY="test-key",  # pragma: allowlist secret
)
class Base(APITransactionTestCase):
    """Real commits, so a message sent too early is seen to be."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        SubscriptionPlan.objects.get_or_create(
            tier=PlanTier.TRIAL,
            category=PlanCategory.INDIVIDUAL,
            defaults={
                "name": PlanType.TRIAL,
                "display_name": "Trial",
                "monthly_credits": 5_000_000,
                "carry_over_percent": 0,
                "carry_over_expiry_months": 1,
                "overage_block_size": 5_000_000,
                "overage_block_price": 500,
                "max_overage_blocks": 5,
                "is_active": True,
            },
        )
        self.queued = []
        self.committed = []

        def send(*args, **kwargs):
            self.queued.append((args, kwargs))
            self.committed.append(not transaction.get_connection().in_atomic_block)

        sender = patch.object(sync_user_to_mailerlite, "delay", side_effect=send)
        sender.start()
        self.addCleanup(sender.stop)

    def pending(self, email=EMAIL, user_type=UserTypes.TEACHER, **extra):
        """An account that has registered and not yet verified."""
        return CustomUser.objects.create_user(
            email=email,
            password="Str0ng-pass-1",  # pragma: allowlist secret
            first_name="Tess",
            last_name="Okon",
            user_type=user_type,
            is_active=False,
            activation_token="123456",
            activation_expires=timezone.now() + timedelta(minutes=10),
            **extra,
        )

    def verify(self, email=EMAIL, **headers):
        headers.setdefault("HTTP_X_FORWARDED_FOR", CHAIN)
        return APIClient().post(
            reverse("auth-verify"),
            {"email": email, "token": "123456"},
            format="json",
            **headers,
        )

    def google(self, email=EMAIL, **headers):
        headers.setdefault("HTTP_X_FORWARDED_FOR", CHAIN)
        with (
            patch("requests.post") as post,
            patch("users.views.id_token.verify_oauth2_token") as check,
        ):
            post.return_value.raise_for_status.return_value = None
            post.return_value.json.return_value = {
                "id_token": "fake-id-token",
                "access_token": "fake-access-token",
                "expires_in": 3600,
            }
            check.return_value = {
                "email": email,
                "email_verified": True,
                "given_name": "Tess",
                "family_name": "Okon",
            }
            return APIClient().post(
                reverse("auth-google-auth"),
                {"code": "oauth-code"},
                format="json",
                **headers,
            )

    def ok(self, response):
        self.assertIn(response.status_code, (200, 202), response.content[:300])

    def one_sync(self):
        """The only sync queued: its user, and the fields it carries."""
        self.assertEqual(len(self.queued), 1, self.queued)
        (args, kwargs) = self.queued[0]
        self.assertEqual(self.committed, [True], "queued before the commit")
        return args, kwargs

    def check_both_fields(self, agent=BROWSER, ip=EDGE_SEEN):
        user = CustomUser.objects.get(email=EMAIL)
        assert user.email_verified_at is not None
        at = user.email_verified_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(
            self.one_sync(),
            (
                (str(user.id),),
                {
                    "trial_activated_at": at,
                    "meta_client_user_agent": agent,
                    "meta_client_ip": ip,
                },
            ),
        )


class AFirstActivation(Base):
    def test_email_verification(self):
        self.pending()
        self.ok(self.verify(HTTP_USER_AGENT=BROWSER))
        self.check_both_fields()

    def test_a_google_sign_up(self):
        self.ok(self.google(HTTP_USER_AGENT=BROWSER))
        self.check_both_fields()

    def test_google_finishing_an_unverified_account(self):
        self.pending()
        self.ok(self.google(HTTP_USER_AGENT=BROWSER))
        self.check_both_fields()

    def test_without_a_user_agent_that_key_is_left_out(self):
        for headers in ({}, {"HTTP_USER_AGENT": " \x00\t "}):
            with self.subTest(headers):
                self.queued.clear()
                self.committed.clear()
                CustomUser.objects.filter(email=EMAIL).delete()
                self.pending()
                self.ok(self.verify(**headers))
                self.assertEqual(
                    set(self.one_sync()[1]), {"trial_activated_at", "meta_client_ip"}
                )

    def test_the_user_agent_is_cleaned_and_capped(self):
        self.pending()
        self.ok(self.verify(HTTP_USER_AGENT="  Mozil\x00la\r\n\x1b " + "x" * 2000))
        sent = self.one_sync()[1]["meta_client_user_agent"]
        self.assertTrue(sent.startswith("Mozilla xxx"), sent[:20])
        self.assertEqual(len(sent), 512)

    def test_the_address_is_the_one_the_edge_saw(self):
        """The caller's own part of X-Forwarded-For is never sent."""
        for route in (self.verify, self.google):
            with self.subTest(route.__name__):
                self.queued.clear()
                self.committed.clear()
                CustomUser.objects.filter(email=EMAIL).delete()
                if route == self.verify:
                    self.pending()
                self.ok(route(HTTP_USER_AGENT=BROWSER))
                sent = self.one_sync()[1]
                self.assertEqual(sent["meta_client_ip"], EDGE_SEEN)
                self.assertNotIn(FORGED, str(sent))

    def test_an_ipv6_address_is_sent_as_it_is(self):
        self.pending()
        ipv6 = "2a00:1450:4009:81f::200e"
        self.ok(
            self.verify(
                HTTP_USER_AGENT=BROWSER,
                HTTP_X_FORWARDED_FOR=f"{FORGED}, {ipv6}, 10.0.0.7",
            )
        )
        self.assertEqual(self.one_sync()[1]["meta_client_ip"], ipv6)

    def test_no_usable_address_leaves_that_key_out(self):
        for name, chain in (
            ("not an address", f"{FORGED}, not-an-ip, 10.0.0.7"),
            ("empty", f"{FORGED}, , 10.0.0.7"),
            ("a private one", f"{FORGED}, 192.168.1.20, 10.0.0.7"),
            ("loopback, no header at all", None),
        ):
            with self.subTest(name):
                self.queued.clear()
                self.committed.clear()
                CustomUser.objects.filter(email=EMAIL).delete()
                self.pending()
                headers = {"HTTP_USER_AGENT": BROWSER}
                if chain is None:
                    self.ok(self._verify_without_forwarding(**headers))
                else:
                    self.ok(self.verify(HTTP_X_FORWARDED_FOR=chain, **headers))
                self.assertNotIn("meta_client_ip", self.one_sync()[1])

    def _verify_without_forwarding(self, **headers):
        return APIClient().post(
            reverse("auth-verify"),
            {"email": EMAIL, "token": "123456"},
            format="json",
            **headers,
        )

    def test_a_fault_in_the_lookup_never_blocks_the_activation(self):
        self.pending()
        with (
            patch(
                "users.mailerlite_service._has_active_trial",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("users.mailerlite_service", "ERROR") as logs,
        ):
            self.ok(self.verify(HTTP_USER_AGENT=BROWSER))
        self.assertEqual(self.one_sync()[1], {})
        self.assertNotIn(BROWSER, "".join(logs.output))
        self.assertNotIn(EDGE_SEEN, "".join(logs.output))

    def test_a_fault_reading_the_address_never_blocks_the_activation(self):
        self.pending()
        with (
            patch(
                "users.mailerlite_service.BaseThrottle.get_ident",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("users.mailerlite_service", "ERROR") as logs,
        ):
            self.ok(self.verify(HTTP_USER_AGENT=BROWSER))
        self.assertEqual(self.one_sync()[1], {})
        self.assertNotIn(EDGE_SEEN, "".join(logs.output))


class WhoNeverGetsThem(Base):
    def check_synced_without_them(self, response):
        self.ok(response)
        self.assertEqual(self.one_sync()[1], {})

    def test_a_student(self):
        self.pending(user_type=UserTypes.STUDENT)
        self.check_synced_without_them(self.verify(HTTP_USER_AGENT=BROWSER))

    def test_a_student_by_google(self):
        self.pending(user_type=UserTypes.STUDENT)
        self.check_synced_without_them(self.google(HTTP_USER_AGENT=BROWSER))

    def test_a_school_admin(self):
        self.pending(user_type=UserTypes.SCHOOL_ADMIN)
        self.check_synced_without_them(self.verify(HTTP_USER_AGENT=BROWSER))

    def test_a_teacher_invited_through_a_license(self):
        self.addCleanup(clear_license_invitation_context)
        set_license_invitation_context()
        self.pending()
        self.check_synced_without_them(self.verify(HTTP_USER_AGENT=BROWSER))

    def test_a_teacher_whose_trial_is_over(self):
        for change in (
            {"is_active": False},
            {"trial_end": timezone.now() - timedelta(minutes=1)},
        ):
            with self.subTest(change):
                self.queued.clear()
                self.committed.clear()
                CustomUser.objects.filter(email=EMAIL).delete()
                self.assertEqual(self.pending().subscriptions.update(**change), 1)
                self.check_synced_without_them(self.verify(HTTP_USER_AGENT=BROWSER))

    @override_settings(USE_BETA_PLAN_ON_SIGNUP=True)
    def test_a_teacher_on_the_beta_plan(self):
        self.pending()
        self.check_synced_without_them(self.verify(HTTP_USER_AGENT=BROWSER))


class NothingIsSentAgain(Base):
    def activated(self):
        self.pending()
        self.ok(self.verify(HTTP_USER_AGENT=BROWSER))
        self.queued.clear()
        self.committed.clear()
        return CustomUser.objects.get(email=EMAIL)

    def test_a_repeat_verification(self):
        user = self.activated()
        user.activation_token = "123456"  # nosec
        user.activation_expires = timezone.now() + timedelta(minutes=10)
        user.save()
        self.ok(self.verify(HTTP_USER_AGENT=BROWSER))
        self.assertEqual(self.one_sync()[1], {})

    def test_a_later_google_sign_in(self):
        self.activated()
        self.ok(self.google(HTTP_USER_AGENT=BROWSER))
        self.assertEqual(self.queued, [])

    def test_any_other_sync(self):
        user = self.activated()
        queue_sync(user)
        self.assertEqual(self.queued, [((str(user.id),), {})])


class TheTask(Base):
    FIELDS = {
        "trial_activated_at": "2026-12-14T15:30:00Z",
        "meta_client_user_agent": BROWSER,
        "meta_client_ip": EDGE_SEEN,
    }

    def setUp(self):
        super().setUp()
        self.user = self.pending()
        CustomUser.objects.filter(pk=self.user.pk).update(is_active=True)
        poster = patch("users.mailerlite_service.requests.post")
        self.post = poster.start()
        self.addCleanup(poster.stop)
        self.good = MagicMock()

    def run_task(self, **kwargs):
        return sync_user_to_mailerlite.apply(args=(str(self.user.id),), kwargs=kwargs)

    def sent(self):
        return [call.kwargs["json"]["fields"] for call in self.post.call_args_list]

    def test_the_fields_reach_mailerlite(self):
        self.run_task(**self.FIELDS)
        (fields,) = self.sent()
        self.assertEqual({k: fields[k] for k in KEYS}, self.FIELDS)
        self.assertEqual(fields["subscription_active"], "true")

    def test_a_message_queued_before_the_change(self):
        self.run_task()
        (fields,) = self.sent()
        self.assertFalse(KEYS & set(fields))

    def test_a_retry_sends_the_same_values(self):
        self.post.side_effect = [requests.ConnectionError("down"), self.good]
        self.run_task(**self.FIELDS)
        first, second = self.sent()
        self.assertEqual(first, second)
        self.assertEqual({k: second[k] for k in KEYS}, self.FIELDS)

    def test_a_billing_qa_user_is_never_sent(self):
        CustomUser.objects.filter(pk=self.user.pk).update(
            email="liveqa-abc-renew@stripe-live-qa.invalid"
        )
        self.run_task(**self.FIELDS)
        self.post.assert_not_called()

    def test_when_mailerlite_stays_down_no_log_or_error_holds_the_values(self):
        self.post.side_effect = requests.ConnectionError("down")
        with self.assertLogs(level=logging.DEBUG) as logs:
            result = self.run_task(**self.FIELDS)
        self.assertEqual(self.post.call_count, 4)
        said = "".join(logs.output) + repr(result.result) + str(result.traceback)
        for value in self.FIELDS.values():
            self.assertNotIn(value, said)

    def published(self, send):
        """(headers, body) of the one message `send` puts on the queue."""
        with patch("kombu.messaging.Producer.publish") as publish:
            send()
        (call,) = publish.call_args_list
        return str(call.kwargs["headers"]), str(call.args[0])

    def test_a_message_describes_itself_without_the_values(self):
        """Celery logs a message's own description of its arguments, and the
        worker's events carry it. A retry is a new message."""
        args = (str(self.user.id),)

        def retry():
            sync_user_to_mailerlite.push_request(  # type: ignore[call-arg]
                id="task-1", args=args, kwargs=self.FIELDS, called_directly=False
            )
            try:
                with self.assertRaises(Retry):
                    sync_user_to_mailerlite.run(*args, **self.FIELDS)
            finally:
                sync_user_to_mailerlite.pop_request()

        self.post.side_effect = requests.ConnectionError("down")
        for send in (
            lambda: sync_user_to_mailerlite.apply_async(args, self.FIELDS),
            retry,
        ):
            with self.subTest(send):
                headers, body = self.published(send)
                for value in self.FIELDS.values():
                    self.assertNotIn(value, headers)
                    self.assertIn(value, body)
