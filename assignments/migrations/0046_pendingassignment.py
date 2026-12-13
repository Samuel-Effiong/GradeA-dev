"""Hide assignments still processing (owner, 2026-12-13).

After SET LOCAL lock_timeout = '5s' (this transaction only), one CreateModel:
assignments.PendingAssignment, the assignment create-async promised while the
AI reads its text. A new, empty table; no existing row is read or written.
Old code never reads it, so the rolling-deploy window is safe, and work that
old code queued (a saved Assignment) still runs.

To undo: let the running creates finish, then reverse it (the table goes).
"""

import uuid
from decimal import Decimal

import django.db.models.deletion
from django.db import migrations, models

SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


class Migration(migrations.Migration):

    dependencies = [
        ("assignments", "0045_generation_session_reference_lesson"),
        ("classrooms", "0020_go_live_run"),
        # The task table only, not the latest students migration: tests (and a
        # rollback) move students back while assignments stays.
        ("students", "0017_backgroundprocessingtask"),
    ]

    operations = [
        migrations.RunSQL(sql=SET_LOCK_TIMEOUT, reverse_sql=SET_LOCK_TIMEOUT),
        migrations.CreateModel(
            name="PendingAssignment",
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
                    "relative_weight",
                    models.DecimalField(
                        decimal_places=2, default=Decimal("1.00"), max_digits=6
                    ),
                ),
                ("title", models.CharField(blank=True, max_length=255, null=True)),
                ("raw_input", models.TextField()),
                ("raw_input_hash", models.CharField(editable=False, max_length=64)),
                ("due_date", models.DateTimeField(blank=True, null=True)),
                ("auto_grade_on_due_date", models.BooleanField(default=False)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("DRAFT", "DRAFT"),
                            ("PUBLISHED", "PUBLISHED"),
                            ("UNPUBLISHED", "UNPUBLISHED"),
                        ],
                        default="DRAFT",
                        max_length=20,
                    ),
                ),
                (
                    "requested_status",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("DRAFT", "DRAFT"),
                            ("PUBLISHED", "PUBLISHED"),
                            ("UNPUBLISHED", "UNPUBLISHED"),
                        ],
                        max_length=20,
                        null=True,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "category",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="classrooms.coursecategory",
                    ),
                ),
                (
                    "course",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="classrooms.course",
                    ),
                ),
                (
                    "processing_task",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="pending_assignment",
                        to="students.backgroundprocessingtask",
                    ),
                ),
                (
                    "topic",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="classrooms.topic",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("course", "title", "raw_input_hash"),
                        name="unique_pending_assignment_per_course",
                    )
                ],
            },
        ),
    ]
