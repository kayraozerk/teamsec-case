"""Fast unit tests for scripts/profile_real_data.py on tiny synthetic CSVs (no DB, no real data)."""

import json
from decimal import Decimal
from pathlib import Path

from scripts.profile_real_data import Column, null_pct, parse_date, profile_type

CREDIT_COLS = (
    "loan_account_number customer_type customer_id loan_status_code days_past_due "
    "final_maturity_date total_installment_count outstanding_installment_count "
    "paid_installment_count first_payment_date original_loan_amount "
    "outstanding_principal_balance nominal_interest_rate kkdf_rate loan_start_date "
    "internal_rating external_rating"
).split()
PAYMENT_COLS = (
    "loan_account_number installment_number actual_payment_date scheduled_payment_date "
    "installment_amount principal_component interest_component kkdf_component bsmv_component "
    "installment_status remaining_principal remaining_interest remaining_kkdf remaining_bsmv"
).split()
CREDIT_DEFAULT = {
    "loan_account_number": "L1", "customer_type": "I", "customer_id": "C1",
    "loan_status_code": "A", "days_past_due": "0", "final_maturity_date": "20260101",
    "total_installment_count": "1", "outstanding_installment_count": "1",
    "paid_installment_count": "0", "first_payment_date": "20250201", "original_loan_amount": "100",
    "outstanding_principal_balance": "100", "nominal_interest_rate": "10", "kkdf_rate": "15",
    "loan_start_date": "20250101", "internal_rating": "1", "external_rating": "1",
}  # fmt: skip
PAYMENT_DEFAULT = {
    "loan_account_number": "L1", "installment_number": "1", "actual_payment_date": "",
    "scheduled_payment_date": "2025-02-01", "installment_amount": "100.00",
    "principal_component": "100.00", "interest_component": "0", "kkdf_component": "0",
    "bsmv_component": "0", "installment_status": "A", "remaining_principal": "100",
    "remaining_interest": "0", "remaining_kkdf": "0", "remaining_bsmv": "0",
}  # fmt: skip


def write_csv(path: Path, cols: list[str], defaults: dict, rows: list[dict]) -> None:
    lines = [";".join(cols)] + [";".join({**defaults, **r}[c] for c in cols) for r in rows]
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode())


def run(tmp_path: Path, credit: list[dict], payment: list[dict]) -> dict:
    write_csv(tmp_path / "retail_credit_masked.csv", CREDIT_COLS, CREDIT_DEFAULT, credit)
    write_csv(tmp_path / "retail_payment_plan_masked.csv", PAYMENT_COLS, PAYMENT_DEFAULT, payment)
    result, _, _ = profile_type(tmp_path, "RETAIL")
    return result


def column(values: list[str], name: str = "x") -> Column:
    col = Column(name)
    for value in values:
        col.add(value)
    return col


def test_x010_tolerance_boundary(tmp_path):
    # installment 100.00 vs components 99.99 (diff 0.01 -> ok), 99.98 (diff 0.02 -> counted)
    payment = [
        {"installment_number": "1", "principal_component": "99.99"},
        {"installment_number": "2", "principal_component": "99.98"},
    ]
    result = run(tmp_path, [{"total_installment_count": "2"}], payment)
    assert result["rules"]["X010"] == 1
    assert result["rules"]["X009"] == 0


def test_null_pct_has_no_integer_division():
    assert null_pct(1, 4) == "25.0000"
    assert column(["10", "20", "30", ""]).report()["null_pct"] == "25.0000"


def test_stddev_pop_matches_reference():
    stats = column(["10", "20", "30"]).report()["numeric"]
    assert stats["stddev_pop"] == "8.16"
    assert abs(Decimal(stats["stddev_pop_full"]) - Decimal("8.16496580927726")) < Decimal("1e-9")
    assert stats["avg"] == "20.0000"
    assert stats["sum"] == "60"


def test_categorical_tie_break_is_alphabetical():
    report = column(["b", "a", "b", "a", "c"], "cat").report()["categorical"]
    assert report == {"unique": 3, "most_frequent": "a", "most_frequent_count": 2}


def test_orphans_missing_plans_and_duplicates(tmp_path):
    credit = [{"loan_account_number": "L1"}, {"loan_account_number": "L2"}]
    payment = [
        {"loan_account_number": "L1", "installment_number": "1"},
        {"loan_account_number": "L1", "installment_number": "1"},
        {"loan_account_number": "L9", "installment_number": "1"},
    ]
    rules = run(tmp_path, credit, payment)["rules"]
    assert rules["orphan_payment_rows"] == 1
    assert rules["orphan_payment_loans"] == 1
    assert rules["loans_without_plan"] == 1
    assert rules["duplicate_loan_installment_keys"] == 1


def test_loan_level_rules(tmp_path):
    credit = [{"total_installment_count": "2", "paid_installment_count": "0"}]
    payment = [
        {"installment_number": "1", "scheduled_payment_date": "2025-02-01"},
        {"installment_number": "3", "scheduled_payment_date": "2025-02-01"},
    ]
    rules = run(tmp_path, credit, payment)["rules"]
    assert rules["X005"] == 1  # gap 1 -> 3
    assert rules["X007"] == 1  # 0 paid + 1 outstanding != 2
    assert rules["X016"] == 1  # plan principal 200 != 100
    assert rules["equal_consecutive_dates_loans"] == 1
    assert rules["X006"] == 0


def test_date_format_counting():
    col = column(["20250131", "2025-01-31", "31.01.2025", "2025-13-45", "", "garbage"], "d_date")
    report = col.report()
    assert report["formats"] == {"DD.MM.YYYY": 1, "YYYY-MM-DD": 1, "YYYYMMDD": 1}
    assert report["unparseable"] == 2
    assert report["empty"] == 1
    assert parse_date("31.01.2025")[1] == parse_date("20250131")[1]


def test_output_is_json_serialisable_and_deterministic(tmp_path):
    first = json.dumps(run(tmp_path, [{}], [{}]), sort_keys=True)
    assert first == json.dumps(run(tmp_path, [{}], [{}]), sort_keys=True)
