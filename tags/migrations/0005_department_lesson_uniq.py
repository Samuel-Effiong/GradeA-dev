"""C3 (plan team/PLAN_C3_E4_2026-12-03.md §4.2): One LESSON tag per department per lesson.

CREATE UNIQUE INDEX CONCURRENTLY (IF NOT EXISTS, so a rerun after a failed
build is safe; drop an INVALID leftover by hand first).
One concurrent operation per migration, outside a transaction (atomic =
False; ai_processor/0007's house pattern), so writes to tags_tag are never
blocked while the index builds. RunSQL with a state operation keeps Django's
model state equal to the database. No LESSON row exists yet, so it cannot fail.
"""

from django.db import migrations, models

SQL = (
    'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "tags_tag_department_lesson_uniq" '
    'ON "tags_tag" ("department_id", "lesson_id") WHERE ("owner_type" = \'DEPARTMENT\' AND "tag_type" = \'LESSON\')'
)
REVERSE = 'DROP INDEX CONCURRENTLY IF EXISTS "tags_tag_department_lesson_uniq"'


class Migration(migrations.Migration):

    atomic = False

    dependencies = [("tags", "0004_teacher_lesson_uniq")]

    operations = [
        migrations.RunSQL(
            sql=SQL,
            reverse_sql=REVERSE,
            state_operations=[
                migrations.AddConstraint(
                    model_name="tag",
                    constraint=models.UniqueConstraint(
                        fields=["department", "lesson"],
                        condition=models.Q(
                            ("owner_type", "DEPARTMENT"), ("tag_type", "LESSON")
                        ),
                        name="tags_tag_department_lesson_uniq",
                    ),
                )
            ],
        ),
    ]
