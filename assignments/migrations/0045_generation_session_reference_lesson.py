"""E4 (plan team/PLAN_C3_E4_2026-12-03.md §4.1 step 4): the lesson an
assignment-generation session stays grounded in.

After SET LOCAL lock_timeout = '5s' (this transaction only), one AddField:
`AssignmentGenerationSession.reference_lesson`, a nullable FK to
lessons.Lesson (SET_NULL), with its index. Adding a nullable column changes
the catalog only (no row rewritten); the sessions table is small, so the
plain index build is brief. Old code never reads the column, so the
rolling-deploy window is safe.

To undo: reverse it (the column goes; sessions lose only their reference).
"""

import django.db.models.deletion
from django.db import migrations, models

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


class Migration(migrations.Migration):

    dependencies = [
        ("assignments", "0044_assignment_requested_status"),
        ("lessons", "0002_lesson_version"),
    ]

    operations = [
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=SET_LOCK_TIMEOUT),
        migrations.AddField(
            model_name="assignmentgenerationsession",
            name="reference_lesson",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="lessons.lesson",
            ),
        ),
    ]
