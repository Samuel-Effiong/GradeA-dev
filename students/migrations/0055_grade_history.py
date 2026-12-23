"""Epic I-2 push 1 (docs/evidence/epic-i2/PLAN.md, owner 2026-12-23): the
grade history. Additive only:

* `StudentSubmission.result_source`: a constant default kept in the
  database (rule 11), so ADD COLUMN is metadata-only on Postgres 11+ and a
  code-only rollback still inserts.
* The six label columns' help text names the grade history (owner Q1 A):
  state only, no SQL.
* `GradeHistoryEntry`: a new table. Its foreign keys take brief locks on
  the submissions and users tables, bounded by the lock timeout below.

The lock timeout is set first, in this migration's own transaction.
"""

import uuid

import django.core.serializers.json
import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


class Migration(migrations.Migration):

    dependencies = [
        ("students", "0054_feedback_edit"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=SET_LOCK_TIMEOUT),
        migrations.AddField(
            model_name="studentsubmission",
            name="result_source",
            field=models.CharField(
                choices=[
                    ("ai_grading", "AI grading"),
                    ("ai_regrade_approved", "Approved AI re-grade"),
                    ("teacher_edit", "Teacher edit"),
                    ("admin_edit", "Admin edit"),
                    ("restored", "Restored earlier grade"),
                    ("unrecorded", "Before history"),
                ],
                db_default="unrecorded",
                default="unrecorded",
                max_length=24,
            ),
        ),
        migrations.AlterField(
            model_name="studentsubmission",
            name="grading_config_version",
            field=models.CharField(
                db_default="unlabelled",
                default="unlabelled",
                help_text="Version of the grading settings in force, read once at the start of the run (ai_processor/grading_config.py). The grading record (BE-I-04). Each grade that is later replaced is copied whole, label included, into the grade history (GradeHistoryEntry, Epic I-2).",
                max_length=128,
            ),
        ),
        migrations.AlterField(
            model_name="studentsubmission",
            name="grading_fallback_used",
            field=models.CharField(
                db_default="unlabelled",
                default="unlabelled",
                help_text="Whether a backup model produced any part of the grade: 'yes', 'no', 'unknown', or 'not_applicable' when no AI call was made and no saved answer was reused. The grading record (BE-I-04). Each grade that is later replaced is copied whole, label included, into the grade history (GradeHistoryEntry, Epic I-2).",
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="studentsubmission",
            name="grading_model",
            field=models.CharField(
                db_default="unlabelled",
                default="unlabelled",
                help_text="The AI model that marked the most answers, as the provider named it; 'deterministic' when no AI was involved; 'unknown' when the provider did not say. The grading record (BE-I-04). Each grade that is later replaced is copied whole, label included, into the grade history (GradeHistoryEntry, Epic I-2).",
                max_length=255,
            ),
        ),
        migrations.AlterField(
            model_name="studentsubmission",
            name="grading_prompt_version",
            field=models.CharField(
                db_default="unlabelled",
                default="unlabelled",
                help_text="Version of the grading instructions the AI was given: the prompt file's stem, a colon, and a hash of its text. The grading record (BE-I-04). Each grade that is later replaced is copied whole, label included, into the grade history (GradeHistoryEntry, Epic I-2).",
                max_length=128,
            ),
        ),
        migrations.AlterField(
            model_name="studentsubmission",
            name="grading_release",
            field=models.CharField(
                db_default="unlabelled",
                default="unlabelled",
                help_text="The release of the system that did the grading, or 'none' when the host does not say. Covers what the settings version cannot: text and rules written directly in the code. The grading record (BE-I-04). Each grade that is later replaced is copied whole, label included, into the grade history (GradeHistoryEntry, Epic I-2).",
                max_length=64,
            ),
        ),
        migrations.AlterField(
            model_name="studentsubmission",
            name="grading_strictness",
            field=models.CharField(
                db_default="unlabelled",
                default="unlabelled",
                help_text="How strictly the work was marked. 'not_yet_set' until the strictness scale exists. The grading record (BE-I-04). Each grade that is later replaced is copied whole, label included, into the grade history (GradeHistoryEntry, Epic I-2).",
                max_length=32,
            ),
        ),
        migrations.CreateModel(
            name="GradeHistoryEntry",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("ai_grading", "AI grading"),
                            ("ai_regrade_approved", "Approved AI re-grade"),
                            ("teacher_edit", "Teacher edit"),
                            ("admin_edit", "Admin edit"),
                            ("restored", "Restored earlier grade"),
                            ("unrecorded", "Before history"),
                        ],
                        max_length=24,
                    ),
                ),
                (
                    "held_outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("approved", "Approved"),
                            ("replaced_while_held", "Replaced while held"),
                            ("discarded", "Discarded"),
                            (
                                "words_rewritten_while_held",
                                "Words rewritten while held",
                            ),
                        ],
                        max_length=32,
                        null=True,
                    ),
                ),
                (
                    "replaced_by",
                    models.CharField(
                        choices=[
                            ("ai_grading", "AI grading"),
                            ("ai_regrade_held", "Held AI re-grade"),
                            ("ai_regrade_approved", "Approved AI re-grade"),
                            ("teacher_edit", "Teacher edit"),
                            ("admin_edit", "Admin edit"),
                            ("feedback_reworded", "Feedback reworded"),
                            ("discarded", "Discarded"),
                            ("restored", "Restored earlier grade"),
                        ],
                        max_length=24,
                    ),
                ),
                (
                    "replaced_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "score",
                    models.DecimalField(
                        blank=True, decimal_places=2, max_digits=6, null=True
                    ),
                ),
                (
                    "ai_score",
                    models.DecimalField(
                        blank=True, decimal_places=2, max_digits=6, null=True
                    ),
                ),
                (
                    "score_percentage",
                    models.DecimalField(
                        blank=True, decimal_places=2, max_digits=5, null=True
                    ),
                ),
                ("max_points", models.IntegerField(blank=True, null=True)),
                (
                    "feedback",
                    models.JSONField(
                        blank=True,
                        encoder=django.core.serializers.json.DjangoJSONEncoder,
                        null=True,
                    ),
                ),
                ("formatted_grade", models.TextField(blank=True, null=True)),
                ("grading_confidence", models.IntegerField(default=0)),
                ("graded_at", models.DateTimeField(blank=True, null=True)),
                ("ai_graded_at", models.DateTimeField(blank=True, null=True)),
                ("needs_review", models.BooleanField(default=False)),
                (
                    "review_reasons",
                    models.JSONField(
                        blank=True,
                        encoder=django.core.serializers.json.DjangoJSONEncoder,
                        null=True,
                    ),
                ),
                ("review_severity", models.FloatField(blank=True, null=True)),
                ("review_tier", models.CharField(blank=True, max_length=32, null=True)),
                ("was_regraded", models.BooleanField(default=False)),
                ("regraded_at", models.DateTimeField(blank=True, null=True)),
                ("was_released", models.BooleanField(default=False)),
                (
                    "feedback_edits",
                    models.JSONField(
                        blank=True,
                        default=list,
                        encoder=django.core.serializers.json.DjangoJSONEncoder,
                    ),
                ),
                (
                    "grading_prompt_version",
                    models.CharField(default="unlabelled", max_length=128),
                ),
                (
                    "grading_config_version",
                    models.CharField(default="unlabelled", max_length=128),
                ),
                (
                    "grading_strictness",
                    models.CharField(default="unlabelled", max_length=32),
                ),
                (
                    "grading_model",
                    models.CharField(default="unlabelled", max_length=255),
                ),
                (
                    "grading_fallback_used",
                    models.CharField(default="unlabelled", max_length=16),
                ),
                (
                    "grading_release",
                    models.CharField(default="unlabelled", max_length=64),
                ),
                (
                    "replaced_by_user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "submission",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="grade_history",
                        to="students.studentsubmission",
                    ),
                ),
            ],
            options={
                "ordering": ["-replaced_at"],
                "indexes": [
                    models.Index(
                        fields=["submission", "-replaced_at"],
                        name="grade_history_submission_idx",
                    )
                ],
            },
        ),
    ]
