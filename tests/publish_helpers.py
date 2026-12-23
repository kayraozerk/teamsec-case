"""Small snapshots in the exact output format of loan-normalizer, plus shortcuts for publish().

NEDEN not the Rust binary for every test: these tests are about SQL and transactions; writing
the normalized CSV directly is faster and can also produce rows Rust would never let through.
test_atomicity.py::test_end_to_end_through_rust_binary covers the real binary.
"""

from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

from django.db import connection

from adapter.contract import load_contract
from adapter.models import DatasetState, SyncJob, SyncStatus
from adapter.warehouse import publish
from scripts.check_rust_real import CONTRACT, resolve_binary

CLEAN = {"counts": {}, "severities": {}, "samples": {}}  # Rust report without any hit

# One loan with a two-row plan that breaks no rule. Holds the columns of both loan types;
# write_csv() picks the ones the contract lists.
LOAN = {
    "loan_account_number": "L1",
    "customer_id": "C1",
    "customer_type": "I",
    "loan_status": "ACTIVE",
    "days_past_due": 0,
    "final_maturity_date": "2025-03-01",
    "total_installment_count": 2,
    "outstanding_installment_count": 1,
    "paid_installment_count": 1,
    "first_payment_date": "2025-02-01",
    "original_loan_amount": "1000.00",
    "outstanding_principal_balance": "500.00",
    "nominal_interest_rate": "0.4550000000",
    "total_interest_amount": "100.00",
    "kkdf_rate": "0.1500000000",
    "kkdf_amount": "15.00",
    "bsmv_rate": "0.1500000000",
    "bsmv_amount": "15.00",
    "grace_period_months": 0,
    "installment_frequency": 1,
    "loan_start_date": "2025-01-01",
    "loan_closing_date": "",
    "internal_rating": 3,
    "external_rating": 1200,
    "insurance_included": "true",
    "customer_district_code": "D1",
    "customer_province_code": "P1",
    "loan_product_type": "4",
    "loan_status_flag": "A",
    "customer_region_code": "R1",
    "sector_code": "4",
    "internal_credit_rating": 3,
    "default_probability": "0.0250000000",
    "risk_class": "1",
    "customer_segment": "1",
}
INSTALLMENT = {
    "actual_payment_date": "",
    "installment_amount": "500.00",
    "principal_component": "500.00",
    "interest_component": "0.00",
    "kkdf_component": "0.00",
    "bsmv_component": "0.00",
    "installment_status": "OPEN",
    "remaining_principal": "500.00",
    "remaining_interest": "0.00",
    "remaining_kkdf": "0.00",
    "remaining_bsmv": "0.00",
}


def loan(number: str = "L1", **changes) -> dict:
    return LOAN | {"loan_account_number": number} | changes


def plan(number: str = "L1", installments=(1, 2), **changes) -> list[dict]:
    """Installment n is due on the first day of month n + 1."""
    return [
        INSTALLMENT
        | {
            "loan_account_number": number,
            "installment_number": n,
            "scheduled_payment_date": f"2025-{n + 1:02d}-01",
        }
        | changes
        for n in installments
    ]


def write_csv(path: Path, loan_type: str, kind: str, rows: list[dict]) -> Path:
    columns = [f.column for f in load_contract().fields_for(loan_type, kind)]
    with path.open("w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow([*columns, "source_row"])
        for source_row, row in enumerate(rows, start=1):
            writer.writerow([*(row[c] for c in columns), source_row])
    return path


def running_job(tenant: str, loan_type: str) -> SyncJob:
    return SyncJob.unscoped.create(
        tenant_id=tenant, loan_type=loan_type, trigger="MANUAL", status=SyncStatus.RUNNING
    )


def publish_rows(
    folder: Path,
    version: int,
    loans: list[dict],
    installments: list[dict],
    *,
    tenant: str = "BANK001",
    loan_type: str = "RETAIL",
    job: SyncJob | None = None,
    rust_reports=(CLEAN, CLEAN),
    contract=None,
):
    """Write both CSVs and publish them with a new RUNNING job (or the given one)."""
    return publish(
        job or running_job(tenant, loan_type),
        tenant,
        loan_type,
        version,
        write_csv(folder / "credit.csv", loan_type, "credit", loans),
        write_csv(folder / "payment.csv", loan_type, "payment", installments),
        list(rust_reports),
        contract=contract,
    )


def normalize(folder: Path, loan_type: str, credit: bytes, payment: bytes):
    """Run the real loan-normalizer on raw bank files: ([credit csv, payment csv], [reports])."""
    outputs, reports = [], []
    for kind, content in (("credit", credit), ("payment", payment)):
        raw, out, report = (folder / f"{kind}.{ext}" for ext in ("raw", "csv", "json"))
        raw.write_bytes(content)
        command = [resolve_binary(), "--contract", CONTRACT, "--loan-type", loan_type]
        command += ["--kind", kind, "--input", raw, "--output", out, "--report", report]
        done = subprocess.run(command, capture_output=True, check=False)  # noqa: S603
        assert done.returncode in (0, 2), done.stderr  # 2 = the data has ERRORs
        outputs.append(out)
        reports.append(json.loads(report.read_text()))
    return outputs, reports


def slot_contents(tenant: str = "BANK001", loan_type: str = "RETAIL") -> dict[str, list[tuple]]:
    """Every value of every row the warehouse holds for one slot, in a stable order."""
    order = {
        "dw_fact_loan": "loan_account_number",
        "dw_fact_installment": "loan_account_number, installment_number",
        "dw_field_profile": "dataset, field",
    }
    contents = {}
    with connection.cursor() as cur:
        for table, columns in order.items():
            cur.execute(
                f"SELECT * FROM {table} WHERE tenant_id = %s AND loan_type = %s "  # noqa: S608
                f"ORDER BY {columns}",
                [tenant, loan_type],
            )
            contents[table] = cur.fetchall()
    return contents


def slot_state(tenant: str = "BANK001", loan_type: str = "RETAIL") -> DatasetState:
    return DatasetState.unscoped.get(tenant_id=tenant, loan_type=loan_type)
