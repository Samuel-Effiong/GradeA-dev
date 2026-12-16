import logging

from celery import Task, shared_task

logger = logging.getLogger(__name__)


class _UnloggedKwargsTask(Task):
    """Celery logs a message's description of its arguments, and puts it in
    the worker's events. This keeps the keyword arguments out of it, for a
    first send and for a retry."""

    abstract = True

    def apply_async(self, args=None, kwargs=None, **options):  # type: ignore[override]
        options["kwargsrepr"] = "{...}" if kwargs else "{}"
        return super().apply_async(args, kwargs, **options)


@shared_task(bind=True, base=_UnloggedKwargsTask, max_retries=3, default_retry_delay=60)
def sync_user_to_mailerlite(
    self,
    user_id,
    trial_activated_at=None,
    meta_client_user_agent=None,
    meta_client_ip=None,
):
    """The optional values come from trial_activation_fields, for a
    teacher's first activation only."""
    from users.mailerlite_service import MailerLiteService
    from users.models import CustomUser

    try:
        user = CustomUser.objects.select_related("school").get(id=user_id)
    except CustomUser.DoesNotExist:
        logger.warning("sync_user_to_mailerlite: user %s not found", user_id)
        return

    synced = MailerLiteService.sync_user(
        user,
        trial_activated_at=trial_activated_at,
        meta_client_user_agent=meta_client_user_agent,
        meta_client_ip=meta_client_ip,
    )
    if synced is False:
        # Without `exc`, the error after the last retry prints the arguments.
        raise self.retry(exc=RuntimeError("MailerLite sync failed"))
