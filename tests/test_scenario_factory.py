"""Guards for the synthetic scenario data: if the factory drifts, scenarios lie."""

import csv
import io
from decimal import Decimal

from tests.scenarios.factory import build_snapshot, make_invalid


def _rows(data: bytes) -> list[dict]:
    return list(csv.DictReader(io.StringIO(data.decode()), delimiter=";"))


def test_counts_and_unique_ids():
    snap = build_snapshot("COMMERCIAL", 7, id_prefix="LOAN_T")
    credit, payment = _rows(snap.credit), _rows(snap.payment)
    assert len(credit) == 7 and len(payment) == 14
    assert len({r["loan_account_number"] for r in credit}) == 7
    assert {r["loan_account_number"] for r in payment} == set(snap.loan_ids)


def test_rows_are_arithmetically_consistent():
    # Valid snapshots should not even produce WARNINGs for the arithmetic rules.
    for loan_type in ("RETAIL", "COMMERCIAL"):
        snap = build_snapshot(loan_type, 3)
        for r in _rows(snap.credit):
            assert int(r["paid_installment_count"]) + int(
                r["outstanding_installment_count"]
            ) == int(r["total_installment_count"])
        for r in _rows(snap.payment):
            parts = sum(
                Decimal(r[c])
                for c in ("principal_component", "interest_component", "kkdf_component")
            ) + Decimal(r["bsmv_component"])
            assert parts == Decimal(r["installment_amount"])


def test_crlf_and_semicolon_like_the_bank():
    snap = build_snapshot("RETAIL", 1)
    assert b"\r\n" in snap.credit and b";" in snap.credit.splitlines()[0]


def test_invalid_variant_adds_bad_date_and_orphan_on_separate_rows():
    invalid = make_invalid(build_snapshot("RETAIL", 2))
    bad_date, orphan = _rows(invalid.payment)[-2:]
    assert bad_date["scheduled_payment_date"] == "20250230"
    assert bad_date["loan_account_number"] == "LOAN_000001"  # not an orphan
    assert orphan["loan_account_number"] == "LOAN_ORPHAN_999"
    assert orphan["scheduled_payment_date"] == "20250401"  # valid date


def test_odd_amount_rejected():
    import pytest

    with pytest.raises(ValueError):
        build_snapshot("RETAIL", 1, amount=11111)
