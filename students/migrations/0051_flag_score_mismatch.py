"""
Owner, 2026-12-13: a paper whose total score doesn't match the sum of its
question scores is in the teacher's "Needs review", unless the teacher made
the difference. Grading files it from now on; this is the papers graded
before.

Forward: each such graded paper gets a score_mismatch entry in
review_reasons and needs_review, with its tier and severity worked out again
by the code grading uses. Left alone:
- a paper a teacher has reviewed (a resolution is on record): it never comes
  back by itself;
- a paper with an upload flag that is not in the queue: its student would be
  shown "Needs Review" again;
- a paper that already has the entry, so a second run changes nothing;
- a row whose feedback or reasons are not of a shape this code knows.

Back: the score_mismatch entries go, and a paper with no other reason leaves
the queue.

Grades and feedback are not touched. Queryset updates: no signals, so no
emails, no audit rows and no grade recalculation. Read in batches, each row
written in its own short transaction (atomic = False), so a large table is
never locked for long; stopped halfway, it can be run again. Like 0037, it
imports the rules grading uses; they import no models.
"""

import logging

from django.db import migrations, transaction

from students.review_state import in_queue, review_state
from students.score_mismatch import SCORE_MISMATCH, needs_queue, reason_for

logger = logging.getLogger(__name__)

BATCH_SIZE = 200


def _is_entry(reason):
    return isinstance(reason, dict) and reason.get("type") == SCORE_MISMATCH


def _flagged(row):
    """The columns of a paper that goes in the queue, or None."""
    reasons = [] if row.review_reasons is None else row.review_reasons
    if not isinstance(reasons, list) or not needs_queue(row):
        return None
    if any(_is_entry(r) or (isinstance(r, dict) and "resolved" in r) for r in reasons):
        return None
    if row.extraction_flags and not row.needs_review:
        return None
    return _columns([*reasons, reason_for(row)], needs_review=True)


def _unflagged(row):
    """The columns of a paper without the entry, or None."""
    if not isinstance(row.review_reasons, list):
        return None
    reasons = [reason for reason in row.review_reasons if not _is_entry(reason)]
    if len(reasons) == len(row.review_reasons):
        return None
    return _columns(reasons, needs_review=row.needs_review and in_queue(reasons))


def _columns(reasons, *, needs_review):
    severity, tier = review_state(reasons)
    return {
        "needs_review": needs_review,
        "review_reasons": reasons or None,
        "review_severity": severity,
        "review_tier": tier,
    }


def _change(apps, schema_editor, columns_for, **wanted):
    """Write `columns_for(row)` to every graded row it is not None for, and
    return how many. A row is locked and read again before it is written."""
    alias = schema_editor.connection.alias
    rows = apps.get_model("students", "StudentSubmission").objects.using(alias)
    graded = rows.filter(**wanted).order_by("pk")
    changed, last = 0, None
    while True:
        page = graded if last is None else graded.filter(pk__gt=last)
        batch = list(page[:BATCH_SIZE])
        if not batch:
            return changed
        last = batch[-1].pk
        for pk in [row.pk for row in batch if columns_for(row) is not None]:
            with transaction.atomic(using=alias):
                row = rows.select_for_update().filter(pk=pk).first()
                columns = row and columns_for(row)
                if columns:
                    changed += rows.filter(pk=pk).update(**columns)


def flag_mismatches(apps, schema_editor):
    changed = _change(apps, schema_editor, _flagged, graded_at__isnull=False)
    logger.info("Score mismatch: %s paper(s) put in the review queue", changed)


def unflag_mismatches(apps, schema_editor):
    changed = _change(
        apps,
        schema_editor,
        _unflagged,
        review_reasons__contains=[{"type": SCORE_MISMATCH}],
    )
    logger.info("Score mismatch: entry removed from %s paper(s)", changed)


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ("students", "0050_lesson_generation_task_type"),
    ]

    operations = [
        migrations.RunPython(flag_mismatches, unflag_mismatches),
    ]
