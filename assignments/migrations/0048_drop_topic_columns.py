# expand-contract-step: contract
"""Remove course Topics, push 2: the contract step (owner 2026-12-16,
rulings 1B and 3A; plan docs/evidence/remove-topics/PLAN.md §4).

0047 (push 1) took `topic` out of the model state and left both `topic_id`
columns in the database for the release in between. No code has read or
written them since that release, so they are dropped here. Ruling 1B: the
values are deleted, not converted.

The reverse adds the columns back empty (with their foreign key to
`classrooms_topic`, which the reverse of classrooms 0022 recreates first),
so the schema matches 0047 again; the old values are not restored.

Dropping a column takes an exclusive lock but rewrites no row, so it is held
for milliseconds. SET LOCAL lock_timeout = '5s' (this transaction only): behind
a long transaction the deploy fails and changes nothing, instead of queueing
every assignment query.
"""

from django.db import migrations

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
TABLES = ("assignments_assignment", "assignments_pendingassignment")

FORWARD = tuple(
    f"ALTER TABLE {table} DROP COLUMN IF EXISTS topic_id;" for table in TABLES
)

REVERSE = tuple(
    sql
    for table in TABLES
    for sql in (
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS topic_id uuid NULL;",
        f"ALTER TABLE {table} ADD CONSTRAINT {table}_topic_id_fk_classrooms_topic "
        "FOREIGN KEY (topic_id) REFERENCES classrooms_topic (id) "
        "DEFERRABLE INITIALLY DEFERRED;",
        f"CREATE INDEX IF NOT EXISTS {table}_topic_id_idx ON {table} (topic_id);",
    )
)


class Migration(migrations.Migration):

    dependencies = [
        ("assignments", "0047_remove_topic_state"),
    ]

    operations = [
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=SET_LOCK_TIMEOUT),
        migrations.RunSQL(sql=FORWARD, reverse_sql=REVERSE),
    ]
