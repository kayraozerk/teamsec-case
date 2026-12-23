"""Guard (VA-08, AGENTS.md rule 4): the 4 real CSVs go live with zero ERRORs.

Rust output of the real files -> publish(). Every expected number comes from
tests/fixtures/expected_real.json, which an independent pure-Python script measured.
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import connection

from adapter.checks import CHECKS
from adapter.contract import load_contract
from adapter.warehouse import publish
from scripts.check_rust_real import EXPECTED, missing_inputs, resolve_binary, run_one
from tests.publish_helpers import running_job

DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "raw"
BINARY = resolve_binary()
FACTS = {"credit": "dw_fact_loan", "payment": "dw_fact_installment"}
# SQL rule -> its name in expected_real.json.
# NEDEN written out, not read from CHECKS: a rule deleted from the code must fail this test.
SQL_RULES = {
    "X001": "duplicate_loan_keys",
    "X002": "duplicate_loan_installment_keys",
    "X003": "orphan_payment_rows",
    "X004": "loans_without_plan",
    "X005": "X005",
    "X006": "X006",
    "X012": "X012",
    "X013": "X013",
    "X014": "X014",
    "X016": "X016",
}

pytestmark = [
    pytest.mark.realdata,
    pytest.mark.skipif(bool(missing_inputs(DATA_DIR)), reason="data/raw CSVs missing"),
    pytest.mark.skipif(BINARY is None, reason="loan-normalizer binary not built"),
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
]


@pytest.mark.parametrize("loan_type", ["RETAIL", "COMMERCIAL"])
def test_real_dataset_loads_with_zero_errors(tmp_path, loan_type):
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))["types"][loan_type]
    outputs, reports = [], []
    for kind in ("credit", "payment"):
        assert run_one(BINARY, DATA_DIR, loan_type, kind, tmp_path)["exit_code"] == 0
        outputs.append(tmp_path / f"{loan_type}-{kind}.csv")
        reports.append(json.loads((tmp_path / f"{loan_type}-{kind}.json").read_text()))

    result = publish(running_job("BANK001", loan_type), "BANK001", loan_type, 1, *outputs, reports)

    assert [f for f in result.report if f.severity == "ERROR"] == []
    assert result.row_counts == {k: expected["files"][k]["rows"] for k in FACTS}
    counts = {f.rule_id: f.count for f in result.report}
    # NEDEN: most expected counts are 0, and a rule that no longer runs also "finds" 0.
    assert {check.rule_id for check in CHECKS} == set(SQL_RULES)
    actual = {rule: counts.get(rule, 0) for rule in SQL_RULES}
    wanted = {rule: expected["rules"][name] for rule, name in SQL_RULES.items()}
    print(f"\n{loan_type} SQL rules: {actual}")
    assert actual == wanted

    # NEDEN also the sums: row counts would not notice two swapped or rounded money columns.
    for kind, table in FACTS.items():
        for f in load_contract().fields_for(loan_type, kind):
            if f.type == "money":
                with connection.cursor() as cur:
                    cur.execute(f"SELECT SUM({f.column}) FROM {table}")  # noqa: S608
                    total = cur.fetchone()[0]
                assert total == Decimal(
                    expected["files"][kind]["columns"][f.name]["numeric"]["sum"]
                ), f"{kind}.{f.name}"
