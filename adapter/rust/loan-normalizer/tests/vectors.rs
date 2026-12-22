//! Value-level tests: the shared hand-written vectors (adapter/contracts/
//! normalization_cases.csv, convention in adapter/contracts/README.md) plus the named
//! cases of plan §10.2. The same CSV is run through the real binary by
//! tests/test_rust_vectors.py.

use std::path::Path;
use std::str::FromStr;

use loan_normalizer::contract::{Contract, FieldDef, FieldType, RateUnit, Severity};
use loan_normalizer::field::{parse_cell, Ctx};
use rust_decimal::Decimal;

const CONTRACT: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/fields.toml");
const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../contracts/normalization_cases.csv"
);

fn contract() -> Contract {
    Contract::load(Path::new(CONTRACT)).expect("fields.toml loads")
}

/// (output, most severe rule) for one value, per the README convention:
/// ERROR > WARNING > conversion FIX > trim FIX (N001); output empty on ERROR unless the
/// parser gives a fallback (enum UNKNOWN).
fn normalize(c: &Contract, ty: &str, unit_or_map: &str, input: &str) -> (String, String) {
    let ty: FieldType = toml::Value::String(ty.into())
        .try_into()
        .expect("field type");
    let unit = match (ty, unit_or_map) {
        (FieldType::Rate, "percent") => Some(RateUnit::Percent),
        (FieldType::Rate, _) => Some(RateUnit::Fraction),
        _ => None,
    };
    let map = matches!(ty, FieldType::Enum | FieldType::Bool).then_some(unit_or_map);
    let def = FieldDef::synthetic(ty, unit, map);
    let ctx = Ctx::new(c);
    let cell = parse_cell(&def, input, &ctx);
    let mut rules: Vec<&str> = Vec::new();
    if cell.trimmed {
        rules.push("N001");
    }
    rules.extend(cell.note);
    rules.extend(cell.bound);
    let mut out = String::new();
    match &cell.value {
        Ok(Some(v)) => v.write_to(&mut out),
        Ok(None) => {}
        Err(e) => {
            rules.push(e.rule);
            out.push_str(e.fallback.unwrap_or(""));
        }
    }
    let rank = |r: &&&str| match c.severity(r) {
        Severity::Error => 3,
        Severity::Warning => 2,
        Severity::Fix if **r == "N001" => 0,
        Severity::Fix => 1,
    };
    let top = rules.iter().max_by_key(rank).map(|r| r.to_string());
    // An ERROR row is not written (pipeline.rs): only the enum fallback remains visible.
    if rules.iter().any(|r| c.severity(r) == Severity::Error) {
        out = cell
            .value
            .err()
            .and_then(|e| e.fallback)
            .unwrap_or("")
            .to_string();
    }
    (out, top.unwrap_or_default())
}

fn same_value(ty: &str, got: &str, expected: &str) -> bool {
    if matches!(ty, "rate" | "money" | "decimal") && !got.is_empty() && !expected.is_empty() {
        // NEDEN Decimal compare: `1` and `1.0000000000` are the same rate (README).
        return Decimal::from_str(got).ok() == Decimal::from_str(expected).ok();
    }
    got == expected
}

fn check(ty: &str, unit_or_map: &str, input: &str, expected: &str, rule: &str) {
    let (got, got_rule) = normalize(&contract(), ty, unit_or_map, input);
    assert!(
        same_value(ty, &got, expected) && got_rule == rule,
        "{ty}/{unit_or_map} {input:?}: got ({got:?}, {got_rule:?}), want ({expected:?}, {rule:?})"
    );
}

#[test]
fn vectors_file_all_pass() {
    let c = contract();
    let mut reader = csv::Reader::from_path(VECTORS).expect("vectors file");
    let mut failures = Vec::new();
    let mut n = 0;
    for row in reader.records() {
        let row = row.expect("valid CSV row");
        let (ty, unit, input, expected, rule) = (&row[0], &row[1], &row[2], &row[3], &row[4]);
        let (got, got_rule) = normalize(&c, ty, unit, input);
        if !(same_value(ty, &got, expected) && got_rule == rule) {
            failures.push(format!(
                "{ty}/{unit} {input:?}: got ({got:?}, {got_rule:?}) want ({expected:?}, {rule:?})"
            ));
        }
        n += 1;
    }
    assert!(n >= 100, "only {n} vectors read");
    assert!(
        failures.is_empty(),
        "{} failures:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

// ---- dates (these pin the behaviour of parse_date) -------------------

#[test]
fn normalizes_supported_date_formats() {
    check("date", "", "20240115", "2024-01-15", "N002");
    check("date", "", "15.01.2024", "2024-01-15", "N002");
    check("date", "", "2024-01-15", "2024-01-15", "");
}

#[test]
fn accepts_valid_leap_day() {
    check("date", "", "20240229", "2024-02-29", "N002");
    check("date", "", "29.02.2024", "2024-02-29", "N002");
}

#[test]
fn rejects_invalid_calendar_date() {
    for s in ["20230229", "20240230", "20241301", "31.04.2024", "00000000"] {
        check("date", "", s, "", "N003");
    }
}

#[test]
fn date_unpadded_rejected() {
    check("date", "", "1.1.2024", "", "N003");
    check("date", "", "2024-1-5", "", "N003");
}

#[test]
fn date_seven_digits_rejected() {
    check("date", "", "2024115", "", "N003");
}

#[test]
fn accepts_nullable_date() {
    let c = contract();
    let ctx = Ctx::new(&c);
    let f = &c.fields_for("RETAIL", "payment").unwrap()[2];
    assert_eq!(f.name, "actual_payment_date");
    assert_eq!(parse_cell(f, "", &ctx).value, Ok(None));
}

#[test]
fn rejects_missing_required_date() {
    let c = contract();
    let ctx = Ctx::new(&c);
    let f = &c.fields_for("RETAIL", "payment").unwrap()[3];
    assert_eq!(f.name, "scheduled_payment_date");
    assert_eq!(parse_cell(f, "", &ctx).value.unwrap_err().rule, "V001");
}

// ---- rates / money ---------------------------------------------------------------------

#[test]
fn normalizes_percentage_fraction_and_bps() {
    check("rate", "percent", "18.5%", "0.185", "N004");
    check("rate", "fraction", "18.5 %", "0.185", "N004");
    check("rate", "percent", "1850 bps", "0.185", "N005");
    check("rate", "fraction", "1850BPS", "0.185", "N005");
}

#[test]
fn normalizes_source_percentage_points() {
    check("rate", "percent", "55.47", "0.5547", "N006");
    check("rate", "percent", "100", "1", "N006");
}

#[test]
fn rate_small_value_in_percent_column_not_reinterpreted() {
    check("rate", "percent", "0.9", "0.009", "N013");
}

#[test]
fn preserves_default_probability_fraction() {
    check("rate", "fraction", "0.0093", "0.0093", "");
    check("rate", "fraction", "0.7997", "0.7997", "");
}

#[test]
fn rejects_invalid_probability() {
    let c = contract();
    let ctx = Ctx::new(&c);
    let list = c.fields_for("COMMERCIAL", "credit").unwrap();
    let f = list
        .iter()
        .find(|f| f.name == "default_probability")
        .unwrap();
    for s in ["1.01", "-0.01", "150%"] {
        assert_eq!(parse_cell(f, s, &ctx).bound, Some("V017"), "{s}");
    }
    assert!(parse_cell(f, "1", &ctx).value.is_ok());
}

#[test]
fn rejects_non_finite_numbers() {
    for s in ["NaN", "inf", "-inf", "Infinity", "1e3"] {
        check("rate", "percent", s, "", "V004");
        check("money", "", s, "", "V004");
    }
}

#[test]
fn money_three_decimals_rejected_not_rounded() {
    check("money", "", "1.005", "", "V016");
    check("money", "", "1.000", "", "V016");
}

#[test]
fn preserves_decimal_precision() {
    let (got, _) = normalize(&contract(), "money", "", "12345678901234567.89");
    assert_eq!(got, "12345678901234567.89");
    let (got, _) = normalize(&contract(), "rate", "percent", "15.14");
    assert_eq!(got, "0.1514");
    let (got, _) = normalize(&contract(), "money", "", "785.1");
    assert_eq!(got, "785.10");
}

// ---- categories --------------------------------------------------------------------------

#[test]
fn normalizes_paid_installment_aliases() {
    for s in ["K", "k", "Kapalı", "KAPALI", "Paid", " K ", "Ｋ"] {
        check("enum", "installment_status", s, "PAID", "N008");
    }
    check("enum", "installment_status", "PAID", "PAID", "");
    // ÖDENDİ-family spellings are covered only by normalization_cases.csv, so live-change
    // a new alias touches fields.toml + that CSV and nothing else.
}

#[test]
fn loan_status_k_is_closed() {
    check("enum", "loan_status", "K", "CLOSED", "N008");
    check("enum", "installment_status", "K", "PAID", "N008");
}

#[test]
fn handles_turkish_casing() {
    // dotted vs dotless I: both spellings must be in the map (AKTIF / AKTİF)
    check("enum", "loan_status", "AKTİF", "ACTIVE", "N008");
    check("enum", "installment_status", "açık", "OPEN", "N008");
    check("enum", "loan_status", "aktif", "ACTIVE", "N008");
    check("bool", "yes_no", "hayır", "false", "N010");
}

#[test]
fn normalizes_insurance_flag() {
    check("bool", "yes_no", "E", "true", "N010");
    check("bool", "yes_no", "H", "false", "N010");
    check("bool", "yes_no", "true", "true", "");
    check("bool", "yes_no", "X", "", "N009");
}

#[test]
fn returns_unmapped_category() {
    check("enum", "installment_status", "XYZ", "UNKNOWN", "N009");
    check("enum", "loan_status", "ÖDENDİ", "UNKNOWN", "N009");
}
