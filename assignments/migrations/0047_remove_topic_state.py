"""Remove course Topics, push 1 (owner 2026-12-16, rulings 1B and 3A; plan
docs/evidence/remove-topics/PLAN.md §3).

State only. The `topic` field of the assignment and of the pending
assignment leaves the model state, so the code no longer selects or writes
it, but both `topic_id`
columns stay in the database (nullable, no default): a worker still on the
previous release keeps reading and writing them through the deploy, and a
rollback loses nothing. The contract step (push 2, a later release) drops the
columns. Nothing reaches the database here.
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
            database_operations=[],
        ),
    ]
