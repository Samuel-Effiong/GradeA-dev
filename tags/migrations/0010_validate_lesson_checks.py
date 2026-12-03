"""C3 (plan team/PLAN_C3_E4_2026-12-03.md §4.3): validates the two CHECKs
0003 added NOT VALID (students/0034's pattern). VALIDATE CONSTRAINT takes a
SHARE UPDATE EXCLUSIVE lock, which blocks neither reads nor writes. Every row
is SUBJECT or UNIT with no lesson, so it cannot fail.

No state operation: the model already holds both (0003). Reversing does
nothing (a validated constraint stays validated).
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("tags", "0009_drop_department_name_uniq")]

    operations = [
        migrations.RunSQL(
            sql=[
                'ALTER TABLE "tags_tag" VALIDATE CONSTRAINT "tags_tag_type_v2_ck"',
                'ALTER TABLE "tags_tag" VALIDATE CONSTRAINT "tags_tag_lesson_ck"',
            ],
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
