//! End-to-end tests of the built binary on tiny synthetic CSVs: exit codes,
//! BOM, CRLF -> LF, header by name, structural row errors, record limit, report bounds.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::Value;

const BIN: &str = env!("CARGO_BIN_EXE_loan-normalizer");
const CONTRACT: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/fields.toml");

const PAY_HEADER: &str = "loan_account_number;installment_number;actual_payment_date;\
scheduled_payment_date;installment_amount;principal_component;interest_component;\
kkdf_component;bsmv_component;installment_status;remaining_principal;remaining_interest;\
remaining_kkdf;remaining_bsmv";

/// A consistent paid installment: 100 = 80 + 15 + 3 + 2.
const PAY_ROW: &str = "LOAN_1;1;20250110;20250110;100;80;15;3;2;K;0;0;0;0";

const CREDIT_HEADER: &str = "loan_account_number;customer_type;customer_id;loan_product_type;\
loan_status_code;loan_status_flag;days_past_due;final_maturity_date;total_installment_count;\
outstanding_installment_count;paid_installment_count;first_payment_date;original_loan_amount;\
outstanding_principal_balance;nominal_interest_rate;total_interest_amount;kkdf_rate;\
kkdf_amount;bsmv_rate;bsmv_amount;grace_period_months;installment_frequency;loan_start_date;\
loan_closing_date;customer_region_code;sector_code;internal_credit_rating;default_probability;\
risk_class;customer_segment;internal_rating;external_rating";

fn credit_row(total: &str, outstanding: &str, paid: &str, balance: &str) -> String {
    format!(
        "LOAN_1;V;CUST_1;4;A;A;0;20260101;{total};{outstanding};{paid};20250101;1000;{balance};\
         5.5;10;0;0;5;1;0;1;20241201;;REGION_1;4;3;0.02;1;1;8;"
    )
}

struct Run {
    code: i32,
    report: Value,
    output: String,
    stderr: String,
}

static N: AtomicUsize = AtomicUsize::new(0);

fn dir() -> PathBuf {
    let n = N.fetch_add(1, Ordering::SeqCst);
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("cli-{}-{n}", std::process::id()));
    std::fs::create_dir_all(&d).unwrap();
    d
}

fn run_with(kind: &str, input: &[u8], contract: &str, extra: &[&str]) -> Run {
    let d = dir();
    std::fs::write(d.join("in.csv"), input).unwrap();
    let out = Command::new(BIN)
        .args([
            "--contract",
            contract,
            "--loan-type",
            "COMMERCIAL",
            "--kind",
            kind,
        ])
        .arg("--input")
        .arg(d.join("in.csv"))
        .arg("--output")
        .arg(d.join("out.csv"))
        .arg("--report")
        .arg(d.join("report.json"))
        .args(extra)
        .output()
        .unwrap();
    let report = std::fs::read_to_string(d.join("report.json"))
        .map(|s| serde_json::from_str(&s).unwrap())
        .unwrap_or(Value::Null);
    Run {
        code: out.status.code().unwrap_or(-1),
        report,
        output: std::fs::read_to_string(d.join("out.csv")).unwrap_or_default(),
        stderr: String::from_utf8_lossy(&out.stderr).into(),
    }
}

fn run(kind: &str, input: &str) -> Run {
    run_with(kind, input.as_bytes(), CONTRACT, &[])
}

fn count(r: &Run, rule: &str) -> u64 {
    r.report["counts"][rule].as_u64().unwrap_or(0)
}

#[test]
fn clean_payment_file_succeeds() {
    let r = run("payment", &format!("{PAY_HEADER}\n{PAY_ROW}\n"));
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(r.report["rows_read"], 1);
    assert_eq!(r.report["rows_written"], 1);
    assert_eq!(r.report["engine"], "rust");
    let lines: Vec<&str> = r.output.lines().collect();
    assert!(lines[0].starts_with("loan_account_number,installment_number,"));
    assert!(lines[0].ends_with(",source_row"));
    assert_eq!(
        lines[1],
        "LOAN_1,1,2025-01-10,2025-01-10,100.00,80.00,15.00,3.00,2.00,PAID,0.00,0.00,0.00,0.00,1"
    );
}

#[test]
fn bom_stripped() {
    let input = format!("\u{feff}{PAY_HEADER}\n{PAY_ROW}\n");
    let r = run("payment", &input);
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "F004"), 1);
    assert!(r.output.starts_with("loan_account_number,"));
}

#[test]
fn crlf_output_is_lf() {
    let r = run(
        "payment",
        &format!("{PAY_HEADER}\r\n{PAY_ROW}\r\n{PAY_ROW}\r\n"),
    );
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert!(!r.output.contains('\r'));
    assert_eq!(r.output.matches('\n').count(), 3);
}

#[test]
fn reordered_header_maps_by_name() {
    let mut cols: Vec<&str> = PAY_HEADER.split(';').collect();
    let mut vals: Vec<&str> = PAY_ROW.split(';').collect();
    cols.reverse();
    vals.reverse();
    let r = run(
        "payment",
        &format!("{}\n{}\n", cols.join(";"), vals.join(";")),
    );
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "F007"), 1);
    assert!(r
        .output
        .lines()
        .nth(1)
        .unwrap()
        .starts_with("LOAN_1,1,2025-01-10,"));
}

#[test]
fn shifted_row_rejected() {
    // one value too many: a `;` inside a value shifted the columns
    let r = run(
        "payment",
        &format!("{PAY_HEADER}\n{PAY_ROW};extra\n{PAY_ROW}\n"),
    );
    assert_eq!(r.code, 2);
    assert_eq!(count(&r, "F008"), 1);
    assert_eq!(r.report["samples"]["F008"][0]["row"], 1);
    assert_eq!(r.report["rows_read"], 2);
}

#[test]
fn record_size_limit() {
    let long = format!("{PAY_HEADER}\n{PAY_ROW}\n{}\n", "x".repeat(5000));
    let r = run_with(
        "payment",
        long.as_bytes(),
        CONTRACT,
        &["--max-record-bytes", "1000"],
    );
    assert_eq!(r.code, 2);
    assert_eq!(count(&r, "F013"), 1);
    // a quoted multi-line record over the limit is caught by the logical check
    let quoted = format!(
        "{PAY_HEADER}\n\"{}\n{}\";{}\n",
        "a".repeat(600),
        "b".repeat(600),
        PAY_ROW.split_once(';').unwrap().1
    );
    let r = run_with(
        "payment",
        quoted.as_bytes(),
        CONTRACT,
        &["--max-record-bytes", "1000"],
    );
    assert_eq!(r.code, 2);
    assert_eq!(count(&r, "F013"), 1);
}

#[test]
fn reports_installment_count_mismatch_as_warning() {
    let input = format!("{CREDIT_HEADER}\n{}\n", credit_row("10", "6", "3", "500"));
    let r = run("credit", &input);
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "X007"), 1);
    assert_eq!(r.report["severities"]["X007"], "WARNING");
    assert_eq!(r.report["rows_written"], 1);
}

#[test]
fn amount_below_principal_warns() {
    let row = "LOAN_1;1;;20250110;70;80;15;3;2;A;0;0;0;0";
    let r = run("payment", &format!("{PAY_HEADER}\n{row}\n"));
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "X009"), 1);
    assert_eq!(count(&r, "X010"), 1);
}

#[test]
fn component_sum_tolerance_0_01() {
    let ok = "LOAN_1;1;;20250110;100.01;80;15;3;2;A;0;0;0;0";
    let bad = "LOAN_1;2;;20250210;100.02;80;15;3;2;A;0;0;0;0";
    let r = run("payment", &format!("{PAY_HEADER}\n{ok}\n{bad}\n"));
    assert_eq!(count(&r, "X010"), 1);
    assert_eq!(r.report["samples"]["X010"][0]["row"], 2);
}

#[test]
fn does_not_modify_suspicious_financial_amounts() {
    // remaining balance above the original amount and inconsistent components: reported,
    // written exactly as sent.
    let input = format!("{CREDIT_HEADER}\n{}\n", credit_row("1", "1", "0", "5000.5"));
    let r = run("credit", &input);
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "X011"), 1);
    assert!(r.output.contains(",1000.00,5000.50,"));
    let row = "LOAN_1;1;;20250110;999.99;1;1;1;1;A;7;0;0;0";
    let r = run("payment", &format!("{PAY_HEADER}\n{row}\n"));
    assert!(r.output.contains(",999.99,1.00,1.00,1.00,1.00,OPEN,7.00,"));
}

#[test]
fn exit_code_2_on_error_3_on_bad_contract() {
    let r = run(
        "payment",
        &format!("{PAY_HEADER}\nLOAN_1;1;;2024-02-30;100;80;15;3;2;A;0;0;0;0\n"),
    );
    assert_eq!(r.code, 2);
    assert_eq!(count(&r, "N003"), 1);
    assert_eq!(r.report["error_count"], 1);
    assert_eq!(r.report["rows_written"], 0);

    let d = dir();
    let bad = d.join("bad.toml");
    let text = std::fs::read_to_string(CONTRACT)
        .unwrap()
        .replace("X010 = {", "X010 = [");
    std::fs::write(&bad, text).unwrap();
    let r = run_with("payment", PAY_HEADER.as_bytes(), bad.to_str().unwrap(), &[]);
    assert_eq!(r.code, 3);
    assert!(r.stderr.contains("fields.toml"), "{}", r.stderr);

    let r = run_with("payment", b"", "/nonexistent/fields.toml", &[]);
    assert_eq!(r.code, 3);
    let usage = Command::new(BIN)
        .arg("--kind")
        .arg("loan")
        .output()
        .unwrap();
    assert_eq!(usage.status.code(), Some(3));
}

#[test]
fn severity_is_read_from_toml_at_runtime() {
    let input = format!("{CREDIT_HEADER}\n{}\n", credit_row("0", "0", "0", "500"));
    assert_eq!(run("credit", &input).code, 0);
    let d = dir();
    let flipped = d.join("v011.toml");
    let text = std::fs::read_to_string(CONTRACT)
        .unwrap()
        .replace("V011 = \"WARNING\"", "V011 = \"ERROR\"");
    std::fs::write(&flipped, text).unwrap();
    let r = run_with("credit", input.as_bytes(), flipped.to_str().unwrap(), &[]);
    assert_eq!(r.code, 2);
    assert_eq!(r.report["severities"]["V011"], "ERROR");
}

#[test]
fn file_level_errors() {
    assert_eq!(count(&run("payment", ""), "F001"), 1);
    assert_eq!(
        count(&run("payment", &format!("{PAY_HEADER}\r\n")), "F001"),
        1
    );
    // a credit file sent as payment: columns missing
    let r = run(
        "payment",
        &format!("{CREDIT_HEADER}\n{}\n", credit_row("1", "1", "0", "1")),
    );
    assert_eq!(r.code, 2);
    assert!(count(&r, "F005") > 0);
    let dup = format!("{PAY_HEADER};installment_number\n{PAY_ROW};1\n");
    assert_eq!(count(&run("payment", &dup), "F006"), 1);
    let repeated = format!("{PAY_HEADER}\n{PAY_ROW}\n{PAY_HEADER}\n{PAY_ROW}\n");
    assert_eq!(count(&run("payment", &repeated), "F009"), 1);
}

#[test]
fn row_level_structure_rules() {
    let mut bytes = format!("{PAY_HEADER}\n{PAY_ROW}\n").into_bytes();
    bytes.extend_from_slice(b"LOAN_\xff;2;;20250110;100;80;15;3;2;A;0;0;0;0\n");
    let r = run_with("payment", &bytes, CONTRACT, &[]);
    assert_eq!(r.code, 2);
    assert_eq!(count(&r, "F003"), 1);

    let blanks = format!("{PAY_HEADER}\r\n{PAY_ROW}\r\n\r\n\r\n{PAY_ROW}\r\n;;;;;;;;;;;;;\r\n");
    let r = run("payment", &blanks);
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "F011"), 3);
    assert_eq!(r.report["rows_written"], 2);

    let extra = format!("{PAY_HEADER};note\n{PAY_ROW};hello\n");
    let r = run("payment", &extra);
    assert_eq!(r.code, 0);
    assert_eq!(count(&r, "F012"), 1);
    assert!(!r.output.contains("hello"));
}

#[test]
fn report_bounds() {
    let mut input = format!("{PAY_HEADER}\n");
    for i in 1..=300 {
        input.push_str(&format!("LOAN_1;{i};;20250110;70;80;15;3;2;A;0;0;0;0\n"));
    }
    let r = run_with(
        "payment",
        input.as_bytes(),
        CONTRACT,
        &["--max-samples-per-rule", "150"],
    );
    assert_eq!(count(&r, "X009"), 300);
    let samples = r.report["samples"].as_object().unwrap();
    let total: usize = samples.values().map(|v| v.as_array().unwrap().len()).sum();
    assert_eq!(total, 200);
    assert!(samples.values().all(|v| v.as_array().unwrap().len() <= 150));
}

#[test]
fn unknown_category_is_reported_and_extra_aliases_map_it() {
    let row = "LOAN_1;1;20250110;20250110;100;80;15;3;2;KPL;0;0;0;0";
    let input = format!("{PAY_HEADER}\n{row}\n");
    let r = run("payment", &input);
    assert_eq!(r.code, 2);
    assert_eq!(r.report["unmapped"]["installment_status"][0], "KPL");
    let d = dir();
    let aliases = d.join("aliases.json");
    std::fs::write(&aliases, r#"{"installment_status": {"kpl": "PAID"}}"#).unwrap();
    let r = run_with(
        "payment",
        input.as_bytes(),
        CONTRACT,
        &["--extra-aliases", aliases.to_str().unwrap()],
    );
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert!(r.output.contains(",PAID,"));
    assert_eq!((count(&r, "N014"), count(&r, "N008")), (1, 0));
}

#[test]
fn version_flag() {
    let out = Command::new(BIN).arg("--version").output().unwrap();
    assert_eq!(out.status.code(), Some(0));
    let text = String::from_utf8_lossy(&out.stdout);
    assert_eq!(
        text.trim(),
        format!("loan-normalizer {}", env!("CARGO_PKG_VERSION"))
    );
}

// ---- regressions found in review --------------------------------

/// The standard credit row with one column replaced by name.
fn credit_with(name: &str, value: &str) -> String {
    let base = credit_row("1", "1", "0", "500");
    let cols: Vec<&str> = CREDIT_HEADER.split(';').collect();
    let mut vals: Vec<&str> = base.split(';').collect();
    let i = cols.iter().position(|c| *c == name).unwrap();
    vals[i] = value;
    format!("{CREDIT_HEADER}\n{}\n", vals.join(";"))
}

fn pay_with(name: &str, value: &str) -> String {
    let cols: Vec<&str> = PAY_HEADER.split(';').collect();
    let mut vals: Vec<&str> = PAY_ROW.split(';').collect();
    let i = cols.iter().position(|c| *c == name).unwrap();
    vals[i] = value;
    format!("{PAY_HEADER}\n{}\n", vals.join(";"))
}

fn contract_with(from: &str, to: &str) -> String {
    let d = dir();
    let path = d.join("contract.toml");
    let text = std::fs::read_to_string(CONTRACT).unwrap();
    assert!(text.contains(from), "{from}");
    std::fs::write(&path, text.replace(from, to)).unwrap();
    path.to_str().unwrap().to_string()
}

#[test]
fn warning_bound_keeps_value() {
    let r = run("credit", &credit_with("nominal_interest_rate", "100.01"));
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "V019"), 1);
    assert!(r.output.contains(",1.0001,"), "{}", r.output);
}

#[test]
fn promoted_rule_suppresses_row() {
    let input = credit_with("kkdf_rate", "0.5");
    let r = run("credit", &input);
    assert_eq!((r.code, count(&r, "N013")), (0, 1));
    let c = contract_with("N013 = \"WARNING\"", "N013 = \"ERROR\"");
    let r = run_with("credit", input.as_bytes(), &c, &[]);
    assert_eq!(r.code, 2);
    assert_eq!(r.report["rows_written"], 0);
    let c = contract_with("V019 = \"WARNING\"", "V019 = \"ERROR\"");
    let input = credit_with("nominal_interest_rate", "100.01");
    let r = run_with("credit", input.as_bytes(), &c, &[]);
    assert_eq!((r.code, r.report["rows_written"].as_u64()), (2, Some(0)));
}

#[test]
fn huge_numbers_are_errors_not_panics() {
    let max = "79228162514264337593543950335";
    let mut input = format!("{PAY_HEADER}\n");
    input.push_str(&format!(
        "LOAN_1;1;;20250110;{max};{max};{max};{max};{max};A;0;0;0;0\n"
    ));
    let r = run("payment", &input);
    assert_eq!(r.code, 2, "{}", r.stderr);
    assert!(count(&r, "V004") >= 5);
    let r = run(
        "payment",
        &pay_with("remaining_interest", "1000000000000000000"),
    );
    assert_eq!((r.code, count(&r, "V004")), (2, 1));
    let r = run("credit", &credit_with("kkdf_rate", "1000000"));
    assert_eq!((r.code, count(&r, "V004")), (2, 1));
}

#[test]
fn bad_limits_exit_3() {
    let input = format!("{PAY_HEADER}\n{PAY_ROW}\n");
    for v in ["18446744073709551615", "0", "-1"] {
        let r = run_with(
            "payment",
            input.as_bytes(),
            CONTRACT,
            &["--max-record-bytes", v],
        );
        assert_eq!(r.code, 3, "{v}: {}", r.stderr);
    }
}

#[test]
fn precision_is_never_lost() {
    let tiny = format!("0.{}1%", "0".repeat(27));
    let r = run("credit", &credit_with("kkdf_rate", &tiny));
    assert_eq!((r.code, count(&r, "V016")), (2, 1));
    let r = run(
        "payment",
        &pay_with("remaining_interest", "79228162514264337593543950335.001"),
    );
    assert_eq!(r.code, 2);
    assert_eq!(r.report["rows_written"], 0);
}

#[test]
fn malformed_quoting_is_f008() {
    let junk = PAY_ROW.replacen("LOAN_1", "\"LOAN_1\"junk", 1);
    let r = run(
        "payment",
        &format!("{PAY_HEADER}\n{PAY_ROW}\n{junk}\n{PAY_ROW}\n"),
    );
    assert_eq!(r.code, 2);
    assert_eq!(count(&r, "F008"), 1);
    assert_eq!(r.report["samples"]["F008"][0]["row"], 2);
    assert!(!r.output.contains("junk"));
    let unclosed =
        format!("{PAY_HEADER}\n{PAY_ROW}\n\"LOAN_2;1;;20250110;100;80;15;3;2;A;0;0;0;0\n");
    let r = run("payment", &unclosed);
    assert_eq!((r.code, count(&r, "F008")), (2, 1));
}

#[test]
fn record_limit_is_per_record_with_right_row() {
    let long = format!("{PAY_HEADER}\n{PAY_ROW}\n{PAY_ROW}\n{}\n", "x".repeat(2000));
    let r = run_with(
        "payment",
        long.as_bytes(),
        CONTRACT,
        &["--max-record-bytes", "1000"],
    );
    assert_eq!(r.code, 2);
    assert_eq!(r.report["samples"]["F013"][0]["row"], 3);
    // an 8 MiB quoted multi-line record is cut at the limit (64 KiB default)
    let body = "a\n".repeat(4 << 20);
    let big = format!("{PAY_HEADER}\n\"{body}\";1;;x;1;1;1;1;1;A;0;0;0;0\n");
    let r = run("payment", &big);
    assert_eq!(r.code, 2);
    assert_eq!(r.report["samples"]["F013"][0]["row"], 1);
    // an oversized multi-line header
    let header = format!("\"{}\";{PAY_HEADER}\n{PAY_ROW}\n", "h\n".repeat(1000));
    let r = run_with(
        "payment",
        header.as_bytes(),
        CONTRACT,
        &["--max-record-bytes", "1000"],
    );
    assert_eq!(r.code, 2);
    assert_eq!(r.report["samples"]["F013"][0]["row"], 0);
}

#[test]
fn postgres_unrepresentable_values_are_errors() {
    let r = run("payment", &pay_with("scheduled_payment_date", "00000101"));
    assert_eq!((r.code, count(&r, "N003")), (2, 1));
    let r = run("credit", &credit_with("customer_region_code", "REG\u{0}1"));
    assert_eq!((r.code, count(&r, "V004")), (2, 1));
    let r = run("payment", &pay_with("loan_account_number", "LOAN\u{0}1"));
    assert_eq!((r.code, count(&r, "V002")), (2, 1));
    let r = run("credit", &credit_with("internal_credit_rating", "40000"));
    assert_eq!((r.code, count(&r, "V004")), (2, 1));
    let r = run("payment", &pay_with("installment_number", "3000000000"));
    assert_eq!((r.code, count(&r, "V004")), (2, 1));
}

#[test]
fn trailing_blank_lines_are_f011() {
    let r = run("payment", &format!("{PAY_HEADER}\r\n{PAY_ROW}\r\n\r\n\r\n"));
    assert_eq!(r.code, 0, "{}", r.stderr);
    assert_eq!(count(&r, "F011"), 2);
    let r = run("payment", &format!("{PAY_HEADER}\n{PAY_ROW}\n"));
    assert_eq!(count(&r, "F011"), 0);
}

/// NEDEN: bare-CR line endings (classic Mac) are not a supported input format; the bank's
/// files are CRLF. Such a file must be rejected as a whole (exit 2, nothing written) rather
/// than half-parsed. Documented as a known limitation; pinned here so it stays a rejection.
#[test]
fn bare_cr_line_endings_are_rejected_not_half_parsed() {
    let r = run("payment", &format!("{PAY_HEADER}\r{PAY_ROW}\r{PAY_ROW}\r"));
    assert_eq!(r.code, 2, "{}", r.stderr);
}
