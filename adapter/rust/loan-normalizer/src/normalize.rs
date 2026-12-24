//! Value normalization: one function per contract type.
//!
//! Every parser has the plan's shape `Result<Option<Parsed<T>>, FieldError>`:
//!   Ok(None)        -> empty cell (NULL); the caller decides whether that is V001,
//!   Ok(Some(p))     -> a value, plus the FIX/WARNING rule its conversion triggered,
//!   Err(FieldError) -> invalid; the rule id says why.
//! NEDEN: "empty optional", "missing required" and "invalid" must never collapse into the
//! same None. Inputs are already trimmed; N001 is counted by the caller.
//! Rates live in rate.rs to keep this file short (AGENTS.md rule 8).

use std::collections::HashMap;
use std::str::FromStr;

use chrono::{Datelike, NaiveDate};
use rust_decimal::Decimal;
use unicode_normalization::UnicodeNormalization;

/// Value written for an unknown category (N009).
pub const UNKNOWN: &str = "UNKNOWN";

#[derive(Debug, Clone, PartialEq)]
pub struct Parsed<T> {
    pub value: T,
    /// Rule triggered by a successful conversion (N002, N004, N005, N006, N008, N010, N013, N014).
    pub note: Option<&'static str>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FieldError {
    pub rule: &'static str,
    /// What to write in the output despite the error (only `UNKNOWN` for enums).
    pub fallback: Option<&'static str>,
}

impl FieldError {
    pub fn new(rule: &'static str) -> FieldError {
        FieldError {
            rule,
            fallback: None,
        }
    }
}

pub type Outcome<T> = Result<Option<Parsed<T>>, FieldError>;

fn ok<T>(value: T, note: Option<&'static str>) -> Outcome<T> {
    Ok(Some(Parsed { value, note }))
}

/// Category lookup key: NFKC -> trim -> Unicode upper. Same as `adapter/contract.py`.
/// NEDEN default (not Turkish-locale) upper: both languages agree on it; Turkish spellings
/// (e.g. AKTIF / AKTİF) are listed twice in fields.toml instead.
pub fn normalize_key(s: &str) -> String {
    s.nfkc().collect::<String>().trim().to_uppercase()
}

/// `-?digits(.digits)?` and nothing else.
/// NEDEN strict: rejects NaN, inf, `1e3`, `1,000`, `18,5`, `.5` (V004). A thousands or
/// decimal comma is ambiguous, so it is never guessed.
pub fn is_plain_number(s: &str) -> bool {
    let body = s.strip_prefix('-').unwrap_or(s);
    let (int, frac) = match body.split_once('.') {
        Some((i, f)) => (i, Some(f)),
        None => (body, None),
    };
    let digits = |p: &str| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit());
    digits(int) && frac.is_none_or(digits)
}

/// Plain number -> Decimal (V004 if malformed or beyond Decimal's 28 digits).
/// NEDEN digit check BEFORE parsing: Decimal holds 28 significant digits and would round
/// a longer input silently; a number we cannot store exactly is rejected, never rounded.
pub fn plain_decimal(s: &str) -> Result<Decimal, FieldError> {
    if !is_plain_number(s) {
        return Err(FieldError::new("V004"));
    }
    let body = s.strip_prefix('-').unwrap_or(s);
    let (int, frac) = body.split_once('.').unwrap_or((body, ""));
    if int.trim_start_matches('0').len() + frac.len() > 28 {
        return Err(FieldError::new("V004"));
    }
    let d = Decimal::from_str(s).map_err(|_| FieldError::new("V004"))?;
    if d.scale() as usize != frac.len() {
        return Err(FieldError::new("V004")); // defensive: the parse was not exact
    }
    Ok(d)
}

/// Number of decimals as written (`1.000` -> 3), without parsing.
fn written_scale(s: &str) -> usize {
    s.split_once('.').map_or(0, |(_, f)| f.len())
}

// =====================================================================================
// Date parsing: strict, never guesses.
// Only the formats listed in [meta].date_formats are tried, in that order. Each format is
// first checked by SHAPE (like a strict regex: fixed length, digits, separators in fixed
// places), then chrono checks the calendar (2023-02-29, 2024-04-31, month 13 -> N003).
// NEDEN shape first: chrono alone is lax — it parses "2024115" with "%Y%m%d" as 2024-11-05.
// =====================================================================================
pub fn parse_date(s: &str, formats: &[String]) -> Outcome<NaiveDate> {
    if s.is_empty() {
        return Ok(None); // empty cell = NULL; required-ness is the caller's decision
    }
    let b = s.as_bytes();
    let digits_except = |seps: &[usize]| {
        b.iter()
            .enumerate()
            .all(|(i, c)| seps.contains(&i) || c.is_ascii_digit())
    };
    for fmt in formats {
        let shape_ok = match fmt.as_str() {
            // 20240115: exactly 8 digits; 7 digits (2024115) never reaches chrono
            "%Y%m%d" => b.len() == 8 && digits_except(&[]),
            // 15.01.2024: day first, zero-padded, dots at index 2 and 5 (1.1.2024 fails)
            "%d.%m.%Y" => b.len() == 10 && b[2] == b'.' && b[5] == b'.' && digits_except(&[2, 5]),
            // 2024-01-15: ISO, zero-padded, dashes at index 4 and 7 (2024-1-5 fails)
            "%Y-%m-%d" => b.len() == 10 && b[4] == b'-' && b[7] == b'-' && digits_except(&[4, 7]),
            // any other format: contract.rs rejects it at load, so this arm never matches
            _ => false,
        };
        if !shape_ok {
            continue; // wrong shape for this format: try the next one
        }
        return match NaiveDate::parse_from_str(s, fmt) {
            // year 0000: valid for chrono, but PostgreSQL `date` has no year 0 -> N003
            Ok(d) if d.year() < 1 => Err(FieldError::new("N003")),
            // ISO input is already canonical: no rule
            Ok(d) if fmt == "%Y-%m-%d" => ok(d, None),
            // YYYYMMDD / DD.MM.YYYY converted to ISO: counted as N002 FIX
            Ok(d) => ok(d, Some("N002")),
            // right shape but not a calendar day (20240230, 00000000): N003, no retry
            Err(_) => Err(FieldError::new("N003")),
        };
    }
    Err(FieldError::new("N003")) // no format has this shape (slashes, 7 digits, 1.1.2024)
}

/// Money: plain number with at most `scale` decimals, written back with exactly `scale`.
/// NEDEN no rounding: PostgreSQL NUMERIC(20,2) would round 1.005 silently -> V016.
pub fn parse_money(s: &str, scale: u32) -> Outcome<Decimal> {
    if s.is_empty() {
        return Ok(None);
    }
    if is_plain_number(s) && written_scale(s) > scale as usize {
        return Err(FieldError::new("V016")); // decided on the text: nothing was rounded
    }
    let mut d = plain_decimal(s)?;
    // NEDEN: NUMERIC(20,2) holds |x| < 1e18; a bigger value would fail COPY (job FAILED).
    if d.abs() >= Decimal::from(1_000_000_000_000_000_000_i64) {
        return Err(FieldError::new("V004"));
    }
    d.rescale(scale); // 98940 -> 98940.00, padding is not a rule
    ok(d, None)
}

/// Generic decimal (no scale rule). No field uses it today; kept for the contract type.
pub fn parse_decimal(s: &str) -> Outcome<Decimal> {
    if s.is_empty() {
        return Ok(None);
    }
    ok(plain_decimal(s)?, None)
}

/// Integer that fits PostgreSQL `integer`. A fractional value is V008 (counters must be
/// whole), anything else unparseable is V004.
pub fn parse_int(s: &str) -> Outcome<i64> {
    if s.is_empty() {
        return Ok(None);
    }
    if s.contains('.') && is_plain_number(s) {
        return Err(FieldError::new("V008"));
    }
    let body = s.strip_prefix('-').unwrap_or(s);
    if body.is_empty() || !body.bytes().all(|b| b.is_ascii_digit()) {
        return Err(FieldError::new("V004"));
    }
    match s.parse::<i32>() {
        Ok(v) => ok(i64::from(v), None),
        Err(_) => Err(FieldError::new("V004")), // NEDEN: would overflow the warehouse column
    }
}

/// Category via the field's map, then the field's `--extra-aliases`.
/// N014 marks every value that came from the extra aliases (an LLM chose the code).
/// N008 only when the output differs from the trimmed input (`PAID` -> PAID is no rule).
pub fn map_enum<'a>(
    s: &str,
    map: &'a HashMap<String, String>,
    extra: &'a HashMap<String, String>,
) -> Outcome<&'a str> {
    if s.is_empty() {
        return Ok(None);
    }
    let key = normalize_key(s);
    if let Some(code) = map.get(&key) {
        return ok(code.as_str(), (code != s).then_some("N008"));
    }
    match extra.get(&key) {
        Some(code) => ok(code.as_str(), Some("N014")),
        None => Err(FieldError {
            rule: "N009",
            fallback: Some(UNKNOWN),
        }),
    }
}

/// Yes/no via a `[bools]` map. Unknown -> N009 without fallback (a boolean column cannot
/// store UNKNOWN; the ERROR rejects the snapshot anyway).
pub fn parse_bool(s: &str, map: &HashMap<String, bool>) -> Outcome<bool> {
    if s.is_empty() {
        return Ok(None);
    }
    match map.get(&normalize_key(s)) {
        Some(&v) => ok(v, (s != if v { "true" } else { "false" }).then_some("N010")),
        None => Err(FieldError::new("N009")),
    }
}

/// Identifier: kept as-is; control characters or more than `max_len` chars -> V002.
pub fn parse_id(s: &str, max_len: usize) -> Outcome<&str> {
    if s.is_empty() {
        return Ok(None);
    }
    if s.chars().any(char::is_control) || s.chars().count() > max_len {
        return Err(FieldError::new("V002"));
    }
    ok(s, None)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn formats() -> Vec<String> {
        ["%Y%m%d", "%d.%m.%Y", "%Y-%m-%d"]
            .map(String::from)
            .to_vec()
    }
    fn date(s: &str) -> Outcome<NaiveDate> {
        parse_date(s, &formats())
    }
    fn ymd(y: i32, m: u32, d: u32) -> NaiveDate {
        NaiveDate::from_ymd_opt(y, m, d).unwrap()
    }
    fn err<T>(o: Outcome<T>) -> &'static str {
        match o {
            Err(e) => e.rule,
            Ok(_) => panic!("expected an error"),
        }
    }

    #[test]
    fn date_three_formats() {
        assert_eq!(date("20240115").unwrap().unwrap().value, ymd(2024, 1, 15));
        assert_eq!(date("15.01.2024").unwrap().unwrap().note, Some("N002"));
        assert_eq!(date("2024-01-15").unwrap().unwrap().note, None);
    }

    #[test]
    fn date_rejects_lax_inputs() {
        for s in [
            "2024115",
            "1.1.2024",
            "2024-1-5",
            "2024/01/15",
            "00000000",
            "20240230",
        ] {
            assert_eq!(err(date(s)), "N003", "{s}");
        }
        assert_eq!(date("").unwrap(), None);
    }

    #[test]
    fn date_only_contract_formats_are_tried() {
        let iso_only = vec!["%Y-%m-%d".to_string()];
        assert_eq!(err(parse_date("20240115", &iso_only)), "N003");
    }

    #[test]
    fn money_scale_and_grammar() {
        assert_eq!(
            parse_money("98940", 2).unwrap().unwrap().value.to_string(),
            "98940.00"
        );
        assert_eq!(err(parse_money("1.005", 2)), "V016");
        assert_eq!(err(parse_money("1,000", 2)), "V004");
        assert_eq!(err(parse_money("1e3", 2)), "V004");
        assert_eq!(
            parse_money("-5", 2).unwrap().unwrap().value.to_string(),
            "-5.00"
        );
    }

    #[test]
    fn money_is_exact_or_rejected() {
        let max_plus = "79228162514264337593543950335.001";
        assert_eq!(err(parse_money(max_plus, 2)), "V016");
        assert_eq!(err(parse_money("79228162514264337593543950335", 2)), "V004");
        assert_eq!(err(parse_money("1000000000000000000", 2)), "V004");
        assert!(parse_money("999999999999999999.99", 2).is_ok());
        let long = format!("0.{}1", "0".repeat(28));
        assert_eq!(err(parse_decimal(&long)), "V004");
    }

    #[test]
    fn date_year_zero_rejected() {
        assert_eq!(err(date("00000101")), "N003");
        assert_eq!(err(date("0000-01-01")), "N003");
        assert!(date("0001-01-01").is_ok());
    }

    #[test]
    fn int_fraction_is_v008() {
        assert_eq!(parse_int("12").unwrap().unwrap().value, 12);
        assert_eq!(err(parse_int("1.5")), "V008");
        assert_eq!(err(parse_int("abc")), "V004");
        assert_eq!(err(parse_int("99999999999")), "V004");
    }

    #[test]
    fn enum_key_is_nfkc_trim_upper() {
        let map = HashMap::from([("K".to_string(), "PAID".to_string())]);
        let none = HashMap::new();
        assert_eq!(map_enum("ｋ", &map, &none).unwrap().unwrap().value, "PAID");
        assert_eq!(
            map_enum("X", &map, &none).unwrap_err().fallback,
            Some(UNKNOWN)
        );
        let extra = HashMap::from([("KPL".to_string(), "PAID".to_string())]);
        assert_eq!(
            map_enum("kpl", &map, &extra).unwrap().unwrap().note,
            Some("N014")
        );
    }

    #[test]
    fn id_control_char_and_length() {
        assert_eq!(err(parse_id("LOAN\u{1}X", 64)), "V002");
        assert_eq!(err(parse_id(&"L".repeat(65), 64)), "V002");
        assert_eq!(
            parse_id(&"L".repeat(64), 64).unwrap().unwrap().value.len(),
            64
        );
    }
}
