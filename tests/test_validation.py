"""WP09a: cross-row and cross-file rules on staging (plan §3.5 X-rules, VA-04, VA-05, VA-07)."""

import dataclasses

import pytest

from adapter import warehouse
from adapter.contract import Rule, load_contract
from adapter.findings import Finding, limit_samples, rust_findings
from adapter.models import FactLoan, ValidationSummary
from adapter.warehouse import RejectSnapshot, publish, record_rejection
from scripts.check_rust_real import resolve_binary
from tests.publish_helpers import (
    CLEAN,
    loan,
    normalize,
    plan,
    publish_rows,
    running_job,
    slot_state,
)
from tests.scenarios.factory import build_snapshot

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
]
needs_binary = pytest.mark.skipif(
    resolve_binary() is None, reason="loan-normalizer binary not built"
)


def _rejected(tmp_path, loans, installments, version=1, **kwargs) -> dict[str, Finding]:
    """Publish must raise RejectSnapshot; returns the report as {rule id: finding}."""
    with pytest.raises(RejectSnapshot) as rejected:
        publish_rows(tmp_path, version, loans, installments, **kwargs)
    return {f.rule_id: f for f in rejected.value.report}


def _accepted(tmp_path, loans, installments, **kwargs) -> dict[str, Finding]:
    result = publish_rows(tmp_path, 1, loans, installments, **kwargs)
    assert slot_state().active_version == 1
    return {f.rule_id: f for f in result.report}


def _with_rule(rule_id: str, severity: str, **params):
    """The real contract with one rule changed, as if fields.toml had been edited."""
    contract = load_contract()
    rules = contract.rules | {rule_id: Rule(rule_id, severity, params)}
    return dataclasses.replace(contract, rules=rules)


def _sample(row, field, value):
    return [{"row": row, "field": field, "value": value}]


def test_clean_snapshot_has_no_findings(tmp_path):
    assert _accepted(tmp_path, [loan("L1"), loan("L2")], plan("L1") + plan("L2")) == {}


# ---- ERROR rules -----------------------------------------------------------------------------
def test_duplicate_loan(tmp_path):
    found = _rejected(tmp_path, [loan("L1"), loan("L2"), loan("L1")], plan("L1") + plan("L2"))
    assert (found["X001"].severity, found["X001"].file, found["X001"].count) == (
        "ERROR",
        "credit",
        1,
    )
    assert found["X001"].samples == _sample(3, "loan_account_number", "L1")


def test_duplicate_installment(tmp_path):
    found = _rejected(tmp_path, [loan("L1")], plan("L1", [1, 2, 2]))
    assert (found["X002"].severity, found["X002"].file, found["X002"].count) == (
        "ERROR",
        "payment",
        1,
    )
    assert found["X002"].samples == _sample(3, "installment_number", "L1 #2")


def test_same_installment_number_in_two_loans_is_fine(tmp_path):
    assert "X002" not in _accepted(tmp_path, [loan("L1"), loan("L2")], plan("L1") + plan("L2"))


def test_orphan_payment(tmp_path):
    found = _rejected(tmp_path, [loan("L1")], plan("L1") + plan("GHOST"))
    assert (found["X003"].severity, found["X003"].count) == ("ERROR", 2)
    assert found["X003"].samples[0] == _sample(3, "loan_account_number", "GHOST")[0]


# The three tests below: the loan exists in the warehouse, but not in THIS snapshot.
def test_payment_cannot_match_old_snapshot(tmp_path):
    publish_rows(tmp_path, 1, [loan("GONE")], plan("GONE"))
    found = _rejected(tmp_path, [loan("L1")], plan("L1") + plan("GONE"), version=2)
    assert found["X003"].count == 2


def test_payment_cannot_match_other_tenant(tmp_path):
    publish_rows(tmp_path, 1, [loan("THEIRS")], plan("THEIRS"), tenant="BANK002")
    found = _rejected(tmp_path, [loan("L1")], plan("L1") + plan("THEIRS"))
    assert found["X003"].count == 2


def test_payment_cannot_match_other_loan_type(tmp_path):
    publish_rows(tmp_path, 1, [loan("BUSINESS")], plan("BUSINESS"), loan_type="COMMERCIAL")
    found = _rejected(tmp_path, [loan("L1")], plan("L1") + plan("BUSINESS"))
    assert found["X003"].count == 2


def test_many_duplicate_loans_are_rejected_quickly(tmp_path, monkeypatch):
    """20k copies of one loan x 20k payments: X014 alone would join 400 million pairs."""
    monkeypatch.setattr(warehouse, "STATEMENT_TIMEOUT", "3s")
    n = 20_000
    payments = plan("L1", [1]) * n + plan("GHOST", [1])
    for number, row in enumerate(payments, start=1):
        payments[number - 1] = row | {"installment_number": number}
    # The start date is after the plan date and the total is wrong: X014 and X006 would report.
    found = _rejected(tmp_path, [loan("L1", loan_start_date="2025-06-01")] * n, payments)
    assert {rule: f.count for rule, f in found.items()} == {"X001": n - 1, "X003": 1}


def test_duplicate_payments_do_not_hide_other_rules(tmp_path):
    """X002 alone skips nothing: every payment still has at most one loan."""
    late_start = loan("L1", loan_start_date="2025-02-02")
    found = _rejected(tmp_path, [late_start], plan("L1", [1, 2, 2]))
    assert {rule: f.count for rule, f in found.items()} == {
        "X002": 1,
        "X006": 1,
        "X014": 1,
        "X016": 1,
    }


# ---- WARNING rules: reported, but the snapshot goes live -----------------------------------------
def test_loan_without_plan_is_warning(tmp_path):
    found = _accepted(tmp_path, [loan("L1"), loan("L2")], plan("L1"))
    assert set(found) == {"X004"}  # and not X006 / X012 / X016 for the same loan
    assert (found["X004"].severity, found["X004"].count) == ("WARNING", 1)
    assert found["X004"].samples == _sample(2, "loan_account_number", "L2")
    saved = ValidationSummary.unscoped.get()
    assert (saved.rule_id, saved.severity, saved.count) == ("X004", "WARNING", 1)


@pytest.mark.parametrize(
    ("rule", "loan_changes", "installments", "sample"),
    [
        (
            "X005",
            {"total_installment_count": 2, "final_maturity_date": "2025-04-01"},
            plan("L1", [1, 3]),
            _sample(1, "installment_number", "L1: 2 numbers in 1..3"),
        ),
        (
            "X006",
            {"total_installment_count": 3},
            plan("L1"),
            _sample(1, "total_installment_count", "L1: 2!=3"),
        ),
        (
            "X012",
            {"first_payment_date": "2025-01-15"},
            plan("L1"),
            _sample(1, "first_payment_date", "L1: 2025-02-01!=2025-01-15"),
        ),
        (
            "X013",
            {"final_maturity_date": "2025-02-28"},
            plan("L1"),
            _sample(1, "final_maturity_date", "L1: 2025-03-01>2025-02-28"),
        ),
        (
            "X014",
            {"loan_start_date": "2025-02-02"},
            plan("L1"),
            _sample(1, "scheduled_payment_date", "L1 #1: 2025-02-01<2025-02-02"),
        ),
        (
            "X016",
            {"original_loan_amount": "1000.01"},
            plan("L1"),
            _sample(1, "original_loan_amount", "L1: 1000.00!=1000.01"),
        ),
    ],
)
def test_warning_rules(tmp_path, rule, loan_changes, installments, sample):
    # L0 is clean and shares nothing with L1: only L1 may be reported.
    loans = [loan("L1", **loan_changes), loan("L0")]
    found = _accepted(tmp_path, loans, installments + plan("L0"))
    assert set(found) == {rule}
    assert (found[rule].severity, found[rule].count) == ("WARNING", 1)
    assert found[rule].samples == sample


# ---- the contract decides ----------------------------------------------------------------------
def test_severity_comes_from_contract(tmp_path):
    rows = ([loan("L1"), loan("L2")], plan("L1"))  # X004: WARNING in fields.toml
    job = running_job("BANK001", "RETAIL")
    found = _rejected(tmp_path, *rows, contract=_with_rule("X004", "ERROR"), job=job)
    assert found["X004"].severity == "ERROR" and FactLoan.unscoped.count() == 0
    found = _accepted(tmp_path, *rows, job=job)
    assert found["X004"].severity == "WARNING" and FactLoan.unscoped.count() == 2


@pytest.mark.parametrize(("tolerance", "reported"), [("0", True), ("0.01", False)])
def test_x016_tolerance_comes_from_contract(tmp_path, tolerance, reported):
    contract = _with_rule("X016", "WARNING", tolerance=tolerance)
    off_by_one_kurus = [loan("L1", original_loan_amount="1000.01")]
    found = _accepted(tmp_path, off_by_one_kurus, plan("L1"), contract=contract)
    assert ("X016" in found) is reported


# ---- the report -------------------------------------------------------------------------------
def test_rust_and_sql_warnings_are_merged(tmp_path):
    rust = {
        "counts": {"X010": 7, "N002": 4},
        "severities": {"X010": "WARNING", "N002": "FIX"},
        "samples": {"X010": [{"row": 1, "field": "installment_amount", "value": "1!=2"}]},
    }
    _accepted(tmp_path, [loan("L1"), loan("L2")], plan("L1"), rust_reports=(CLEAN, rust))
    saved = ValidationSummary.unscoped.values_list("rule_id", "severity", "file", "count")
    assert set(saved) == {
        ("X004", "WARNING", "credit", 1),
        ("X010", "WARNING", "payment", 7),
        ("N002", "FIX", "payment", 4),
    }
    assert ValidationSummary.unscoped.get(rule_id="X010").samples == rust["samples"]["X010"]


def test_rust_error_is_never_published(tmp_path):
    """Defence in depth: the caller stops at exit code 2, publish() would refuse anyway."""
    rust = {"counts": {"N003": 1}, "severities": {"N003": "ERROR"}, "samples": {}}
    assert "N003" in _rejected(tmp_path, [loan("L1")], plan("L1"), rust_reports=(rust, CLEAN))


def test_rejected_report_persists_after_rollback(tmp_path):
    job = running_job("BANK001", "RETAIL")
    found = _rejected(tmp_path, [loan("L1")], plan("L1") + plan("GHOST"), job=job)
    assert ValidationSummary.unscoped.count() == 0
    record_rejection(job, "BANK001", "RETAIL", 1, list(found.values()))
    assert ValidationSummary.unscoped.get(rule_id="X003").count == 2
    assert slot_state().active_version is None


def test_samples_are_bounded(tmp_path):
    found = _rejected(tmp_path, [loan("L1")], plan("L1") + plan("GHOST", range(1, 12)) * 3)
    assert found["X003"].count == 33  # the count is complete
    assert [s["row"] for s in found["X003"].samples] == list(range(3, 13))  # first 10 rows


def test_total_samples_are_bounded_and_errors_go_first():
    contract = load_contract()
    rows = [{"row": i, "field": "f", "value": "v"} for i in range(10)]
    many = [Finding(f"A{i:03d}", "WARNING", "credit", 10, rows) for i in range(30)]
    limited = limit_samples([*many, Finding("X003", "ERROR", "payment", 10, rows)], contract)
    assert limited[0].rule_id == "X003" and len(limited[0].samples) == 10
    assert sum(len(f.samples) for f in limited) == contract.meta["max_samples_total"]
    assert len(limited) == 31 and all(f.count == 10 for f in limited)  # no rule disappears


def test_samples_of_one_rule_are_shared_by_both_files():
    contract = load_contract()
    rows = [{"row": i, "field": "f", "value": "v"} for i in range(7)]
    both = [Finding("V004", "ERROR", file, 50, rows) for file in ("payment", "credit")]
    limited = limit_samples(both, contract)
    assert [(f.file, f.count, len(f.samples)) for f in limited] == [
        ("credit", 50, 7),
        ("payment", 50, 3),
    ]


# NUL is legal UTF-8, so it gets through Rust into the report; jsonb cannot store it.
@needs_binary
def test_rejection_with_nul_in_a_cell_is_stored(tmp_path):
    snapshot = build_snapshot("RETAIL", 1)
    broken = snapshot.credit.replace(b";10000;", b";1\x000;")
    assert broken != snapshot.credit
    _, reports = normalize(tmp_path, "RETAIL", broken, snapshot.payment)
    job = running_job("BANK001", "RETAIL")
    record_rejection(job, "BANK001", "RETAIL", 1, rust_findings(reports))

    saved = ValidationSummary.unscoped.get(job=job, severity="ERROR")
    assert saved.samples == _sample(1, "original_loan_amount", "1\\x000")
    job.refresh_from_db()
    assert (job.status, slot_state().last_processed_version) == ("REJECTED", 1)


@needs_binary
def test_publish_with_nul_in_an_extra_column_name(tmp_path):
    snapshot = build_snapshot("RETAIL", 1)
    header, row, end = snapshot.credit.split(b"\r\n")
    credit = b"\r\n".join([header + b";ex\0tra", row + b";1", end])
    outputs, reports = normalize(tmp_path, "RETAIL", credit, snapshot.payment)
    publish(running_job("BANK001", "RETAIL"), "BANK001", "RETAIL", 1, *outputs, reports)

    assert slot_state().active_version == 1
    saved = ValidationSummary.unscoped.get(rule_id="F012")
    assert saved.samples == _sample(0, "ex\\x00tra", "extra column ignored")


def test_rust_findings_need_both_reports():
    with pytest.raises(ValueError, match="shorter"):
        rust_findings([CLEAN])
