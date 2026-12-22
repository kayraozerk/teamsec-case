"""Deterministic synthetic loan snapshots for the scenario tests.

NEDEN sentetik: real masked data must never be committed, and scenario assertions need
exact, known values (e.g. "exactly 2000 loans", "BANK002's amount is different").
Every row produced here is valid under the contract: 0 ERROR expected.
"""

from __future__ import annotations

from dataclasses import dataclass

RETAIL_CREDIT_HEADER = (
    "customer_id;customer_type;loan_account_number;loan_status_code;days_past_due;"
    "final_maturity_date;total_installment_count;outstanding_installment_count;"
    "paid_installment_count;first_payment_date;original_loan_amount;"
    "outstanding_principal_balance;nominal_interest_rate;total_interest_amount;kkdf_rate;"
    "kkdf_amount;bsmv_rate;bsmv_amount;grace_period_months;installment_frequency;"
    "loan_start_date;loan_closing_date;insurance_included;customer_district_code;"
    "customer_province_code;internal_rating;external_rating"
)
COMMERCIAL_CREDIT_HEADER = (
    "loan_account_number;customer_type;customer_id;loan_product_type;loan_status_code;"
    "loan_status_flag;days_past_due;final_maturity_date;total_installment_count;"
    "outstanding_installment_count;paid_installment_count;first_payment_date;"
    "original_loan_amount;outstanding_principal_balance;nominal_interest_rate;"
    "total_interest_amount;kkdf_rate;kkdf_amount;bsmv_rate;bsmv_amount;grace_period_months;"
    "installment_frequency;loan_start_date;loan_closing_date;customer_region_code;sector_code;"
    "internal_credit_rating;default_probability;risk_class;customer_segment;internal_rating;"
    "external_rating"
)
PAYMENT_HEADER = (
    "loan_account_number;installment_number;actual_payment_date;scheduled_payment_date;"
    "installment_amount;principal_component;interest_component;kkdf_component;bsmv_component;"
    "installment_status;remaining_principal;remaining_interest;remaining_kkdf;remaining_bsmv"
)
INSTALLMENTS_PER_LOAN = 2


@dataclass(frozen=True)
class Snapshot:
    credit: bytes
    payment: bytes
    loan_ids: tuple[str, ...]


def _csv(header: str, rows: list[str]) -> bytes:
    # The bank's real files are ';'-separated with CRLF line endings; mimic that.
    return ("\r\n".join([header, *rows]) + "\r\n").encode("utf-8")


def build_snapshot(
    loan_type: str, n_loans: int, *, id_prefix: str = "LOAN_", amount: int = 10000
) -> Snapshot:
    """n_loans loans with 2 installments each. `amount` lets tests tell tenants apart.

    `amount` must be even so the two principal halves add up exactly (no X016 WARNING).
    """
    if amount % 2:
        raise ValueError("amount must be even")
    credit_rows, payment_rows, ids = [], [], []
    half = amount // 2
    for i in range(1, n_loans + 1):
        loan = f"{id_prefix}{i:06d}"
        cust = f"CUST_{i:05d}"
        ids.append(loan)
        if loan_type == "RETAIL":
            credit_rows.append(
                f"{cust};I;{loan};A;0;20250301;2;1;1;20250201;{amount};{half};45.5;100.00;"
                f"15;15.00;15;15.00;0;1;20250101;;E;DISTRICT_A;PROVINCE_1;3;1200"
            )
        else:
            credit_rows.append(
                f"{loan};V;{cust};4;A;A;0;20250301;2;1;1;20250201;{amount};{half};30.25;100.00;"
                f"0;0;5;5.00;0;1;20250101;;REGION_1;4;3;0.0250;1;1;8;900"
            )
        # installment 1 paid, installment 2 open; components add up exactly.
        payment_rows.append(f"{loan};1;20250201;2025-02-01;{half};{half};0;0;0;K;0;0;0;0")
        payment_rows.append(f"{loan};2;;2025-03-01;{half};{half};0;0;0;A;{half};0;0;0")
    header = RETAIL_CREDIT_HEADER if loan_type == "RETAIL" else COMMERCIAL_CREDIT_HEADER
    return Snapshot(_csv(header, credit_rows), _csv(PAYMENT_HEADER, payment_rows), tuple(ids))


def make_invalid(snapshot: Snapshot) -> Snapshot:
    """Same snapshot plus two ERRORs on SEPARATE rows: an impossible calendar date (N003,
    caught by Rust) and an orphan payment with a valid date (X003, caught by SQL).

    NEDEN ayrı satırlar: per plan §4.4 a Rust ERROR rejects the snapshot at step C, before
    the SQL cross-file checks (step D5) run. So only N003 is guaranteed to be reported;
    X003 has its own dedicated test (test_validation.py::test_orphan_payment).
    """
    first_loan = snapshot.loan_ids[0]
    payment = (
        snapshot.payment.rstrip(b"\r\n")
        + (
            f"\r\n{first_loan};3;;20250230;100;100;0;0;0;A;100;0;0;0"
            "\r\nLOAN_ORPHAN_999;1;;20250401;100;100;0;0;0;A;100;0;0;0\r\n"
        ).encode()
    )
    return Snapshot(snapshot.credit, payment, snapshot.loan_ids)
