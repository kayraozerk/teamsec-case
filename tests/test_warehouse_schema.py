"""WP07: schema-level guarantees of the warehouse (plan §4.3-4.5, §5.1 L5/L6)."""

import os
import uuid

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction

pytestmark = pytest.mark.django_db


def _rows(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params or [])
        return cur.fetchall()


def _pk_columns(table):
    rows = _rows(
        """
        SELECT a.attname FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.contype = 'p' AND c.conrelid = %s::regclass
        ORDER BY array_position(c.conkey, a.attnum)
        """,
        [table],
    )
    return [r[0] for r in rows]


def _insert_loan(tenant, loan_type="RETAIL", loan="LOAN_1"):
    with connection.cursor() as cur:
        cur.execute(
            """
            INSERT INTO dw_fact_loan (
                tenant_id, loan_type, loan_account_number, customer_id, customer_type,
                loan_status, days_past_due, final_maturity_date, total_installment_count,
                outstanding_installment_count, paid_installment_count, first_payment_date,
                original_loan_amount, outstanding_principal_balance, nominal_interest_rate,
                total_interest_amount, kkdf_rate, kkdf_amount, bsmv_rate, bsmv_amount,
                grace_period_months, installment_frequency, loan_start_date,
                batch_job_id, source_version)
            VALUES (%s, %s, %s, 'C1', 'I', 'ACTIVE', 0, '2026-01-01', 10, 7, 3, '2025-01-01',
                1000.50, 900.25, 55.47, 10.00, 15.14, 1.00, 15.27, 1.00, 0, 1, '2024-12-01',
                %s, 1)
            """,
            [tenant, loan_type, loan, uuid.uuid4()],
        )


def _insert_job(status, tenant="BANK001", loan_type="RETAIL"):
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO ctl_sync_job (id, tenant_id, loan_type, trigger, status, attempts, "
            "counts, timings, created_at) VALUES (%s, %s, %s, 'MANUAL', %s, 0, '{}', '{}', now())",
            [uuid.uuid4(), tenant, loan_type, status],
        )


def test_tables_keys_and_fks():
    assert _pk_columns("dw_fact_loan") == ["tenant_id", "loan_type", "loan_account_number"]
    assert _pk_columns("dw_fact_installment") == [
        "tenant_id",
        "loan_type",
        "loan_account_number",
        "installment_number",
    ]
    assert _pk_columns("dw_field_profile") == ["tenant_id", "loan_type", "dataset", "field"]
    assert _pk_columns("ctl_dataset_state") == ["tenant_id", "loan_type"]

    fk = _rows(
        """
        SELECT c.confrelid::regclass::text,
               (SELECT array_agg(a.attname ORDER BY k.ord) FROM unnest(c.conkey)
                  WITH ORDINALITY k(attnum, ord)
                  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum)
        FROM pg_constraint c
        WHERE c.contype = 'f' AND c.conrelid = 'dw_fact_installment'::regclass
        """
    )
    assert fk == [("dw_fact_loan", ["tenant_id", "loan_type", "loan_account_number"])]
    tenant_fks = _rows(
        "SELECT conrelid::regclass::text FROM pg_constraint "
        "WHERE contype = 'f' AND confrelid = 'tenant'::regclass AND conrelid::regclass::text "
        "IN ('dw_fact_loan', 'dw_field_profile')"
    )
    assert sorted(r[0] for r in tenant_fks) == ["dw_fact_loan", "dw_field_profile"]


def test_three_tenants_seeded():
    assert [r[0] for r in _rows("SELECT id FROM tenant ORDER BY id")] == [
        "BANK001",
        "BANK002",
        "BANK003",
    ]


def test_six_dataset_state_rows():
    rows = _rows("SELECT tenant_id, loan_type FROM ctl_dataset_state ORDER BY 1, 2")
    assert len(rows) == 6
    assert {r[1] for r in rows} == {"RETAIL", "COMMERCIAL"}
    assert len({r[0] for r in rows}) == 3


def test_one_active_job_partial_unique_index():
    _insert_job("QUEUED")
    with pytest.raises(IntegrityError), transaction.atomic():
        _insert_job("QUEUED")
    with pytest.raises(IntegrityError), transaction.atomic():
        _insert_job("RUNNING")  # RUNNING counts as active too
    _insert_job("QUEUED", loan_type="COMMERCIAL")  # other slot
    _insert_job("QUEUED", tenant="BANK002")  # other tenant
    for _ in range(3):  # finished jobs never conflict
        _insert_job("SUCCEEDED")
    _insert_job("FAILED")


def test_same_loan_id_in_three_tenants_allowed_by_schema():
    for tenant in ("BANK001", "BANK002", "BANK003"):
        _insert_loan(tenant, loan="LOAN_000001")
    assert _rows("SELECT count(*) FROM dw_fact_loan WHERE loan_account_number = 'LOAN_000001'") == [
        (3,)
    ]
    with pytest.raises(IntegrityError), transaction.atomic():
        _insert_loan("BANK001", loan="LOAN_000001")  # same tenant + type + id is a duplicate


def test_installment_fk_rejects_orphan():
    _insert_loan("BANK001", loan="LOAN_1")
    sql = (
        "INSERT INTO dw_fact_installment (tenant_id, loan_type, loan_account_number, "
        "installment_number, scheduled_payment_date, installment_amount, principal_component, "
        "interest_component, kkdf_component, bsmv_component, installment_status, "
        "remaining_principal, remaining_interest, remaining_kkdf, remaining_bsmv) "
        "VALUES (%s, %s, %s, 1, '2025-01-01', 1, 1, 0, 0, 0, 'OPEN', 0, 0, 0, 0)"
    )
    with connection.cursor() as cur:
        cur.execute(sql, ["BANK001", "RETAIL", "LOAN_1"])  # parent exists: fine
    # same loan id but another tenant, or another loan type, is an orphan
    for args in (["BANK002", "RETAIL", "LOAN_1"], ["BANK001", "COMMERCIAL", "LOAN_1"]):
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cur:
            cur.execute(sql, args)


def test_money_column_is_numeric_20_2():
    rows = _rows(
        "SELECT table_name, column_name, numeric_precision, numeric_scale "
        "FROM information_schema.columns WHERE table_name IN ('dw_fact_loan', "
        "'dw_fact_installment') AND column_name IN ('original_loan_amount', "
        "'installment_amount', 'remaining_bsmv')"
    )
    assert len(rows) == 3
    assert all(r[2:] == (20, 2) for r in rows)
    rate = _rows(
        "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
        "WHERE table_name = 'dw_fact_loan' AND column_name = 'nominal_interest_rate'"
    )
    assert rate == [(14, 10)]


def test_check_constraints_reject_bad_values():
    _insert_loan("BANK001")
    with pytest.raises(IntegrityError), transaction.atomic():
        _insert_loan("BANK001", loan_type="OTHER", loan="LOAN_2")
    with pytest.raises(IntegrityError), transaction.atomic():
        _insert_job("DONE")


def test_composite_pk_models_read_back():
    # NEDEN: proves Django 5.2 CompositePrimaryKey works on managed=False models (plan R3).
    from adapter.models import DatasetState, FactLoan

    _insert_loan("BANK002", loan="LOAN_9")
    loan = FactLoan.unscoped.get(
        tenant_id="BANK002", loan_type="RETAIL", loan_account_number="LOAN_9"
    )
    assert loan.pk == ("BANK002", "RETAIL", "LOAN_9")
    assert str(loan.original_loan_amount) == "1000.50"
    assert DatasetState.unscoped.count() == 6


def test_app_role_is_not_superuser(monkeypatch):
    with connection.cursor() as cur:
        cur.execute("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user")
        can_create_roles = cur.fetchone()[0]
    if not can_create_roles:
        pytest.skip("connected role cannot CREATE ROLE")
    # NEDEN: roles are cluster-wide, so reuse the developer's configured password instead of
    # silently changing the real app_rw password on a shared dev server.
    monkeypatch.setenv("APP_RW_PASSWORD", os.environ.get("APP_RW_PASSWORD", "test-only-password"))
    call_command("bootstrap_roles")
    call_command("bootstrap_roles")  # idempotent: second run must not fail

    rolsuper, bypass, createdb, createrole, login = _rows(
        "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolcanlogin "
        "FROM pg_roles WHERE rolname = 'app_rw'"
    )[0]
    assert (rolsuper, bypass, createdb, createrole, login) == (False, False, False, False, True)
    owned = _rows("SELECT tablename FROM pg_tables WHERE tableowner = 'app_rw'")
    assert owned == []
    # app_rw can do DML on a warehouse table but is not allowed to alter it
    assert _rows("SELECT has_table_privilege('app_rw', 'dw_fact_loan', 'INSERT')") == [(True,)]
    assert _rows("SELECT has_table_privilege('app_rw', 'dw_fact_loan', 'TRUNCATE')") == [(False,)]


def test_app_rw_can_refresh_fact_statistics(monkeypatch):
    """Plan §4.4 step E: ANALYZE must really run when called as app_rw (PG16: owner only)."""
    from django.core.management import call_command

    with connection.cursor() as cur:
        cur.execute("SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname = current_user")
        if not cur.fetchone()[0]:
            pytest.skip("needs CREATEROLE to bootstrap app_rw")
    monkeypatch.setenv("APP_RW_PASSWORD", os.environ.get("APP_RW_PASSWORD", "test-only-password"))
    call_command("bootstrap_roles")
    with connection.cursor() as cur:
        # Membership is granted inside the test transaction and rolled back afterwards.
        cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if not cur.fetchone()[0]:
            cur.execute("GRANT app_rw TO CURRENT_USER")
        cur.execute("SET LOCAL ROLE app_rw")
        # NEDEN notices: a non-owner ANALYZE does not fail, it only emits a WARNING and skips
        # the table, so the test must listen for that warning to prove statistics refresh.
        notices: list[str] = []
        connection.connection.add_notice_handler(lambda d: notices.append(d.message_primary))
        cur.execute("SELECT dw_analyze_facts()")
        assert not [n for n in notices if "permission denied" in n], notices
        cur.execute("RESET ROLE")
        cur.execute("SELECT has_function_privilege('public', 'dw_analyze_facts()', 'EXECUTE')")
        assert cur.fetchone()[0] is False
