"""C3 (plan team/PLAN_C3_E4_2026-12-03.md §4.2): The old department name key, replaced by 0008's.

# expand-contract-step: expand
(It drops a unique key. The narrowed key from the migration before covers
every SUBJECT and UNIT row, so the get-or-create race of old code still
meets a unique key at every point.)

DROP INDEX CONCURRENTLY.
One concurrent operation per migration, outside a transaction (atomic =
False; ai_processor/0007's house pattern), so writes to tags_tag are never
blocked while the index builds. RunSQL with a state operation keeps Django's
model state equal to the database.
"""

from django.db import migrations, models

SQL = 'DROP INDEX CONCURRENTLY IF EXISTS "tags_tag_department_type_name_uniq"'
REVERSE = (
    'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "tags_tag_department_type_name_uniq" '
    'ON "tags_tag" ("department_id", "tag_type", "normalized_name") WHERE ("owner_type" = \'DEPARTMENT\')'
)


class Migration(migrations.Migration):

    atomic = False

    dependencies = [("tags", "0008_department_name_v2_uniq")]

    operations = [
        migrations.RunSQL(
            sql=SQL,
            reverse_sql=REVERSE,
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="tag", name="tags_tag_department_type_name_uniq"
                )
            ],
        ),
    ]
