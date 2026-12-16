"""
users/mailerlite_service.py
============================
Syncs activated users to MailerLite, segmented into one group per
user_type (Teacher / Student / School Admin), populating the
subscription_type, subscription_tier, and subscription_active custom
fields. A teacher's first activation with a free trial also writes
trial_activated_at, meta_client_user_agent and meta_client_ip, once, which
marketing forwards to Meta (see trial_activation_fields).

Never raises - a MailerLite outage or missing API key must not break
signup/activation. Callers should invoke this via the
`sync_user_to_mailerlite` Celery task (users/tasks.py) rather than
inline, so the HTTP call never blocks the request/response cycle.
"""

import ipaddress
import logging
from datetime import timezone as dt_timezone

import requests
from django.conf import settings
from django.utils import timezone
from rest_framework.throttling import BaseThrottle

from AutoGrader.dispatch import safe_delay
from users.models import UserTypes

logger = logging.getLogger(__name__)

MAILERLITE_API_URL = "https://connect.mailerlite.com/api/subscribers"
REQUEST_TIMEOUT_SECONDS = 10
MAX_USER_AGENT_LENGTH = 512

GROUP_ID_BY_USER_TYPE = {
    UserTypes.TEACHER: "MAILERLITE_GROUP_ID_TEACHER",
    UserTypes.STUDENT: "MAILERLITE_GROUP_ID_STUDENT",
    UserTypes.SCHOOL_ADMIN: "MAILERLITE_GROUP_ID_SCHOOL_ADMIN",
}


class MailerLiteService:
    @staticmethod
    def _group_id_for(user_type):
        setting_name = GROUP_ID_BY_USER_TYPE.get(user_type)
        if not setting_name:
            return None
        return getattr(settings, setting_name, "") or None

    @staticmethod
    def _build_payload(
        user,
        trial_activated_at=None,
        meta_client_user_agent=None,
        meta_client_ip=None,
    ):
        subscription = user.get_active_subscription()
        plan_tier = getattr(getattr(subscription, "plan", None), "tier", None)

        fields = {
            "name": user.first_name or "",
            "last_name": user.last_name or "",
            "subscription_type": user.subscription_type or "",
            "subscription_tier": plan_tier or "",
            "subscription_active": (
                "true" if getattr(subscription, "is_active", False) else "false"
            ),
        }
        # MailerLite keeps a field that is left out, so every other sync
        # leaves these two as they are.
        if trial_activated_at:
            fields["trial_activated_at"] = trial_activated_at
        if meta_client_user_agent:
            fields["meta_client_user_agent"] = meta_client_user_agent
        if meta_client_ip:
            fields["meta_client_ip"] = meta_client_ip

        payload = {"email": user.email, "fields": fields}

        group_id = MailerLiteService._group_id_for(user.user_type)
        if group_id:
            payload["groups"] = [group_id]

        return payload

    @staticmethod
    def _skip_reason(user):
        """
        Why `user` must never reach MailerLite, or None if they may.

        queue_sync() already skips inactive users, but several billing
        paths (Stripe webhooks, trial expiry, license changes) dispatch the
        task directly. Checking here covers every path at once. Billing QA
        users are never activated, and are also matched by domain in case
        a scenario ever activates one.
        """
        if not user.is_active:
            return "user is not active"

        from billing.stripe_live_qa import qa_email_domain

        if user.email.lower().endswith("@" + qa_email_domain()):
            return "billing QA user"
        return None

    @staticmethod
    def sync_user(
        user,
        trial_activated_at=None,
        meta_client_user_agent=None,
        meta_client_ip=None,
    ):
        """
        Upserts `user` as a MailerLite subscriber, tagged with a group
        matching their user_type.

        Returns True on success, False on a request failure (safe to
        retry), and None if sync was skipped outright (no API key
        configured, inactive user, or billing QA user - not worth
        retrying).
        """
        skip_reason = MailerLiteService._skip_reason(user)
        if skip_reason:
            logger.info("MailerLite sync skipped for user %s: %s", user.id, skip_reason)
            return None

        api_key = getattr(settings, "MAILERLITE_API_KEY", "")
        if not api_key:
            logger.info(
                "MailerLite sync skipped for user %s: MAILERLITE_API_KEY not set",
                user.id,
            )
            return None

        payload = MailerLiteService._build_payload(
            user, trial_activated_at, meta_client_user_agent, meta_client_ip
        )

        try:
            response = requests.post(
                MAILERLITE_API_URL,
                json=payload,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return True
        except requests.RequestException:
            logger.error("MailerLite sync failed for user %s", user.id, exc_info=True)
            return False


def _has_active_trial(user):
    # A license comes first in get_active_subscription, and has no is_trial.
    subscription = user.get_active_subscription()
    return bool(
        getattr(subscription, "is_trial", False)
        and subscription.trial_end
        and subscription.trial_end > timezone.now()
    )


def _client_ip(request):
    """The address Railway's edge observed, as the throttles read it
    (BaseThrottle.get_ident with NUM_PROXIES, counting from the right of
    X-Forwarded-For, which the caller cannot forge), or None when it is not
    a public IPv4 or IPv6 address: an internal or loopback one is not the
    teacher's."""
    found = BaseThrottle().get_ident(request)
    try:
        address = ipaddress.ip_address((found or "").strip())
    except ValueError:
        return None
    return str(address) if address.is_global else None


def trial_activation_fields(user, request):
    """
    The extra arguments for the sync queued by `user`'s first activation:
    when it happened, and the browser and address it came from. Empty unless
    they are a
    teacher with an active free trial. Never raises: marketing data must not
    block an activation.
    """
    try:
        if user.user_type != UserTypes.TEACHER or not _has_active_trial(user):
            return {}
        activated_at = user.email_verified_at.astimezone(dt_timezone.utc)
        fields = {"trial_activated_at": activated_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
        # The header is whatever the client sent: printable text only, capped.
        agent = request.META.get("HTTP_USER_AGENT", "")
        agent = "".join(char for char in agent if char.isprintable()).strip()
        if agent:
            fields["meta_client_user_agent"] = agent[:MAX_USER_AGENT_LENGTH]
        ip = _client_ip(request)
        if ip:
            fields["meta_client_ip"] = ip
        return fields
    except Exception:  # noqa: BLE001
        logger.error(
            "Could not build the MailerLite trial fields for user %s",
            user.id,
            exc_info=True,
        )
        return {}


def queue_sync(user):
    """
    Enqueues a MailerLite sync for `user`, but only if their account is
    already active.

    Several billing code paths that mutate subscription state (e.g.
    activate_subscription) are also called during signup - before the
    user has verified their email/completed activation - to set up an
    initial trial or beta plan. Syncing at that point would push an
    unverified signup into MailerLite. This guard makes it safe to call
    queue_sync from those shared code paths unconditionally: it's a
    no-op until the user actually activates, at which point the
    activation-time sync (users/views.py) picks up the correct state.
    """
    if not user.is_active:
        return

    from users.tasks import sync_user_to_mailerlite

    safe_delay(sync_user_to_mailerlite, str(user.id))
