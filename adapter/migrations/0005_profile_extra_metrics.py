"""dw_field_profile.extra: storage for registry metrics that have no dedicated column.

NEDEN: a new metric (for example median) must be a registry edit in
adapter/profiling.py only. Without this column a new metric would be computed but neither
stored nor served by /api/profiling, so every metric would also need a migration.
"""

from django.db import migrations, models

FORWARD = "ALTER TABLE dw_field_profile ADD COLUMN extra jsonb NOT NULL DEFAULT '{}'::jsonb;"
REVERSE = "ALTER TABLE dw_field_profile DROP COLUMN extra;"


class Migration(migrations.Migration):
    dependencies = [("adapter", "0004_analyze_function")]
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(FORWARD, REVERSE)],
            state_operations=[
                migrations.AddField(
                    model_name="fieldprofile",
                    name="extra",
                    field=models.JSONField(default=dict),
                )
            ],
        )
    ]
