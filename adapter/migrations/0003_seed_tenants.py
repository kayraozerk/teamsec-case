"""Seed data: three tenants and one ctl_dataset_state row per (tenant, loan_type).

NEDEN seed in a migration: tenants live in the database, not in code (plan §1.3 MT-01). This
file is the ONLY place in the repository where the codes BANK001..003 are listed.
"""

from django.db import migrations

TENANTS = [("BANK001", "Bank One"), ("BANK002", "Bank Two"), ("BANK003", "Bank Three")]


def seed(apps, schema_editor):
    Tenant = apps.get_model("adapter", "Tenant")
    DatasetState = apps.get_model("adapter", "DatasetState")
    for tenant_id, name in TENANTS:
        Tenant.objects.get_or_create(id=tenant_id, defaults={"name": name})
    # NEDEN built from the Tenant table, not from TENANTS: a tenant added by an earlier
    # run or by hand also gets its two rows.
    for tenant in Tenant.objects.all():
        for loan_type in ("RETAIL", "COMMERCIAL"):
            DatasetState.objects.get_or_create(tenant=tenant, loan_type=loan_type)


def unseed(apps, schema_editor):
    # NEDEN: only the rows this migration created; the tables themselves are dropped by 0001.
    apps.get_model("adapter", "DatasetState").objects.filter(
        tenant_id__in=[t for t, _ in TENANTS]
    ).delete()
    apps.get_model("adapter", "Tenant").objects.filter(id__in=[t for t, _ in TENANTS]).delete()


class Migration(migrations.Migration):
    dependencies = [("adapter", "0002_warehouse_tables")]
    operations = [migrations.RunPython(seed, unseed)]
