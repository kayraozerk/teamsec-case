"""WP09c: profiling metrics, null ratio, scoping and the metric registry (PR-01..PR-03, K32)."""

import itertools
from decimal import Decimal

import pytest
from django.db import connection
from psycopg import sql

from adapter import profiling
from adapter.contract import Contract, Field
from adapter.profiling import (
    Metric,
    compute_profiles,
    read_profiles,
    replace_profiles,
)

pytestmark = pytest.mark.django_db
_ids = itertools.count()


def _field(name, ftype, profile):
    return Field(name=name, type=ftype, required=False, profile=profile, column=name)


def _contract(credit, payment=None):
    payment = payment or (_field("pid", "id", "id"),)
    fields = {}
    for lt in ("RETAIL", "COMMERCIAL"):
        fields[(lt, "credit")] = tuple(credit)
        fields[(lt, "payment")] = tuple(payment)
    return Contract(meta={}, rules={}, enums={}, bools={}, fields=fields)


def _temp(cur, coldef, values, columns="v"):
    """TEMP table with the given column definition and rows (a list of tuples)."""
    name = f"t_prof_{next(_ids)}"
    ident = sql.Identifier(name)
    cur.execute(sql.SQL("CREATE TEMP TABLE {} ({}) ON COMMIT DROP").format(ident, sql.SQL(coldef)))
    insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})")
    for row in values:
        marks = sql.SQL(", ").join([sql.Placeholder()] * len(row))
        cur.execute(insert.format(ident, sql.SQL(columns), marks), list(row))
    return ident


def _one(values, ftype="money", profile="numeric", coldef="v numeric(20,2)"):
    """Profile a single-column credit table; returns that field's metrics dict."""
    with connection.cursor() as cur:
        credit = _temp(cur, coldef, [(v,) for v in values])
        payment = _temp(cur, "pid text", [("p1",)], "pid")
        rows = compute_profiles(
            cur, _contract([_field("v", ftype, profile)]), "RETAIL", credit, payment
        )
    return next(r for r in rows if r.dataset == "credit").metrics


def test_numeric_stats_fixture():
    m = _one([10, 20, 30])
    assert (m["min"], m["max"], m["avg"]) == ("10.00", "30.00", Decimal("20"))
    assert abs(m["stddev_pop"] - Decimal("8.16496580927726")) < Decimal("1e-12")
    assert profiling._quant(m["stddev_pop"], 2) == "8.16"


def test_categorical_mode_tiebreak():
    m = _one(["b", "a", "b", "a", "c"], "text", "categorical", "v text")
    assert (m["most_frequent"], m["most_frequent_count"], m["unique_count"]) == ("a", 2, 3)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([10, 20, 30, None], "25.0000"),
        ([None, None], "100.0000"),
        ([0, 10], "0.0000"),
    ],
)
def test_null_ratio_no_integer_division(values, expected):
    assert str(_one(values)["null_pct"]) == expected


def test_empty_string_is_missing():
    m = _one(["x", "", None, "x"], "text", "categorical", "v text")
    assert (m["null_count"], m["unique_count"], m["null_pct"]) == (2, 1, Decimal("50.0000"))


def test_zero_is_not_missing():
    m = _one([0, 0, 5])
    assert m["null_count"] == 0 and m["min"] == "0.00"


def test_false_is_not_missing():
    m = _one([False, True, False], "bool", "categorical", "v boolean")
    assert (m["null_count"], m["unique_count"], m["most_frequent"]) == (0, 2, "false")


def test_all_null_field():
    m = _one([None, None, None])
    assert m["min"] is m["max"] is m["avg"] is m["stddev_pop"] is None
    assert m["null_pct"] == Decimal("100.0000")
    c = _one([None, None], "text", "categorical", "v text")
    assert c["most_frequent"] is None and c["unique_count"] == 0


def test_credit_and_payment_profiled_separately():
    with connection.cursor() as cur:
        credit = _temp(cur, "v integer", [(1,), (2,)])
        payment = _temp(cur, "v integer", [(i,) for i in range(5)])
        f = _field("v", "int", "numeric")
        rows = compute_profiles(cur, _contract([f], [f]), "RETAIL", credit, payment)
    counts = {r.dataset: r.metrics["row_count"] for r in rows}
    assert counts == {"credit": 2, "payment": 5}


def test_id_fields_only_unique_and_null():
    m = _one(["a", "a", "b", None], "id", "id", "v text")
    assert set(m) == {"row_count", "null_count", "null_pct", "unique_count"}
    assert m["unique_count"] == 2


def _seed_rows(cur, tenant, loan_type, version):
    contract = _contract([_field("v", "int", "numeric")])
    credit = _temp(cur, "v integer", [(1,), (3,)])
    payment = _temp(cur, "pid text", [("p",)], "pid")
    rows = compute_profiles(cur, contract, loan_type, credit, payment)
    replace_profiles(cur, tenant, loan_type, version, rows)
    return contract


def _stored(cur, tenant, loan_type):
    cur.execute(
        "SELECT dataset, field, snapshot_version FROM dw_field_profile "
        "WHERE tenant_id = %s AND loan_type = %s ORDER BY 1, 2",
        [tenant, loan_type],
    )
    return cur.fetchall()


def test_replace_profiles_scoped_to_slot():
    with connection.cursor() as cur:
        for tenant, lt in [("BANK001", "RETAIL"), ("BANK001", "COMMERCIAL"), ("BANK002", "RETAIL")]:
            _seed_rows(cur, tenant, lt, 1)
        _seed_rows(cur, "BANK001", "RETAIL", 2)  # replace, not append
        assert _stored(cur, "BANK001", "RETAIL") == [("credit", "v", 2), ("payment", "pid", 2)]
        assert _stored(cur, "BANK001", "COMMERCIAL") == [("credit", "v", 1), ("payment", "pid", 1)]
        assert _stored(cur, "BANK002", "RETAIL") == [("credit", "v", 1), ("payment", "pid", 1)]


def test_read_profiles_shape():
    credit_fields = [
        _field("amount", "money", "numeric"),
        _field("kind", "text", "categorical"),
        _field("closed", "date", "date"),
    ]
    contract = _contract(credit_fields)
    with connection.cursor() as cur:
        credit = _temp(
            cur,
            "amount numeric(20,2), kind text, closed date",
            [(460, "I", None), (286930, "I", None), (10, "T", None)],
            "amount, kind, closed",
        )
        payment = _temp(cur, "pid text", [("p1",)], "pid")
        rows = compute_profiles(cur, contract, "RETAIL", credit, payment)
        replace_profiles(cur, "BANK001", "RETAIL", 7, rows)
    out = read_profiles("BANK001", "RETAIL", contract)
    assert set(out) == {"tenant_id", "loan_type", "snapshot_version", "computed_at", "datasets"}
    assert out["snapshot_version"] == 7 and set(out["datasets"]) == {"credit", "payment"}
    credit_ds = out["datasets"]["credit"]
    assert credit_ds["row_count"] == 3
    assert credit_ds["fields"]["amount"] == {
        "kind": "numeric",
        "min": "10.00",
        "max": "286930.00",
        "avg": "95800.00",
        "stddev_pop": "135149.44",
        "null_pct": "0.0000",
    }
    assert credit_ds["fields"]["kind"] == {
        "kind": "categorical",
        "unique_count": 2,
        "most_frequent": "I",
        "most_frequent_count": 2,
        "null_pct": "0.0000",
    }
    assert credit_ds["fields"]["closed"] == {
        "kind": "date",
        "min": None,
        "max": None,
        "null_pct": "100.0000",
    }
    assert out["datasets"]["payment"]["fields"]["pid"]["kind"] == "id"


def test_registry_is_extensible(monkeypatch):
    # NEDEN: "add median" is one registry entry, no other code change.
    median = Metric(("median",), "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {c})")
    monkeypatch.setitem(profiling.REGISTRY, "numeric", profiling.REGISTRY["numeric"] + (median,))
    m = _one([10, 20, 60])
    assert m["median"] == 20 and m["avg"] == Decimal("30")


def test_new_registry_metric_is_stored_and_served(monkeypatch):
    """End to end: the new metric reaches /api/profiling's data via `extra`."""
    median = Metric(("median",), "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {c})")
    monkeypatch.setitem(profiling.REGISTRY, "numeric", profiling.REGISTRY["numeric"] + (median,))
    contract = _contract([_field("amount", "money", "numeric")])
    with connection.cursor() as cur:
        credit = _temp(cur, "amount numeric(20,2)", [(10,), (20,), (60,)], "amount")
        payment = _temp(cur, "pid text", [("p1",)], "pid")
        replace_profiles(
            cur, "BANK001", "RETAIL", 3, compute_profiles(cur, contract, "RETAIL", credit, payment)
        )
    out = read_profiles("BANK001", "RETAIL", contract)
    assert out["datasets"]["credit"]["fields"]["amount"]["median"] == "20.00"


def test_real_contract_columns_exist_in_warehouse():
    """Every contract column is profilable on dw_fact_* (empty slot: zero rows, 0% missing)."""
    from adapter.contract import load_contract

    with connection.cursor() as cur:
        for lt in ("RETAIL", "COMMERCIAL"):
            rows = compute_profiles(
                cur,
                load_contract(),
                lt,
                sql.Identifier("dw_fact_loan"),
                sql.Identifier("dw_fact_installment"),
                scope=("BANK001", lt),
            )
            assert rows and all(r.metrics["row_count"] == 0 for r in rows)


def test_quantization_half_up_and_fixed_point():
    assert profiling._quant(Decimal("1.005"), 2) == "1.01"
    assert profiling._quant(Decimal("0"), 10) == "0.0000000000"


def test_metric_missing_from_old_profiles_reads_as_none(monkeypatch):
    contract = _contract([_field("amount", "money", "numeric")])
    with connection.cursor() as cur:
        credit = _temp(cur, "amount numeric(20,2)", [(10,)], "amount")
        payment = _temp(cur, "pid text", [("p1",)], "pid")
        replace_profiles(
            cur, "BANK001", "RETAIL", 1, compute_profiles(cur, contract, "RETAIL", credit, payment)
        )
    median = Metric(("median",), "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {c})")
    monkeypatch.setitem(profiling.REGISTRY, "numeric", profiling.REGISTRY["numeric"] + (median,))
    out = read_profiles("BANK001", "RETAIL", contract)
    assert out["datasets"]["credit"]["fields"]["amount"]["median"] is None
