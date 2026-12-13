"""A new assignment gets its course's subject (owner GO 2026-12-13).

One receiver, so every way of making an assignment is covered: typed,
uploaded, an AI draft, a copy, a copy from the library, Django admin, and any
added later (except bulk_create, which sends no signals).

After the commit, not inside it: a typed create keeps its transaction open for
the whole AI call, and locking the tag there would hold up every other use of
it. By then a copy's or a draft's own tags are in place too.
"""

from functools import partial

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from assignments.models import Assignment

from . import services
from .assignment_field import tags_enabled


@receiver(post_save, sender=Assignment)
def add_course_subject(sender, instance, created, raw=False, **kwargs):
    if created and not raw and tags_enabled():
        transaction.on_commit(partial(services.add_course_subject, instance.pk))
