"""wrapper so app_rw can refresh planner statistics after a publish.

NEDEN: plan §4.4 step E runs `ANALYZE dw_fact_*` after the publish transaction. On
PostgreSQL 16 only the table owner may ANALYZE (the MAINTAIN privilege arrives in PG17),
so as app_rw it would be silently skipped with a WARNING. This function runs as its owner
(app_owner), touches only the two fact tables, and has a pinned search_path so it cannot
be hijacked. EXECUTE is revoked from PUBLIC; bootstrap_roles grants it to app_rw.
"""

from django.db import migrations

FORWARD = """
CREATE FUNCTION dw_analyze_facts() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    ANALYZE public.dw_fact_loan;
    ANALYZE public.dw_fact_installment;
END;
$$;
REVOKE ALL ON FUNCTION dw_analyze_facts() FROM PUBLIC;
"""

REVERSE = "DROP FUNCTION IF EXISTS dw_analyze_facts();"


class Migration(migrations.Migration):
    dependencies = [("adapter", "0003_seed_tenants")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
