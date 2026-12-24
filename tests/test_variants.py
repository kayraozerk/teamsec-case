"""WP13: messy but valid data loads exactly like clean data; broken data is refused.

The snapshots come from scripts/generate_large_dataset.py (small here) and are rewritten by
scripts/make_variants.py. They take the real way: bank over HTTP -> job -> Rust -> PostgreSQL.
"""

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from adapter.bank_client import BankClient
from adapter.contract import LOAN_TYPES
from adapter.models import FactLoan, ValidationSummary
from scripts.check_rust_real import FILES, missing_inputs, resolve_binary
from scripts.generate_large_dataset import generate
from scripts.make_variants import (
    BROKEN_CELLS,
    make_broken_cells,
    make_broken_links,
    make_isolation,
    make_messy,
    snapshot_in,
)
from tests.publish_helpers import slot_contents, slot_state
from tests.scenarios.factory import Snapshot
from tests.sync_helpers import KEYS, run_new_job, running_bank, upload

ROOT = Path(__file__).resolve().parent.parent
REAL_DATA = ROOT / "data" / "raw"

# The contract's FIX and WARNING rules that only a messy file can trigger.
# NEDEN not N002, N006 and N008: the clean files have them too (20240115, 18.5, K).
MESSY_ONLY_RULES = {"F004", "F007", "F011", "F012", "N001", "N004", "N005"}

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]


@pytest.fixture
def load(tmp_path):
    """load(snapshot paths, loan_type) -> the finished job, through the real bank."""
    with running_bank(tmp_path / "bank") as url:
        bank = BankClient(url, KEYS)

        def load(files, loan_type="RETAIL"):
            content = {kind: path.read_bytes() for kind, path in files.items()}
            upload(url, Snapshot(**content, loan_ids=()), loan_type=loan_type)
            return run_new_job(bank, slot=("BANK001", loan_type))

        yield load
        bank.close()


def _clean(tmp_path, loan_type="RETAIL", target_bytes=60_000):
    generate(tmp_path / "clean", loan_type, target_bytes)
    return snapshot_in(tmp_path / "clean")


def _rule_counts(job, severity=None):
    rows = ValidationSummary.unscoped.filter(job=job)
    rows = rows.filter(severity=severity) if severity else rows
    return {(row.file, row.rule_id): row.count for row in rows}


def _values(loan_type):
    """Everything the warehouse holds for the slot, except what names the snapshot itself."""
    contents = slot_contents(loan_type=loan_type)
    # batch_job_id and source_version are the last two columns of dw_fact_loan (0002).
    loans = [row[:-2] for row in contents["dw_fact_loan"]]
    # snapshot_version, computed_at, extra are the last three of dw_field_profile.
    profile = [(*row[:-3], row[-1]) for row in contents["dw_field_profile"]]
    return {"loans": loans, "installments": contents["dw_fact_installment"], "profile": profile}


def _loan_amounts(loan_type):
    loans = FactLoan.objects.for_tenant("BANK001").filter(loan_type=loan_type)
    columns = ("loan_account_number", "original_loan_amount")
    return dict(loans.order_by("loan_account_number").values_list(*columns))


def _assert_messy_equals_clean(load, clean, loan_type, tmp_path):
    assert load(clean, loan_type).status == "SUCCEEDED"
    wanted = _values(loan_type)
    assert all(wanted.values())  # NEDEN: two empty warehouses would be equal too

    job = load(make_messy(clean, loan_type, tmp_path / "messy"), loan_type)
    assert job.status == "SUCCEEDED", _rule_counts(job, "ERROR")
    assert slot_state(loan_type=loan_type).active_version == 2  # the messy file really is live
    got = _values(loan_type)
    for table, rows in wanted.items():
        different = [pair for pair in zip(rows, got[table], strict=True) if pair[0] != pair[1]]
        assert different[:3] == [], table
    # The messy forms were really in the file: every rule for them has counted something.
    assert {rule for _, rule in _rule_counts(job)} >= MESSY_ONLY_RULES


@pytest.mark.parametrize("loan_type", LOAN_TYPES)
def test_messy_valid_equals_clean(load, tmp_path, loan_type):
    _assert_messy_equals_clean(load, _clean(tmp_path, loan_type), loan_type, tmp_path)


@pytest.mark.realdata
@pytest.mark.skipif(bool(missing_inputs(REAL_DATA)), reason="data/raw CSVs missing")
@pytest.mark.parametrize("loan_type", LOAN_TYPES)
def test_messy_real_data_equals_clean(load, tmp_path, loan_type):
    names = {kind: name.format(t=loan_type.lower()) for kind, name in FILES.items()}
    clean = {kind: REAL_DATA / name for kind, name in names.items()}
    _assert_messy_equals_clean(load, clean, loan_type, tmp_path)


def test_broken_cells_are_reported_by_their_rules(load, tmp_path):
    clean = _clean(tmp_path)
    assert load(clean).status == "SUCCEEDED"
    before = slot_contents()

    job = load(make_broken_cells(clean, tmp_path / "cells"))
    assert job.status == "REJECTED"
    expected = {}
    for file, _, _, rule in BROKEN_CELLS:
        expected[file, rule] = expected.get((file, rule), 0) + 1
    assert _rule_counts(job, "ERROR") == expected
    assert slot_contents() == before


def test_broken_links_are_reported_by_their_rules(load, tmp_path):
    clean = _clean(tmp_path)
    assert load(clean).status == "SUCCEEDED"
    before = slot_contents()

    broken, expected = make_broken_links(clean, tmp_path / "links")
    job = load(broken)
    assert job.status == "REJECTED"
    assert expected["X003"] > 1
    assert {rule: n for (_, rule), n in _rule_counts(job, "ERROR").items()} == expected
    assert slot_contents() == before


def test_isolation_variant_has_the_same_keys_and_other_amounts(load, tmp_path):
    files = make_isolation(_clean(tmp_path), "RETAIL", tmp_path / "isolation")
    keys, amounts = [], []
    for snapshot in files.values():
        job = load(snapshot)
        assert (job.status, _rule_counts(job, "ERROR")) == ("SUCCEEDED", {})
        assert _rule_counts(job, "WARNING") == {}  # the amounts still fit together
        amount_by_loan = _loan_amounts("RETAIL")
        keys.append(list(amount_by_loan))
        amounts.append(list(amount_by_loan.values()))
    assert keys[0] == keys[1] == keys[2]
    first = amounts[0]
    assert amounts == [first, [a * Decimal(2) for a in first], [a * Decimal(3) for a in first]]


def _files(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*.csv")}


def test_same_seed_gives_identical_bytes(tmp_path):
    """Two separate processes, because the order of a set differs only between processes."""
    results = []
    for run, hash_seed in (("a", "1"), ("b", "2")):
        folder = tmp_path / run
        environ = os.environ | {"PYTHONHASHSEED": hash_seed}

        def script(name, *args, environ=environ):
            command = [sys.executable, "-m", f"scripts.{name}", *map(str, args)]
            subprocess.run(command, cwd=ROOT, env=environ, check=True, capture_output=True)  # noqa: S603

        script("generate_large_dataset", "--target-bytes", 30_000, "--out-dir", folder / "clean")
        clean = ("--credit", folder / "clean/credit.csv", "--payment", folder / "clean/payment.csv")
        for mode in ("messy", "invalid", "isolation"):
            script("make_variants", "--mode", mode, *clean, "--out-dir", folder / mode)
        results.append(_files(folder))
    assert len(results[0]) == 2 + 2 + 4 + 6
    assert results[0] == results[1]

    make_messy(snapshot_in(tmp_path / "a/clean"), "RETAIL", tmp_path / "other", seed=7)
    assert _files(tmp_path / "other")["credit.csv"] != results[0]["messy/credit.csv"]


@pytest.mark.parametrize("loan_type", LOAN_TYPES)
def test_generated_dataset_is_valid_and_its_totals_are_right(load, tmp_path, loan_type):
    totals = generate(tmp_path / "g", loan_type, 60_000)
    files = snapshot_in(tmp_path / "g")
    assert 60_000 <= totals.payment_bytes == files["payment"].stat().st_size < 62_000
    assert totals.credit_bytes == files["credit"].stat().st_size

    job = load(files, loan_type)
    assert job.status == "SUCCEEDED"
    assert {row.severity for row in ValidationSummary.unscoped.filter(job=job)} == {"FIX"}
    assert job.counts == {"credit": totals.loans, "payment": totals.installments}
    amounts = _loan_amounts(loan_type)
    assert len(amounts) == totals.loans
    assert sum(amounts.values()) == Decimal(totals.loan_amount)


def test_generator_prints_its_totals(tmp_path, capsys, monkeypatch):
    from scripts import generate_large_dataset

    arguments = ["x", "--target-bytes", "1000", "--out-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", arguments)
    generate_large_dataset.main()
    totals = json.loads(capsys.readouterr().out)
    assert totals["payment_bytes"] == (tmp_path / "payment.csv").stat().st_size
