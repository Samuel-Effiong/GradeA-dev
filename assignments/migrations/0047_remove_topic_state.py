"""Remove course Topics, push 1 (owner 2026-12-16, rulings 1B and 3A; plan
docs/evidence/remove-topics/PLAN.md §3).

State only. The `topic` field of the assignment and of the pending
assignment leaves the model state, so the code no longer selects or writes
it, but both `topic_id`
columns stay in the database (nullable, no default): a worker still on the
previous release keeps reading and writing them through the deploy, and a
rollback still finds them. The contract step (push 2, a later release) drops the
columns.

The one thing that reaches the database: both columns are emptied (SM
review 2026-12-16). Django no longer nulls them when a topic is deleted, so
work moved to another course that still pointed at a topic would break
the foreign key when that topic's course is deleted. Ruling 1B deletes the
topic data anyway and no code reads it. classrooms.signals clears any
pointer the previous release writes during the deploy. The reverse does
nothing: the values are not restored.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("assignments", "0046_pendingassignment"),
        ("classrooms", "0021_course_subject_grade"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="assignment", name="topic"),
                migrations.RemoveField(model_name="pendingassignment", name="topic"),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql=tuple(
                        f"UPDATE {table} SET topic_id = NULL "  # nosec B608
                        "WHERE topic_id IS NOT NULL;"
                        for table in (
                            "assignments_assignment",
                            "assignments_pendingassignment",
                        )
                    ),
                    reverse_sql=migrations.RunSQL.noop,
                ),
            ],
        ),
    ]
