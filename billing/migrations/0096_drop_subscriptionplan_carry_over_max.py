# expand-contract-step: contract
"""BILL-D14 (owner GO 2026-12-03): drop billing_subscriptionplan.carry_over_max.

The contract step of D14 (docs/MIGRATIONS.md section 3). Step 1, 0095,
took the field out of the model (a state-only RemoveField) and gave the
column a database default of 0 so a worker on the release before it kept
working. That release has been live since 2026-11-30, and nothing reads or
writes the column (BILL-D14 in docs/HARDENING_BACKLOG.md), so the column
goes.

Database only: the model state already has no such field, so there is no
state change. IF EXISTS makes it harmless where the column is already gone.
The reverse adds the column back as 0095 left it: integer, NOT NULL,
database default 0, and PositiveIntegerField's ">= 0" check. Values it held
are not restored (nothing read them).
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0095_held_overage_and_carry_over_max_state"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE billing_subscriptionplan "
                "DROP COLUMN IF EXISTS carry_over_max;"
            ),
            reverse_sql=(
                "ALTER TABLE billing_subscriptionplan "
                "ADD COLUMN IF NOT EXISTS carry_over_max integer NOT NULL "
                "DEFAULT 0 CHECK (carry_over_max >= 0);"
            ),
        ),
    ]
