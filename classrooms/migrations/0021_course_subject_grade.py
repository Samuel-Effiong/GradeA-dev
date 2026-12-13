"""A course's subject and grade level (owner GO 2026-12-13; plan
team/PLAN_COURSE_SUBJECT_2026-12-13.md §3).

After SET LOCAL lock_timeout = '5s' (this transaction only), two AddFields
on `Course`: `grade_level`, and `subject_tag`, a nullable FK to tags.Tag
(SET_NULL) with its index. Adding a nullable column changes the catalog only
(no row rewritten); the courses table is small, so the plain index build is
brief. There is no backfill: existing courses start with both empty.

Old code ignores both columns. One narrow gap in the rolling-deploy window:
old code deleting or merging away a tag that is already a course's subject is
refused by the database, and nothing is lost.

It depends on the migration that made the tag table, not on the latest one,
so a test that moves the tags app back does not break the plan.

To undo: reverse it (both columns go, behind the same lock timeout; no other
data changes).
"""

import django.db.models.deletion
from django.db import migrations, models

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


class Migration(migrations.Migration):

    dependencies = [
        ("classrooms", "0020_go_live_run"),
        ("tags", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),
        migrations.AddField(
            model_name="course",
            name="grade_level",
            field=models.CharField(
                blank=True,
                choices=[
                    ("K", "Kindergarten"),
                    ("1", "Grade 1"),
                    ("2", "Grade 2"),
                    ("3", "Grade 3"),
                    ("4", "Grade 4"),
                    ("5", "Grade 5"),
                    ("6", "Grade 6"),
                    ("7", "Grade 7"),
                    ("8", "Grade 8"),
                    ("9", "Grade 9"),
                    ("10", "Grade 10"),
                    ("11", "Grade 11"),
                    ("12", "Grade 12"),
                    ("HIGHER_ED", "Higher education"),
                ],
                max_length=16,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="course",
            name="subject_tag",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="subject_courses",
                to="tags.tag",
            ),
        ),
        # A rollback runs these backwards, so its timeout has to come last.
        migrations.RunSQL(sql=migrations.RunSQL.noop, reverse_sql=SET_LOCK_TIMEOUT),
    ]
