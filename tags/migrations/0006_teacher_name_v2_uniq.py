"""C3 (plan team/PLAN_C3_E4_2026-12-03.md §4.2): The teacher name key narrowed to SUBJECT and UNIT (two lessons may share a title), built next to the old key, which 0007 drops.

CREATE UNIQUE INDEX CONCURRENTLY (IF NOT EXISTS, so a rerun after a failed
build is safe; drop an INVALID leftover by hand first).
One concurrent operation per migration, outside a transaction (atomic =
False; ai_processor/0007's house pattern), so writes to tags_tag are never
blocked while the index builds. RunSQL with a state operation keeps Django's
model state equal to the database. Every SUBJECT and UNIT row is already unique under the old, wider key,
so it cannot fail.
"""

from django.db import migrations, models

SQL = (
    'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "tags_tag_teacher_type_name_v2_uniq" '
    'ON "tags_tag" ("teacher_id", "tag_type", "normalized_name") WHERE ("owner_type" = \'TEACHER\' AND NOT ("tag_type" = \'LESSON\'))'
)
REVERSE = 'DROP INDEX CONCURRENTLY IF EXISTS "tags_tag_teacher_type_name_v2_uniq"'


class Migration(migrations.Migration):

    atomic = False

    dependencies = [("tags", "0005_department_lesson_uniq")]

    operations = [
        migrations.RunSQL(
            sql=SQL,
            reverse_sql=REVERSE,
            state_operations=[
                migrations.AddConstraint(
                    model_name="tag",
                    constraint=models.UniqueConstraint(
                        fields=["teacher", "tag_type", "normalized_name"],
                        condition=models.Q(
                            ("owner_type", "TEACHER"),
                            models.Q(("tag_type", "LESSON"), _negated=True),
                        ),
                        name="tags_tag_teacher_type_name_v2_uniq",
                    ),
                )
            ],
        ),
    ]
