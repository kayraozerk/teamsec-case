//! Rule counters and bounded samples -> report JSON (plan §6.1).
//!
//! Memory stays bounded whatever the file size: counters are one integer per rule id,
//! samples are capped per rule and in total, unmapped values are capped per field.
//! NEDEN: no structure here grows with the number of rows (plan §3.7).

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use anyhow::{Context, Result};
use serde::Serialize;

use crate::contract::{Contract, Severity};

#[derive(Debug, Serialize)]
pub struct Sample {
    pub row: u64,
    pub field: String,
    pub value: String,
}

#[derive(Debug, Serialize)]
pub struct Report {
    pub rows_read: u64,
    pub rows_written: u64,
    pub error_count: u64,
    pub warning_count: u64,
    pub counts: BTreeMap<&'static str, u64>,
    pub severities: BTreeMap<&'static str, &'static str>,
    pub samples: BTreeMap<&'static str, Vec<Sample>>,
    pub normalizations: BTreeMap<&'static str, u64>,
    pub unmapped: BTreeMap<String, BTreeSet<String>>,
    pub engine: &'static str,
    pub engine_version: &'static str,
    #[serde(skip)]
    limits: Limits,
    #[serde(skip)]
    samples_total: usize,
}

#[derive(Debug)]
struct Limits {
    per_rule: usize,
    total: usize,
    value_chars: usize,
    unmapped: usize,
}

impl Report {
    pub fn new(contract: &Contract, per_rule: Option<usize>) -> Report {
        let m = &contract.meta;
        Report {
            rows_read: 0,
            rows_written: 0,
            error_count: 0,
            warning_count: 0,
            counts: BTreeMap::new(),
            severities: BTreeMap::new(),
            samples: BTreeMap::new(),
            normalizations: BTreeMap::new(),
            unmapped: BTreeMap::new(),
            engine: "rust",
            engine_version: env!("CARGO_PKG_VERSION"),
            limits: Limits {
                per_rule: per_rule.unwrap_or(m.max_samples_per_rule),
                total: m.max_samples_total,
                value_chars: m.max_sample_value_chars,
                unmapped: m.max_unmapped_distinct,
            },
            samples_total: 0,
        }
    }

    /// Count one occurrence of `rule`; returns its severity (read from the contract).
    pub fn bump(
        &mut self,
        contract: &Contract,
        rule: &'static str,
        row: u64,
        field: &str,
        value: &str,
    ) -> Severity {
        let severity = contract.severity(rule);
        *self.counts.entry(rule).or_insert(0) += 1;
        self.severities.entry(rule).or_insert(severity.as_str());
        match severity {
            Severity::Error => self.error_count += 1,
            Severity::Warning => self.warning_count += 1,
            Severity::Fix => *self.normalizations.entry(rule).or_insert(0) += 1,
        }
        // NEDEN no FIX samples: N002 fires on every date; it would eat the 200-sample budget
        // that the ERROR/WARNING rows need for the validation screen.
        if severity != Severity::Fix && self.samples_total < self.limits.total {
            let list = self.samples.entry(rule).or_default();
            if list.len() < self.limits.per_rule {
                list.push(Sample {
                    row,
                    field: field.to_string(),
                    value: value.chars().take(self.limits.value_chars).collect(),
                });
                self.samples_total += 1;
            }
        }
        severity
    }

    /// Remember an unknown category value (distinct, at most N per field).
    pub fn unmapped(&mut self, field: &str, key: String) {
        let set = self.unmapped.entry(field.to_string()).or_default();
        if set.len() < self.limits.unmapped {
            set.insert(key);
        }
    }

    pub fn write(&self, path: &Path) -> Result<()> {
        let json = serde_json::to_vec_pretty(self)?;
        std::fs::write(path, json).with_context(|| format!("cannot write {}", path.display()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn contract() -> Contract {
        let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/fields.toml");
        Contract::load(Path::new(p)).unwrap()
    }

    #[test]
    fn samples_are_bounded_per_rule_and_total() {
        let c = contract();
        let mut r = Report::new(&c, Some(3));
        for i in 0..10 {
            r.bump(&c, "X010", i, "installment_amount", &"x".repeat(500));
        }
        assert_eq!(r.counts["X010"], 10);
        assert_eq!(r.samples["X010"].len(), 3);
        assert_eq!(r.samples["X010"][0].value.chars().count(), 200);
        assert_eq!(r.warning_count, 10);
        let mut r = Report::new(&c, Some(1000));
        for i in 0..500 {
            r.bump(&c, "X009", i, "f", "v");
        }
        assert_eq!(r.samples["X009"].len(), 200);
    }

    #[test]
    fn fix_rules_go_to_normalizations_without_samples() {
        let c = contract();
        let mut r = Report::new(&c, None);
        r.bump(&c, "N002", 1, "d", "20240101");
        assert_eq!(r.normalizations["N002"], 1);
        assert!(!r.samples.contains_key("N002"));
        assert_eq!(r.severities["N002"], "FIX");
    }

    #[test]
    fn unmapped_is_distinct_and_capped() {
        let c = contract();
        let mut r = Report::new(&c, None);
        for i in 0..100 {
            r.unmapped("installment_status", format!("X{}", i % 60));
        }
        assert_eq!(r.unmapped["installment_status"].len(), 50);
    }
}
