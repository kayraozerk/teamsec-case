"""WP03: the field contract (adapter/contracts/fields.toml) and the shared test vectors."""

import csv
import json
import re
import tokenize
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import connection

from adapter.contract import (
    DEFAULT_PATH,
    FIELD_TYPES,
    SEVERITIES,
    ContractError,
    load_contract,
    normalize_key,
)

ROOT = Path(__file__).resolve().parent.parent
VECTORS = ROOT / "adapter" / "contracts" / "normalization_cases.csv"
FIXTURE = ROOT / "tests" / "fixtures" / "expected_real.json"

# NEDEN hardcoded: this list IS the spec — every rule id of plan §3.5 (SYS-* excluded: it is
# an infrastructure FAILED state, not a data rule) plus N001 from plan §3.3.
PLAN_RULE_IDS = (
    "F001 F002 F003 F004 F005 F006 F007 F008 F009 F011 F012 F013 "
    "V001 V002 V004 V005 V006 V007 V008 V009 V011 V014 V016 V017 V018 V019 V020 "
    "N001 N002 N003 N004 N005 N006 N008 N009 N010 N013 "
    "D001 D002 D005 D006 "
    "X001 X002 X003 X004 X005 X006 X007 X008 X009 X010 X011 X012 X013 X014 X015 X016 "
    "VOL001"
).split()

# Real CSV headers (column names only, no data), in the real file order.
RETAIL_CREDIT_HEADER = (
    "customer_id;customer_type;loan_account_number;loan_status_code;days_past_due;"
    "final_maturity_date;total_installment_count;outstanding_installment_count;"
    "paid_installment_count;first_payment_date;original_loan_amount;"
    "outstanding_principal_balance;nominal_interest_rate;total_interest_amount;kkdf_rate;"
    "kkdf_amount;bsmv_rate;bsmv_amount;grace_period_months;installment_frequency;"
    "loan_start_date;loan_closing_date;insurance_included;customer_district_code;"
    "customer_province_code;internal_rating;external_rating"
).split(";")
COMMERCIAL_CREDIT_HEADER = (
    "loan_account_number;customer_type;customer_id;loan_product_type;loan_status_code;"
    "loan_status_flag;days_past_due;final_maturity_date;total_installment_count;"
    "outstanding_installment_count;paid_installment_count;first_payment_date;"
    "original_loan_amount;outstanding_principal_balance;nominal_interest_rate;"
    "total_interest_amount;kkdf_rate;kkdf_amount;bsmv_rate;bsmv_amount;grace_period_months;"
    "installment_frequency;loan_start_date;loan_closing_date;customer_region_code;sector_code;"
    "internal_credit_rating;default_probability;risk_class;customer_segment;internal_rating;"
    "external_rating"
).split(";")
PAYMENT_HEADER = (
    "loan_account_number;installment_number;actual_payment_date;scheduled_payment_date;"
    "installment_amount;principal_component;interest_component;kkdf_component;"
    "bsmv_component;installment_status;remaining_principal;remaining_interest;"
    "remaining_kkdf;remaining_bsmv"
).split(";")
HEADERS = {
    ("RETAIL", "credit"): RETAIL_CREDIT_HEADER,
    ("COMMERCIAL", "credit"): COMMERCIAL_CREDIT_HEADER,
    ("RETAIL", "payment"): PAYMENT_HEADER,
    ("COMMERCIAL", "payment"): PAYMENT_HEADER,
}


@pytest.fixture(scope="module")
def contract():
    return load_contract()


def read_vectors():
    with open(VECTORS, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def test_fields_toml_loads(contract):
    assert DEFAULT_PATH.exists()
    assert contract.meta["date_formats"] == ["%Y%m%d", "%d.%m.%Y", "%Y-%m-%d"]
    assert contract.meta["money_scale"] == 2
    assert contract.meta["max_samples_per_rule"] == 10
    assert contract.meta["max_samples_total"] == 200
    for key in HEADERS:
        assert contract.fields_for(*key)


def test_every_rule_has_severity(contract):
    missing = sorted(set(PLAN_RULE_IDS) - set(contract.rules))
    assert not missing, f"rules from plan §3.5 missing in fields.toml: {missing}"
    extra = sorted(set(contract.rules) - set(PLAN_RULE_IDS))
    assert not extra, f"rules not in the plan catalog: {extra}"
    assert all(r.severity in SEVERITIES for r in contract.rules.values())
    assert contract.rules["X010"].params["tolerance"] == "0.01"


def test_fields_cover_real_headers(contract):
    for key, header in HEADERS.items():
        names = [f.name for f in contract.fields_for(*key)]
        assert sorted(names) == sorted(header), key


def test_enum_keys_are_normalized_form(contract):
    for maps in (contract.enums, contract.bools):
        for name, aliases in maps.items():
            for alias in aliases:
                assert alias == normalize_key(alias), (name, alias)
    # field-specific meaning of the same letter (plan §3.3)
    assert contract.enums["loan_status"]["K"] == "CLOSED"
    assert contract.enums["installment_status"]["K"] == "PAID"


def test_loader_rejects_bad_contract(tmp_path):
    text = DEFAULT_PATH.read_text(encoding="utf-8")
    bad_cases = {
        "severity": text.replace('V011 = "WARNING"', 'V011 = "WARN"'),
        "map": text.replace('map = "yes_no"', 'map = "nope"'),
        "unit": text.replace('unit = "fraction"', 'unit = "basis"'),
        "type": text.replace('type = "money"', 'type = "float"', 1),
        "alias form": text.replace('"KAPANDI"', '"kapandi"'),
    }
    for label, bad in bad_cases.items():
        assert bad != text, label
        path = tmp_path / f"{label}.toml"
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ContractError):
            load_contract(path)


def _warehouse_columns(table):
    with connection.cursor() as cur:
        cur.execute(
            "SELECT column_name, data_type, numeric_precision, numeric_scale, is_nullable "
            "FROM information_schema.columns WHERE table_name = %s",
            [table],
        )
        return {row[0]: row[1:] for row in cur.fetchall()}


@pytest.mark.django_db
def test_types_match_warehouse_columns(contract):
    loan, inst = _warehouse_columns("dw_fact_loan"), _warehouse_columns("dw_fact_installment")
    if not loan or not inst:
        pytest.skip("warehouse tables not migrated on this branch yet (WP07)")
    expected_type = {
        "money": ("numeric", 20, 2),
        "rate": ("numeric", 14, 10),
        "date": ("date",),
        "bool": ("boolean",),
        "id": ("text",),
        "text": ("text",),
        "enum": ("text",),
    }
    for (loan_type, kind), fields in contract.fields.items():
        table = loan if kind == "credit" else inst
        for f in fields:
            assert f.column in table, f"{f.column} missing in warehouse ({loan_type}/{kind})"
            data_type, precision, scale, nullable = table[f.column]
            if f.type == "int":
                assert data_type in ("integer", "smallint", "bigint"), f.name
            else:
                assert (data_type, precision, scale)[: len(expected_type[f.type])] == (
                    expected_type[f.type]
                ), f.name
            # optional field -> column must accept NULL. (A required field may still sit in
            # a nullable column: the union table holds the other loan type's NULLs.)
            if not f.required:
                assert nullable == "YES", f.name


def test_vectors_file_well_formed(contract):
    rows = read_vectors()
    assert len(rows) >= 45
    with open(VECTORS, encoding="utf-8", newline="") as fh:
        assert next(csv.reader(fh)) == [
            "field_type",
            "unit_or_map",
            "input",
            "expected",
            "expected_rule",
        ]
    for i, row in enumerate(rows, start=2):
        assert row["field_type"] in FIELD_TYPES, (i, row)
        rule = row["expected_rule"]
        assert rule == "" or rule in contract.rules, (i, row)
        if row["field_type"] == "rate":
            assert row["unit_or_map"] in ("percent", "fraction"), (i, row)
        elif row["field_type"] == "enum":
            assert row["unit_or_map"] in contract.enums, (i, row)
        elif row["field_type"] == "bool":
            assert row["unit_or_map"] in contract.bools, (i, row)
        if rule and contract.severity(rule) == "ERROR" and rule != "N009":
            assert row["expected"] == "", (i, row)


def test_category_vectors_agree_with_maps(contract):
    """The hand-written enum/bool expectations and fields.toml must say the same thing."""
    for row in read_vectors():
        if row["field_type"] not in ("enum", "bool") or row["input"] == "":
            continue
        key = normalize_key(row["input"])
        if row["field_type"] == "enum":
            got = contract.enums[row["unit_or_map"]].get(key, "UNKNOWN")
        else:
            value = contract.bools[row["unit_or_map"]].get(key)
            got = "" if value is None else str(value).lower()
        assert got == row["expected"], row


def _fixture_or_skip():
    if not FIXTURE.exists():
        pytest.skip("tests/fixtures/expected_real.json arrives with WP02")
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


# fixture key (tests/fixtures/expected_real.json -> types.*.rules) -> rule id
FIXTURE_RULE_KEYS = {
    "duplicate_loan_keys": "X001",
    "duplicate_loan_installment_keys": "X002",
    "orphan_payment_rows": "X003",
    "loans_without_plan": "X004",
}


def test_real_data_zero_error_rules_guard(contract):
    """Golden rule (plan §3.4): anything the real data triggers must not be ERROR."""
    data = _fixture_or_skip()
    rule_re = re.compile(r"^(F|V|N|D|X)\d{3}$")
    offenders = []

    def check(rule_id, count, where):
        if count and contract.severity(rule_id) == "ERROR":
            offenders.append(f"{rule_id} ({where}: {count})")

    for loan_type, tdata in data["types"].items():
        for key, count in tdata["rules"].items():
            rule_id = key if rule_re.match(key) else FIXTURE_RULE_KEYS.get(key)
            if rule_id:
                check(rule_id, count, f"{loan_type} {key}")
        for kind, fdata in tdata["files"].items():
            check("F011", fdata["empty_rows"], f"{loan_type}/{kind} empty_rows")
            check("F008", fdata["wrong_width_rows"], f"{loan_type}/{kind} wrong_width_rows")
            by_name = {f.name: f for f in contract.fields_for(loan_type, kind)}
            for name, col in fdata["columns"].items():
                f = by_name[name]
                where = f"{loan_type}/{kind}.{name}"
                if f.required:
                    check("V001", col.get("empty", 0), f"{where} empty")
                check("V002", col.get("bad_id", 0), f"{where} bad_id")
                check("N003", col.get("unparseable", 0), f"{where} unparseable")
                num = col.get("numeric")
                if not num or f.type not in ("money", "rate", "int"):
                    continue
                if f.type == "money" and num["max_scale"] > contract.meta["money_scale"]:
                    check("V016", 1, f"{where} max_scale {num['max_scale']}")
                if f.type == "int" and num["non_integer"]:
                    check("V008", num["non_integer"], f"{where} non_integer")
                if f.unit == "percent":
                    check("N013", num["open_0_1_rate"], f"{where} 0<x<1")
                divisor = Decimal(100) if f.unit == "percent" else Decimal(1)
                if f.min is not None and Decimal(num["min"]) / divisor < f.min:
                    check(f.min_rule, 1, f"{where} min {num['min']}")
                if f.max is not None and Decimal(num["max"]) / divisor > f.max:
                    check(f.max_rule, 1, f"{where} max {num['max']}")
    assert not offenders, f"ERROR rules the real data would trigger: {offenders}"


def test_no_hardcoded_tenants():
    # NEDEN tokenize: a code token (string, name) with a tenant id is a hardcoded tenant; a
    # "# like 'BANK001'" comment is documentation. Migrations hold the one seed list.
    pattern = re.compile(r"BANK00[0-9]")
    hits = []
    for package in ("adapter", "api", "dashboard", "external_bank"):
        for path in (ROOT / package).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            with open(path, "rb") as fh:
                for tok in tokenize.tokenize(fh.readline):
                    if tok.type != tokenize.COMMENT and pattern.search(tok.string):
                        hits.append(f"{path.relative_to(ROOT)}:{tok.start[0]}")
    assert not hits, f"tenant ids must come from the DB, not code: {hits}"
