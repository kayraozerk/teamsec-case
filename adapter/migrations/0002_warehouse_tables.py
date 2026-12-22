"""Warehouse tables (plan §4.5), written as plain SQL on purpose.

NEDEN RunSQL instead of Django models: the composite primary keys and the composite foreign
key (tenant_id, loan_type, loan_account_number) are the tenant-isolation backbone (plan §5.1
L5). Here they are readable line by line. The matching `managed = False` models in
adapter/models.py were already registered in 0001 (state only, no DDL).

NEDEN no row level security here: RLS is P1 and is added later by ONE migration
(`ALTER TABLE ... ENABLE/FORCE ROW LEVEL SECURITY` + `CREATE POLICY`). Every table it must
protect already has a `tenant_id` column, so nothing in this file has to change for it.
"""

from django.db import migrations

# NEDEN a shared fragment: both fact tables repeat the same loan_type check.
LOAN_TYPE_CHECK = "CHECK (loan_type IN ('RETAIL', 'COMMERCIAL'))"

FORWARD = f"""
-- Money NUMERIC(20,2), rates NUMERIC(14,10): never float (AGENTS.md rule 5). 55.47/100 and
-- 1850/10000 fit this scale exactly.
CREATE TABLE dw_fact_loan (
    tenant_id                      text    NOT NULL REFERENCES tenant (id),
    loan_type                      text    NOT NULL {LOAN_TYPE_CHECK},
    loan_account_number            text    NOT NULL,

    -- columns present in BOTH credit files ------------------------------------------------
    customer_id                    text    NOT NULL,
    customer_type                  text    NOT NULL,
    -- NEDEN: raw loan_status_code (A/K/...) is replaced by a normalized value (plan §3.3)
    loan_status                    text    NOT NULL CHECK (loan_status IN ('ACTIVE', 'CLOSED')),
    days_past_due                  integer NOT NULL,
    final_maturity_date            date    NOT NULL,
    total_installment_count        integer NOT NULL,
    outstanding_installment_count  integer NOT NULL,
    paid_installment_count         integer NOT NULL,
    first_payment_date             date    NOT NULL,
    original_loan_amount           numeric(20,2) NOT NULL,
    outstanding_principal_balance  numeric(20,2) NOT NULL,
    nominal_interest_rate          numeric(14,10) NOT NULL,
    total_interest_amount          numeric(20,2) NOT NULL,
    kkdf_rate                      numeric(14,10) NOT NULL,
    kkdf_amount                    numeric(20,2) NOT NULL,
    bsmv_rate                      numeric(14,10) NOT NULL,
    bsmv_amount                    numeric(20,2) NOT NULL,
    grace_period_months            integer NOT NULL,
    installment_frequency          integer NOT NULL,
    loan_start_date                date    NOT NULL,
    -- NEDEN nullable: an open loan has no closing date (blank in every real row);
    -- internal_rating is blank in some real rows, external_rating is allowed blank by contract.
    loan_closing_date              date,
    internal_rating                integer,
    external_rating                integer,

    -- COMMERCIAL only (NULL for RETAIL) ----------------------------------------------------
    -- NEDEN: one union table instead of two: the API and the dashboard read one shape, and
    -- the key (tenant_id, loan_type, loan_account_number) already separates the types.
    loan_status_flag               text,
    loan_product_type              text,
    customer_region_code           text,
    sector_code                    text,
    internal_credit_rating         smallint,
    default_probability            numeric(14,10),
    risk_class                     text,
    customer_segment               text,

    -- RETAIL only (NULL for COMMERCIAL) ----------------------------------------------------
    insurance_included             boolean,
    customer_district_code         text,
    customer_province_code         text,

    -- which publish wrote this row (traceability, plan §4.4 step 12)
    batch_job_id                   uuid    NOT NULL,
    source_version                 integer NOT NULL,

    -- NEDEN: the same loan_account_number may exist in several tenants, so tenant_id and
    -- loan_type are part of the key.
    PRIMARY KEY (tenant_id, loan_type, loan_account_number)
);

CREATE TABLE dw_fact_installment (
    tenant_id                text    NOT NULL,
    loan_type                text    NOT NULL {LOAN_TYPE_CHECK},
    loan_account_number      text    NOT NULL,
    installment_number       integer NOT NULL CHECK (installment_number >= 1),
    actual_payment_date      date,  -- NULL until the installment is paid
    scheduled_payment_date   date    NOT NULL,
    installment_amount       numeric(20,2) NOT NULL,
    principal_component      numeric(20,2) NOT NULL,
    interest_component       numeric(20,2) NOT NULL,
    kkdf_component           numeric(20,2) NOT NULL,
    bsmv_component           numeric(20,2) NOT NULL,
    installment_status       text    NOT NULL CHECK (installment_status IN ('OPEN', 'PAID')),
    remaining_principal      numeric(20,2) NOT NULL,
    remaining_interest       numeric(20,2) NOT NULL,
    remaining_kkdf           numeric(20,2) NOT NULL,
    remaining_bsmv           numeric(20,2) NOT NULL,
    PRIMARY KEY (tenant_id, loan_type, loan_account_number, installment_number),
    -- NEDEN composite FK: an installment can only point at a loan of the SAME tenant and
    -- type. Nothing here has ON DELETE CASCADE: publish deletes installments first, then
    -- loans (plan §4.4 steps 10-11), so a wrong order fails loudly instead of cascading.
    FOREIGN KEY (tenant_id, loan_type, loan_account_number)
        REFERENCES dw_fact_loan (tenant_id, loan_type, loan_account_number)
);

CREATE TABLE dw_field_profile (
    tenant_id            text    NOT NULL REFERENCES tenant (id),
    loan_type            text    NOT NULL {LOAN_TYPE_CHECK},
    dataset              text    NOT NULL CHECK (dataset IN ('credit', 'payment')),
    field                text    NOT NULL,
    kind                 text    NOT NULL CHECK (kind IN ('numeric', 'categorical', 'date', 'id')),
    row_count            bigint  NOT NULL,
    null_count           bigint  NOT NULL,
    null_pct             numeric(7,4) NOT NULL,
    -- NEDEN text for min/max: one column serves numbers, dates and categories (string form)
    min_value            text,
    max_value            text,
    -- NEDEN plain numeric (no scale): avg/stddev of NUMERIC(20,2) sums can need more digits
    avg_value            numeric,
    stddev_pop           numeric,
    unique_count         bigint,
    most_frequent        text,
    most_frequent_count  bigint,
    snapshot_version     integer NOT NULL,
    computed_at          timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, loan_type, dataset, field)
);
"""

REVERSE = """
DROP TABLE dw_field_profile;
DROP TABLE dw_fact_installment;
DROP TABLE dw_fact_loan;
"""


class Migration(migrations.Migration):
    dependencies = [("adapter", "0001_control_tables")]
    operations = [migrations.RunSQL(FORWARD, reverse_sql=REVERSE)]
