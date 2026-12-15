"""
Owner, 2026-12-15: a paper whose total score doesn't match the sum of its
question scores is in the teacher's "Needs review" whoever made them differ,
and only numbers that match clear it. 0051 left out the papers a teacher had
changed or reviewed; this puts every graded paper that still doesn't add up
in the queue.

Forward: each such paper that is not already in the queue with the entry
gets a score_mismatch entry (marked as this migration's, with the four
columns as they were) and needs_review, ranked by the reasons no teacher has
dealt with yet. Left alone: a paper whose numbers match, one already queued
with the entry (0051's, or a second run), one a teacher marked reviewed
("confirmed", by its time) after its last score change (its grading time
or its last hand edit), and a row whose feedback or reasons are not of a
shape this code knows. A student is shown nothing new:
a paper back in the queue for its numbers alone does not show its upload
flags again (students/feedback_projection.flagged_for_review).

Back: only this migration's entries go, and their papers get their four
columns back. 0051's entries stay.

Grades and feedback are not touched. Queryset updates: no signals, so no
emails, no audit rows and no grade recalculation. Read in batches, each row
written in its own short transaction (atomic = False), as 0051. It imports
the rules grading uses; they import no models.
"""

import logging
from datetime import datetime

from django.db import migrations, transaction

from students.review_state import open_reasons, review_state
from students.score_mismatch import SCORE_MISMATCH, reason_for

logger = logging.getLogger(__name__)

BATCH_SIZE = 200
ADDED_BY = "0052"
COLUMNS = ("needs_review", "review_reasons", "review_severity", "review_tier")


def _is_entry(reason):
    return isinstance(reason, dict) and reason.get("type") == SCORE_MISMATCH


def _ours(reason):
    return _is_entry(reason) and reason.get("added_by") == ADDED_BY


def _reviewed_since_scored(row, reasons):
    """True when a teacher marked the paper reviewed ("confirmed") after its
    last score change: its grading or its last hand edit. Mark reviewed
    clears a mismatch (owner, 2026-12-15)."""
    changes = [at for at in (row.graded_at, row.regraded_at) if at is not None]
    for reason in reasons:
        if not (isinstance(reason, dict) and reason.get("resolved") == "confirmed"):
            continue
        try:
            at = datetime.fromisoformat(str(reason.get("at")))
        except (TypeError, ValueError):
            continue
        if at.tzinfo is not None and all(at >= changed for changed in changes):
            return True
    return False


def _flagged(row):
    """The columns of a paper that goes in the queue, or None."""
    reasons = [] if row.review_reasons is None else row.review_reasons
    found = reason_for(row)
    if not isinstance(reasons, list) or found is None:
        return None
    if row.needs_review and any(map(_is_entry, open_reasons(reasons))):
        return None
    if _reviewed_since_scored(row, reasons):
        return None
    entry = {
        **found,
        "added_by": ADDED_BY,
        "before": {name: getattr(row, name) for name in COLUMNS},
    }
    reasons = [*reasons, entry]
    severity, tier = review_state(open_reasons(reasons))
    return {
        "needs_review": True,
        "review_reasons": reasons,
        "review_severity": severity,
        "review_tier": tier,
    }


def _unflagged(row):
    """The columns of a paper as they were before its entry, or None."""
    if not isinstance(row.review_reasons, list):
        return None
    ours = [reason for reason in row.review_reasons if _ours(reason)]
    if not ours:
        return None
    before = ours[0].get("before")
    if isinstance(before, dict) and set(before) == set(COLUMNS):
        return before
    reasons = [reason for reason in row.review_reasons if not _ours(reason)]
    return {"review_reasons": reasons or None}


def _change(apps, schema_editor, columns_for, **wanted):
    """Write `columns_for(row)` to every row it is not None for, and return
    how many. A row is locked and read again before it is written."""
    alias = schema_editor.connection.alias
    rows = apps.get_model("students", "StudentSubmission").objects.using(alias)
    chosen = rows.filter(**wanted).order_by("pk")
    changed, last = 0, None
    while True:
        page = chosen if last is None else chosen.filter(pk__gt=last)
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
        review_reasons__contains=[{"type": SCORE_MISMATCH, "added_by": ADDED_BY}],
    )
    logger.info(
        "Score mismatch: this migration's entry removed from %s paper(s)", changed
    )


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ("students", "0051_flag_score_mismatch"),
    ]

    operations = [
        migrations.RunPython(flag_mismatches, unflag_mismatches),
    ]
