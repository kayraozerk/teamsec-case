//! In-row rules across fields of ONE record (plan §3.5, "Yer = Rust"):
//! credit  V011, X007, X008, X011, D001, D002
//! payment X009, X010, X015, D005, D006
//! Cross-row / cross-file rules (X001-X006, X012-X014, X016) are SQL on staging, because
//! they need every key of the file; holding them here would break bounded memory (§3.7).
//!
//! A rule only runs when every operand parsed; a missing operand already has its own
//! V/N error. Severities are looked up by the caller (report.rs), never decided here.

use chrono::NaiveDate;
use rust_decimal::Decimal;

use crate::contract::{Contract, FieldDef};
use crate::field::Value;

/// A rule hit: (rule id, field it is reported on, short value for the sample).
pub type Hit = (&'static str, &'static str, String);

#[derive(Debug, Default)]
pub struct RowRules {
    total: Option<usize>,
    outstanding: Option<usize>,
    paid: Option<usize>,
    original: Option<usize>,
    balance: Option<usize>,
    start: Option<usize>,
    first: Option<usize>,
    maturity: Option<usize>,
    amount: Option<usize>,
    components: Vec<usize>,
    principal: Option<usize>,
    status: Option<usize>,
    actual: Option<usize>,
    remaining: Vec<usize>,
    tolerance: Decimal,
}

impl RowRules {
    /// Resolve field names to positions once. A field absent from this list (credit vs
    /// payment) simply disables the rules that need it.
    pub fn new(fields: &[FieldDef], contract: &Contract) -> anyhow::Result<RowRules> {
        let at = |name: &str| fields.iter().position(|f| f.name == name);
        let all = |names: &[&str]| names.iter().filter_map(|n| at(n)).collect::<Vec<_>>();
        Ok(RowRules {
            total: at("total_installment_count"),
            outstanding: at("outstanding_installment_count"),
            paid: at("paid_installment_count"),
            original: at("original_loan_amount"),
            balance: at("outstanding_principal_balance"),
            start: at("loan_start_date"),
            first: at("first_payment_date"),
            maturity: at("final_maturity_date"),
            amount: at("installment_amount"),
            principal: at("principal_component"),
            components: all(&[
                "principal_component",
                "interest_component",
                "kkdf_component",
                "bsmv_component",
            ]),
            status: at("installment_status"),
            actual: at("actual_payment_date"),
            // NEDEN prefix: "remaining_*" are exactly the four outstanding components;
            // the profiler (expected_real.json) counts X015 the same way.
            remaining: (0..fields.len())
                .filter(|&i| fields[i].name.starts_with("remaining_"))
                .collect(),
            tolerance: contract.decimal_param("X010", "tolerance")?,
        })
    }

    pub fn check(&self, cells: &[Option<Value>]) -> Vec<Hit> {
        let num = |i: Option<usize>| i.and_then(|i| cells[i].as_ref()?.as_decimal());
        let date = |i: Option<usize>| match i.and_then(|i| cells[i].as_ref()) {
            Some(Value::Date(d)) => Some(*d),
            _ => None,
        };
        let mut hits = Vec::new();

        if let (Some(t), Some(o), Some(p)) =
            (num(self.total), num(self.outstanding), num(self.paid))
        {
            if t.is_zero() {
                hits.push(("V011", "total_installment_count", t.to_string()));
            }
            // NEDEN checked: parse_int bounds the counters to i32, but no panic path is
            // allowed on user data; an unrepresentable sum is V004.
            match p.checked_add(o) {
                None => hits.push(("V004", "paid_installment_count", "overflow".into())),
                Some(sum) if sum != t => {
                    hits.push(("X007", "paid_installment_count", format!("{p}+{o}!={t}")))
                }
                Some(_) => {}
            }
            if o > t {
                hits.push(("X008", "outstanding_installment_count", format!("{o}>{t}")));
            }
        }
        if let (Some(b), Some(orig)) = (num(self.balance), num(self.original)) {
            if b > orig {
                hits.push((
                    "X011",
                    "outstanding_principal_balance",
                    format!("{b}>{orig}"),
                ));
            }
        }
        let later = |a: Option<NaiveDate>, b: Option<NaiveDate>| matches!((a, b), (Some(a), Some(b)) if a > b);
        if later(date(self.start), date(self.first)) {
            hits.push((
                "D001",
                "loan_start_date",
                pair(date(self.start), date(self.first)),
            ));
        }
        if later(date(self.first), date(self.maturity)) {
            hits.push((
                "D002",
                "first_payment_date",
                pair(date(self.first), date(self.maturity)),
            ));
        }

        if let (Some(a), Some(p)) = (num(self.amount), num(self.principal)) {
            if a < p {
                hits.push(("X009", "installment_amount", format!("{a}<{p}")));
            }
        }
        let parts: Option<Vec<Decimal>> = self.components.iter().map(|&i| num(Some(i))).collect();
        if let (Some(a), Some(parts)) = (num(self.amount), parts) {
            // NEDEN checked: money is capped below 1e18 by parse_money, but a panic here
            // would end the run without a report (exit 101); overflow is reported as V004.
            let sum = parts
                .iter()
                .try_fold(Decimal::ZERO, |acc, p| acc.checked_add(*p));
            match sum.and_then(|sum| Some((sum, a.checked_sub(sum)?))) {
                None => hits.push(("V004", "installment_amount", "overflow".into())),
                Some((sum, diff)) => {
                    if self.components.len() == 4 && diff.abs() > self.tolerance {
                        hits.push(("X010", "installment_amount", format!("{a}!={sum}")));
                    }
                }
            }
        }
        let status = self.status.and_then(|i| match &cells[i] {
            Some(Value::Code(c)) => Some(*c),
            _ => None,
        });
        // NEDEN: an actual_payment_date cell that failed to parse is None here too, so
        // D005 may fire next to its N003; that row is rejected by the N003 anyway.
        let actual = self.actual.map(|i| cells[i].is_some());
        match (status, actual) {
            (Some("PAID"), Some(false)) => {
                hits.push(("D005", "actual_payment_date", String::new()))
            }
            (Some("OPEN"), Some(true)) => {
                let v = pair(date(self.actual), None);
                hits.push(("D006", "actual_payment_date", v));
            }
            _ => {}
        }
        if status == Some("PAID") {
            let positive = self
                .remaining
                .iter()
                .find(|&&i| num(Some(i)).is_some_and(|d| d > Decimal::ZERO));
            if let Some(&i) = positive {
                let v = num(Some(i)).unwrap_or_default().to_string();
                hits.push(("X015", "remaining_*", v));
            }
        }
        hits
    }
}

fn pair(a: Option<NaiveDate>, b: Option<NaiveDate>) -> String {
    let s = |d: Option<NaiveDate>| d.map(|d| d.to_string()).unwrap_or_default();
    match b {
        Some(_) => format!("{}>{}", s(a), s(b)),
        None => s(a),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::str::FromStr;

    fn contract() -> Contract {
        let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/fields.toml");
        Contract::load(std::path::Path::new(p)).unwrap()
    }

    fn rules_of(hits: &[Hit]) -> Vec<&'static str> {
        hits.iter().map(|h| h.0).collect()
    }

    fn dec(s: &str) -> Option<Value<'static>> {
        Some(Value::Num(Decimal::from_str(s).unwrap()))
    }

    /// Payment row: amount, p, i, k, b, status, remaining_principal.
    fn payment(amount: &str, parts: [&str; 4], status: &'static str, rem: &str) -> Vec<Hit> {
        let c = contract();
        let fields = c.fields_for("RETAIL", "payment").unwrap();
        let rr = RowRules::new(fields, &c).unwrap();
        let mut cells: Vec<Option<Value>> = vec![None; fields.len()];
        let set = |cells: &mut Vec<Option<Value>>, name: &str, v| {
            cells[fields.iter().position(|f| f.name == name).unwrap()] = v;
        };
        set(&mut cells, "installment_amount", dec(amount));
        for (n, v) in [
            "principal_component",
            "interest_component",
            "kkdf_component",
            "bsmv_component",
        ]
        .iter()
        .zip(parts)
        {
            set(&mut cells, n, dec(v));
        }
        set(&mut cells, "installment_status", Some(Value::Code(status)));
        set(&mut cells, "remaining_principal", dec(rem));
        rr.check(&cells)
    }

    #[test]
    fn component_sum_uses_tolerance() {
        assert!(
            !rules_of(&payment("100.01", ["100", "0", "0", "0"], "OPEN", "0")).contains(&"X010")
        );
        assert!(
            rules_of(&payment("100.02", ["100", "0", "0", "0"], "OPEN", "0")).contains(&"X010")
        );
    }

    #[test]
    fn paid_rules() {
        let hits = rules_of(&payment("100", ["100", "0", "0", "0"], "PAID", "5"));
        assert!(hits.contains(&"X015") && hits.contains(&"D005"));
        let hits = rules_of(&payment("50", ["60", "0", "0", "0"], "OPEN", "0"));
        assert!(hits.contains(&"X009") && hits.contains(&"X010"));
    }

    #[test]
    fn credit_counters() {
        let c = contract();
        let fields = c.fields_for("COMMERCIAL", "credit").unwrap();
        let rr = RowRules::new(fields, &c).unwrap();
        let mut cells: Vec<Option<Value>> = vec![None; fields.len()];
        let at = |n: &str| fields.iter().position(|f| f.name == n).unwrap();
        cells[at("total_installment_count")] = Some(Value::Int(0));
        cells[at("outstanding_installment_count")] = Some(Value::Int(1));
        cells[at("paid_installment_count")] = Some(Value::Int(0));
        assert_eq!(rules_of(&rr.check(&cells)), ["V011", "X007", "X008"]);
    }
}
