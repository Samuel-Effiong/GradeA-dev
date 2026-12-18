"""Test support: a library entry made directly, for tests that need one to
exist (members add only by copy-in since 2026-12-18; the admin's add is
gated). Not imported by application code."""

import hashlib

from django.utils import timezone

from .models import LibraryEntry, LibraryEntryTag


def make_entry(department, actor, title="Shared quiz", tags=(), **fields):
    """An entry of `department` added by `actor`, with `fields` as its
    content and `tags` linked."""
    name = f"{actor.first_name} {actor.last_name}".strip()
    raw_input = fields.get("raw_input")
    entry = LibraryEntry.objects.create(
        department=department,
        title=title,
        raw_input_hash=(
            hashlib.sha256(raw_input.encode("utf-8")).hexdigest() if raw_input else None
        ),
        added_by_id=actor.pk,
        added_by_name=name,
        last_edited_by_id=actor.pk,
        last_edited_by_name=name,
        last_edited_at=timezone.now(),
        **fields,
    )
    for tag in tags:
        LibraryEntryTag.objects.create(entry=entry, tag=tag)
    return entry
