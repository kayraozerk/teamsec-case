//! Rate normalization (plan §3.3 "Oran birimi").
//!
//! Order of decisions:
//!   1. explicit marker wins: `18.5%` -> /100 (N004), `1850 bps` -> /10000 (N005);
//!   2. unitless value -> the COLUMN's unit decides: percent -> /100 (N006),
//!      fraction -> as-is (no rule);
//!   3. unitless 0 < x < 1 in a percent column -> still /100, flagged N013 WARNING.
//!
//! NEDEN: a value is NEVER re-interpreted by looking at its size (0.9 is 0.9 %, not 90 %);
//! the meaning of a unitless number cannot be inferred from the data (plan §3.3, A2).

use rust_decimal::Decimal;

use crate::contract::RateUnit;
use crate::normalize::{plain_decimal, FieldError, Outcome, Parsed};

/// Normalized rate as a fraction (0.185 = 18.5 %). The sign is checked later by the
/// field bound (V018 / V017), not here.
pub fn parse_rate(s: &str, unit: RateUnit, max_scale: u32) -> Outcome<Decimal> {
    if s.is_empty() {
        return Ok(None);
    }
    // shift = power of ten to divide by (% -> 2, bps -> 4, fraction -> 0)
    let (number, shift, note) = if let Some(num) = s.strip_suffix('%') {
        (num.trim_end(), 2, Some("N004"))
    } else if let Some(num) = strip_bps(s) {
        (num.trim_end(), 4, Some("N005"))
    } else {
        match unit {
            RateUnit::Percent => (s, 2, Some("N006")),
            RateUnit::Fraction => (s, 0, None),
        }
    };
    let raw = plain_decimal(number)?;
    let one = Decimal::ONE;
    // NEDEN only the unitless percent case: an explicit `0.5%` is unambiguous.
    let note = if note == Some("N006") && raw > Decimal::ZERO && raw < one {
        Some("N013")
    } else {
        note
    };
    // NEDEN exact division by 10^shift: only the scale moves, the digits stay the same, so
    // nothing can be rounded (Decimal division would round a 28-decimal percent to 0).
    // V016 for rates too: NUMERIC(14,10) would silently round 18.123456789 % — the same
    // "no silent rounding" rule as money, with the contract's rate_scale.
    let scale = raw.scale() + shift;
    if scale > 28 {
        return Err(FieldError::new("V016"));
    }
    let value = Decimal::try_from_i128_with_scale(raw.mantissa(), scale)
        .map_err(|_| FieldError::new("V016"))?
        .normalize();
    if value.scale() > max_scale {
        return Err(FieldError::new("V016"));
    }
    // NEDEN: NUMERIC(14,10) holds |x| < 1e4; a bigger rate would fail COPY (job FAILED).
    if value.abs() >= Decimal::from(10_000) {
        return Err(FieldError::new("V004"));
    }
    Ok(Some(Parsed { value, note }))
}

/// `1850bps` / `1850 BPS` -> `1850` (case-insensitive suffix).
fn strip_bps(s: &str) -> Option<&str> {
    let cut = s.len().checked_sub(3)?;
    let suffix = s.get(cut..)?; // None if byte `cut` is inside a multi-byte char
    suffix.eq_ignore_ascii_case("bps").then(|| &s[..cut])
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::str::FromStr;

    fn rate(s: &str, unit: RateUnit) -> (String, Option<&'static str>) {
        let p = parse_rate(s, unit, 10).unwrap().unwrap();
        (p.value.to_string(), p.note)
    }

    #[test]
    fn markers_win_over_column_unit() {
        assert_eq!(
            rate("18.5%", RateUnit::Fraction),
            ("0.185".into(), Some("N004"))
        );
        assert_eq!(
            rate("1850 bps", RateUnit::Fraction),
            ("0.185".into(), Some("N005"))
        );
        assert_eq!(
            rate("1850BPS", RateUnit::Percent),
            ("0.185".into(), Some("N005"))
        );
    }

    #[test]
    fn unitless_follows_column() {
        assert_eq!(
            rate("55.47", RateUnit::Percent),
            ("0.5547".into(), Some("N006"))
        );
        assert_eq!(rate("100", RateUnit::Percent), ("1".into(), Some("N006")));
        assert_eq!(rate("0.0093", RateUnit::Fraction), ("0.0093".into(), None));
    }

    #[test]
    fn small_percent_is_flagged_not_reinterpreted() {
        assert_eq!(
            rate("0.9", RateUnit::Percent),
            ("0.009".into(), Some("N013"))
        );
        assert_eq!(
            rate("0.5%", RateUnit::Percent),
            ("0.005".into(), Some("N004"))
        );
    }

    #[test]
    fn rejects_garbage_and_excess_scale() {
        for s in ["%18.5", "1e-2", "NaN", "18,5", "bps", "abc"] {
            assert_eq!(
                parse_rate(s, RateUnit::Percent, 10).unwrap_err().rule,
                "V004",
                "{s}"
            );
        }
        let long = "18.123456789";
        assert_eq!(
            parse_rate(long, RateUnit::Percent, 10).unwrap_err().rule,
            "V016"
        );
        let tiny = format!("0.{}1%", "0".repeat(27)); // 28 decimals, /100 -> 30
        assert_eq!(
            parse_rate(&tiny, RateUnit::Percent, 10).unwrap_err().rule,
            "V016"
        );
        let big = parse_rate("1000000", RateUnit::Percent, 10)
            .unwrap_err()
            .rule;
        assert_eq!(big, "V004");
        let v = parse_rate("1850 bps", RateUnit::Percent, 10)
            .unwrap()
            .unwrap()
            .value;
        assert_eq!(v, Decimal::from_str("0.1850").unwrap());
    }
}
