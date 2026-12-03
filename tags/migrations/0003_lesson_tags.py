"""C3 (plan team/PLAN_C3_E4_2026-12-03.md §4.1): LESSON tags, step one.

# expand-contract-step: expand
(It drops the old type CHECK, replacing it with a wider one under a new
name. Old code writes only SUBJECT and UNIT, which the new CHECK accepts, so
the rolling-deploy window is safe.)

In order, in one transaction (after SET LOCAL lock_timeout = '5s', which
lasts for this transaction only):
1. `name` and `normalized_name` widen from varchar(100) to varchar(255):
   PostgreSQL changes the catalog only (no row rewritten, no index rebuilt;
   additive under scripts/check_migration_safety.py `alter_field_findings`).
2. `lesson`, a nullable FK to lessons.Lesson (RESTRICT), with its index. The
   tags table is small, so the plain index build is brief.
3. RunSQL (students/0033's pattern): the v2 type CHECK (SUBJECT, UNIT, LESSON) NOT VALID under a new name
   (PostgreSQL refuses a second constraint named tags_tag_type_ck), then
   the old CHECK dropped, then the lesson CHECK (lesson set exactly for
   LESSON) NOT VALID. 0010 validates both. No LESSON row exists yet.

State operations keep Django's model state equal to the database.
To undo: reverse it (the old CHECK comes back, the new ones and the column
go; refused while any LESSON row exists, which is the point).
"""

import django.db.models.deletion
from django.db import migrations, models

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
TYPE_V2_NOT_VALID = (
    'ALTER TABLE "tags_tag" ADD CONSTRAINT "tags_tag_type_v2_ck" CHECK '
    "(\"tag_type\" IN ('SUBJECT', 'UNIT', 'LESSON')) NOT VALID"
)
DROP_TYPE_V1 = 'ALTER TABLE "tags_tag" DROP CONSTRAINT "tags_tag_type_ck"'
LESSON_NOT_VALID = (
    'ALTER TABLE "tags_tag" ADD CONSTRAINT "tags_tag_lesson_ck" CHECK '
    '(("lesson_id" IS NOT NULL AND "tag_type" = \'LESSON\') OR '
    '(NOT ("tag_type" = \'LESSON\') AND "lesson_id" IS NULL)) NOT VALID'
)
ADD_TYPE_V1 = (
    'ALTER TABLE "tags_tag" ADD CONSTRAINT "tags_tag_type_ck" CHECK '
    "(\"tag_type\" IN ('SUBJECT', 'UNIT'))"
)
DROP_LESSON = 'ALTER TABLE "tags_tag" DROP CONSTRAINT IF EXISTS "tags_tag_lesson_ck"'
DROP_TYPE_V2 = 'ALTER TABLE "tags_tag" DROP CONSTRAINT IF EXISTS "tags_tag_type_v2_ck"'


class Migration(migrations.Migration):

    dependencies = [
        ("lessons", "0002_lesson_version"),
        ("tags", "0002_department_tags"),
    ]

    operations = [
        # First, so every ALTER below gives up after five seconds instead of
        # queueing the table behind a long transaction (no schema change).
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=SET_LOCK_TIMEOUT),
        migrations.AlterField(
            model_name="tag",
            name="name",
            field=models.CharField(max_length=255),
        ),
        migrations.AlterField(
            model_name="tag",
            name="normalized_name",
            field=models.CharField(max_length=255),
        ),
        migrations.AlterField(
            model_name="tag",
            name="tag_type",
            field=models.CharField(
                choices=[
                    ("SUBJECT", "Subject"),
                    ("UNIT", "Unit"),
                    ("LESSON", "Lesson"),
                ],
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="tag",
            name="lesson",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="lesson_tags",
                to="lessons.lesson",
            ),
        ),
        migrations.RunSQL(
            sql=[SET_LOCK_TIMEOUT, TYPE_V2_NOT_VALID, DROP_TYPE_V1, LESSON_NOT_VALID],
            reverse_sql=[SET_LOCK_TIMEOUT, DROP_LESSON, ADD_TYPE_V1, DROP_TYPE_V2],
            state_operations=[
                migrations.RemoveConstraint(model_name="tag", name="tags_tag_type_ck"),
                migrations.AddConstraint(
                    model_name="tag",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            ("tag_type__in", ["SUBJECT", "UNIT", "LESSON"])
                        ),
                        name="tags_tag_type_v2_ck",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="tag",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("lesson__isnull", False), ("tag_type", "LESSON")),
                            models.Q(
                                models.Q(("tag_type", "LESSON"), _negated=True),
                                ("lesson__isnull", True),
                            ),
                            _connector="OR",
                        ),
                        name="tags_tag_lesson_ck",
                    ),
                ),
            ],
        ),
    ]
