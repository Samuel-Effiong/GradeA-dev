# expand-contract-step: contract
"""Remove course Topics, push 2: the contract step (owner 2026-12-16,
ruling 1B; plan docs/evidence/remove-topics/PLAN.md §4).

The Topic model stayed dormant for one release so that deleting a course
still removed its old topic rows. Nothing has used it since, and assignments
0048 has dropped the two columns that pointed at it, so the table goes.
Ruling 1B: its rows are deleted, not converted. The reverse recreates the
table empty.

The drop also locks classrooms_course for a moment (the foreign key), so
SET LOCAL lock_timeout = '5s' (this transaction only), as in 0048.
"""

from django.db import migrations

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


class Migration(migrations.Migration):

    dependencies = [
        ("classrooms", "0021_course_subject_grade"),
        ("assignments", "0048_drop_topic_columns"),
    ]

    operations = [
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=SET_LOCK_TIMEOUT),
        migrations.DeleteModel(name="Topic"),
    ]
