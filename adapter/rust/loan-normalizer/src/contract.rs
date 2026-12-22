//! fields.toml -> typed contract (plan §3.2, §6.2).
//!
//! The Rust side accepts exactly the TOML that `adapter/contract.py` accepts and repeats its
//! consistency checks. NEDEN: a typo in fields.toml must stop the run with exit 3 before a
//! single row is read, instead of silently skipping a rule.
//!
//! Severities are NEVER hardcoded in Rust: every rule id the binary can emit must exist in
//! `[rules]`, and its severity is read from there at runtime (`V011 = "ERROR"` flips the
//! behaviour without recompiling).

use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::str::FromStr;

use anyhow::{anyhow, bail, Context, Result};
use rust_decimal::Decimal;
use serde::Deserialize;

use crate::normalize::normalize_key;

/// Every rule id this binary may emit. Checked against `[rules]` on load.
pub const RUST_RULES: &[&str] = &[
    "F001", "F003", "F004", "F005", "F006", "F007", "F008", "F009", "F011", "F012", "F013", "V001",
    "V002", "V004", "V005", "V008", "V011", "V016", "V018", "N001", "N002", "N003", "N004", "N005",
    "N006", "N008", "N009", "N010", "N013", "D001", "D002", "D005", "D006", "X007", "X008", "X009",
    "X010", "X011", "X015",
];

/// The three date formats plan §3.3 allows. NEDEN: `parse_date` has one match arm per
/// format, so an unknown format string in the TOML would silently never match; reject it.
pub const KNOWN_DATE_FORMATS: &[&str] = &["%Y%m%d", "%d.%m.%Y", "%Y-%m-%d"];

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Deserialize)]
pub enum Severity {
    #[serde(rename = "FIX")]
    Fix,
    #[serde(rename = "WARNING")]
    Warning,
    #[serde(rename = "ERROR")]
    Error,
}

impl Severity {
    pub fn as_str(self) -> &'static str {
        match self {
            Severity::Fix => "FIX",
            Severity::Warning => "WARNING",
            Severity::Error => "ERROR",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum FieldType {
    Id,
    Text,
    Int,
    Money,
    Decimal,
    Rate,
    Date,
    Enum,
    Bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RateUnit {
    Percent,
    Fraction,
}

#[derive(Debug, Deserialize)]
pub struct Meta {
    pub contract_version: i64,
    pub date_formats: Vec<String>,
    pub money_scale: u32,
    #[serde(default = "default_rate_scale")]
    pub rate_scale: u32,
    pub max_samples_per_rule: usize,
    pub max_samples_total: usize,
    #[serde(default = "default_value_chars")]
    pub max_sample_value_chars: usize,
    #[serde(default = "default_unmapped")]
    pub max_unmapped_distinct: usize,
}

fn default_rate_scale() -> u32 {
    10
}
fn default_value_chars() -> usize {
    200
}
fn default_unmapped() -> usize {
    50
}

#[derive(Debug, Deserialize)]
#[serde(untagged)]
enum RawRule {
    Plain(Severity),
    Table(toml::Table),
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RawField {
    name: String,
    column: Option<String>,
    #[serde(rename = "type")]
    ty: FieldType,
    required: bool,
    unit: Option<RateUnit>,
    map: Option<String>,
    min: Option<String>,
    max: Option<String>,
    min_rule: Option<String>,
    max_rule: Option<String>,
    profile: String,
}

#[derive(Debug, Deserialize)]
struct RawSection {
    credit: Vec<RawField>,
}

#[derive(Debug, Deserialize)]
struct RawContract {
    meta: Meta,
    rules: BTreeMap<String, RawRule>,
    enums: BTreeMap<String, BTreeMap<String, Vec<String>>>,
    bools: BTreeMap<String, BTreeMap<String, Vec<String>>>,
    retail: RawSection,
    commercial: RawSection,
    payment: Vec<RawField>,
}

#[derive(Debug)]
pub struct Rule {
    pub severity: Severity,
    pub params: toml::Table,
}

/// A bound on the normalized value: (limit, rule id fired when broken).
pub type Bound = (Decimal, &'static str);

#[derive(Debug, Clone)]
pub struct FieldDef {
    pub name: String,
    /// Warehouse column name (`column` if set, else `name`).
    pub column: String,
    pub ty: FieldType,
    pub required: bool,
    pub unit: Option<RateUnit>,
    pub map: Option<String>,
    pub min: Option<Bound>,
    pub max: Option<Bound>,
    /// `--extra-aliases` for this field: normalized alias key -> canonical code.
    pub extra_aliases: HashMap<String, String>,
}

impl FieldDef {
    /// A field with only a type (used by the vector tests): type-default bounds apply.
    pub fn synthetic(ty: FieldType, unit: Option<RateUnit>, map: Option<&str>) -> FieldDef {
        FieldDef {
            name: "value".into(),
            column: "value".into(),
            ty,
            required: false,
            unit,
            map: map.map(str::to_string),
            min: default_min(ty),
            max: None,
            extra_aliases: HashMap::new(),
        }
    }
}

/// NEDEN type defaults: "money negative = V005" and "rate negative = V018" are type rules
/// (plan §3.5); a money/rate field without an explicit `min` must still reject negatives.
fn default_min(ty: FieldType) -> Option<Bound> {
    match ty {
        FieldType::Money => Some((Decimal::ZERO, "V005")),
        FieldType::Rate => Some((Decimal::ZERO, "V018")),
        _ => None,
    }
}

#[derive(Debug)]
pub struct Contract {
    pub meta: Meta,
    pub rules: HashMap<String, Rule>,
    pub enums: HashMap<String, HashMap<String, String>>,
    pub bools: HashMap<String, HashMap<String, bool>>,
    fields: HashMap<(String, String), Vec<FieldDef>>,
}

impl Contract {
    pub fn load(path: &Path) -> Result<Contract> {
        let text = std::fs::read_to_string(path)
            .with_context(|| format!("cannot read contract {}", path.display()))?;
        Contract::parse(&text)
    }

    pub fn parse(text: &str) -> Result<Contract> {
        let raw: RawContract = toml::from_str(text).context("fields.toml does not parse")?;
        for fmt in &raw.meta.date_formats {
            if !KNOWN_DATE_FORMATS.contains(&fmt.as_str()) {
                bail!("[meta] date format {fmt:?} has no parser branch (normalize.rs)");
            }
        }
        let mut rules = HashMap::new();
        for (id, rule) in raw.rules {
            let rule = match rule {
                RawRule::Plain(severity) => Rule {
                    severity,
                    params: toml::Table::new(),
                },
                RawRule::Table(mut table) => {
                    let sev = table
                        .remove("severity")
                        .ok_or_else(|| anyhow!("rule {id}: table without 'severity'"))?;
                    let severity: Severity = sev
                        .try_into()
                        .map_err(|_| anyhow!("rule {id}: severity must be FIX/WARNING/ERROR"))?;
                    Rule {
                        severity,
                        params: table,
                    }
                }
            };
            rules.insert(id, rule);
        }
        for id in RUST_RULES {
            if !rules.contains_key(*id) {
                bail!("rule {id} is emitted by loan-normalizer but missing in [rules]");
            }
        }
        let enums = raw
            .enums
            .iter()
            .map(|(n, m)| Ok((n.clone(), alias_map("enums", n, m, |c| Ok(c.to_string()))?)))
            .collect::<Result<HashMap<_, _>>>()?;
        let bools = raw
            .bools
            .iter()
            .map(|(n, m)| Ok((n.clone(), alias_map("bools", n, m, bool_key)?)))
            .collect::<Result<HashMap<_, _>>>()?;
        let mut contract = Contract {
            meta: raw.meta,
            rules,
            enums,
            bools,
            fields: HashMap::new(),
        };
        let payment = contract.field_list("payment", raw.payment)?;
        let retail = contract.field_list("retail.credit", raw.retail.credit)?;
        let commercial = contract.field_list("commercial.credit", raw.commercial.credit)?;
        // NEDEN: both loan types send the same payment-plan header (plan §3.1).
        let key = |t: &str, k: &str| (t.to_string(), k.to_string());
        contract.fields.insert(key("RETAIL", "credit"), retail);
        contract
            .fields
            .insert(key("COMMERCIAL", "credit"), commercial);
        contract
            .fields
            .insert(key("RETAIL", "payment"), payment.clone());
        contract
            .fields
            .insert(key("COMMERCIAL", "payment"), payment);
        Ok(contract)
    }

    pub fn fields_for(&self, loan_type: &str, kind: &str) -> Result<&[FieldDef]> {
        self.fields
            .get(&(loan_type.to_uppercase(), kind.to_string()))
            .map(Vec::as_slice)
            .ok_or_else(|| anyhow!("no field list for {loan_type}/{kind}"))
    }

    pub fn severity(&self, rule: &str) -> Severity {
        // NEDEN expect: load() verified every emitted id and every min/max rule exists.
        self.rules.get(rule).expect("rule checked at load").severity
    }

    /// A rule parameter given as a decimal STRING (`tolerance = "0.01"`).
    pub fn decimal_param(&self, rule: &str, key: &str) -> Result<Decimal> {
        let value = self.rules.get(rule).and_then(|r| r.params.get(key));
        match value.and_then(|v| v.as_str()) {
            Some(s) => Decimal::from_str(s).map_err(|e| anyhow!("{rule}.{key}: {e}")),
            None => bail!("rule {rule} needs a string parameter '{key}'"),
        }
    }

    /// An integer rule parameter (`max_record_bytes = 65536`), if present.
    pub fn int_param(&self, rule: &str, key: &str) -> Option<i64> {
        self.rules.get(rule)?.params.get(key)?.as_integer()
    }

    fn field_list(&self, where_: &str, raw: Vec<RawField>) -> Result<Vec<FieldDef>> {
        if raw.is_empty() {
            bail!("{where_}: expected a non-empty list");
        }
        let mut out: Vec<FieldDef> = Vec::with_capacity(raw.len());
        for f in raw {
            let def = self.field(where_, f)?;
            if out.iter().any(|o| o.name == def.name) {
                bail!("{where_}: duplicate field {:?}", def.name);
            }
            out.push(def);
        }
        Ok(out)
    }

    fn field(&self, where_: &str, f: RawField) -> Result<FieldDef> {
        let at = format!("{where_} ({})", f.name);
        if !["numeric", "categorical", "date", "id"].contains(&f.profile.as_str()) {
            bail!("{at}: unknown profile {:?}", f.profile);
        }
        match (f.ty, f.unit) {
            (FieldType::Rate, None) => bail!("{at}: rate needs unit percent|fraction"),
            (FieldType::Rate, Some(_)) | (_, None) => {}
            (_, Some(_)) => bail!("{at}: unit is only valid for rate fields"),
        }
        match (f.ty, &f.map) {
            (FieldType::Enum, Some(m)) if self.enums.contains_key(m) => {}
            (FieldType::Bool, Some(m)) if self.bools.contains_key(m) => {}
            (FieldType::Enum | FieldType::Bool, m) => bail!("{at}: map {m:?} not found"),
            (_, Some(_)) => bail!("{at}: map is only valid for enum/bool fields"),
            (_, None) => {}
        }
        let min = self
            .bound(&at, "min", f.min, f.min_rule)?
            .or(default_min(f.ty));
        let max = self.bound(&at, "max", f.max, f.max_rule)?;
        Ok(FieldDef {
            column: f.column.unwrap_or_else(|| f.name.clone()),
            name: f.name,
            ty: f.ty,
            required: f.required,
            unit: f.unit,
            map: f.map,
            min,
            max,
            extra_aliases: HashMap::new(),
        })
    }

    fn bound(
        &self,
        at: &str,
        which: &str,
        value: Option<String>,
        rule: Option<String>,
    ) -> Result<Option<Bound>> {
        match (value, rule) {
            (None, None) => Ok(None),
            (Some(v), Some(r)) => {
                if !self.rules.contains_key(&r) {
                    bail!("{at}: {which}_rule {r:?} is not defined in [rules]");
                }
                let limit = Decimal::from_str(&v).map_err(|_| anyhow!("{at}: bad {which}"))?;
                // NEDEN leak: a few dozen rule ids live for the whole (short) process; a
                // &'static str lets every FieldError/report key share one simple type.
                Ok(Some((limit, Box::leak(r.into_boxed_str()))))
            }
            _ => bail!("{at}: {which} and {which}_rule must be given together"),
        }
    }
}

fn bool_key(key: &str) -> Result<bool> {
    match key {
        "true" => Ok(true),
        "false" => Ok(false),
        other => bail!("bool map key must be 'true' or 'false', got {other:?}"),
    }
}

fn alias_map<T>(
    kind: &str,
    name: &str,
    raw: &BTreeMap<String, Vec<String>>,
    convert: impl Fn(&str) -> Result<T>,
) -> Result<HashMap<String, T>> {
    let mut out = HashMap::new();
    for (canonical, aliases) in raw {
        if aliases.is_empty() {
            bail!("{kind}.{name}.{canonical}: expected a non-empty list of aliases");
        }
        for alias in aliases {
            if *alias != normalize_key(alias) {
                bail!("{kind}.{name}: alias {alias:?} is not in NFKC+trim+upper form");
            }
            if out.insert(alias.clone(), convert(canonical)?).is_some() {
                bail!("{kind}.{name}: alias {alias:?} maps to two values");
            }
        }
    }
    Ok(out)
}

/// Load `--extra-aliases` JSON `{field: {alias: code}}` into the field definitions.
pub fn apply_extra_aliases(contract: &Contract, fields: &mut [FieldDef], json: &str) -> Result<()> {
    let raw: BTreeMap<String, BTreeMap<String, String>> =
        serde_json::from_str(json).context("--extra-aliases is not {field: {alias: code}}")?;
    for (field_name, aliases) in raw {
        let field = fields
            .iter_mut()
            .find(|f| f.name == field_name)
            .ok_or_else(|| anyhow!("--extra-aliases: unknown field {field_name:?}"))?;
        let map = match (field.ty, &field.map) {
            (FieldType::Enum, Some(m)) => &contract.enums[m],
            _ => bail!("--extra-aliases: {field_name:?} is not an enum field"),
        };
        for (alias, code) in aliases {
            // NEDEN: an alias may only point at an existing canonical code; an LLM that
            // invents a new code must not get it into the warehouse (plan §9).
            if !map.values().any(|c| *c == code) {
                bail!("--extra-aliases: {code:?} is not a canonical code of {field_name:?}");
            }
            field.extra_aliases.insert(normalize_key(&alias), code);
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn real() -> String {
        let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/fields.toml");
        std::fs::read_to_string(p).unwrap()
    }

    #[test]
    fn loads_real_contract() {
        let c = Contract::parse(&real()).unwrap();
        let f = c.fields_for("RETAIL", "credit").unwrap();
        assert_eq!(f.len(), 27);
        assert_eq!(f[3].column, "loan_status");
        assert_eq!(c.fields_for("commercial", "credit").unwrap().len(), 32);
        assert_eq!(c.fields_for("RETAIL", "payment").unwrap().len(), 14);
        assert_eq!(c.severity("V011"), Severity::Warning);
        assert_eq!(
            c.decimal_param("X010", "tolerance").unwrap().to_string(),
            "0.01"
        );
    }

    #[test]
    fn severity_comes_from_toml() {
        let text = real().replace("V011 = \"WARNING\"", "V011 = \"ERROR\"");
        assert_eq!(
            Contract::parse(&text).unwrap().severity("V011"),
            Severity::Error
        );
    }

    #[test]
    fn rejects_missing_rule_and_bad_severity() {
        assert!(Contract::parse(&real().replace("X015 = \"WARNING\"", "")).is_err());
        assert!(Contract::parse(&real().replace("X015 = \"WARNING\"", "X015 = \"WARN\"")).is_err());
    }

    #[test]
    fn rejects_unknown_field_key_and_date_format() {
        let bad = real().replace("profile = \"id\"", "profile = \"id\"\ncolour = \"red\"");
        assert!(Contract::parse(&bad).is_err());
        let bad = real().replace("\"%Y-%m-%d\"]", "\"%Y-%m-%d\", \"%Y/%m/%d\"]");
        assert!(Contract::parse(&bad).is_err());
    }

    #[test]
    fn extra_aliases_must_target_canonical_codes() {
        let c = Contract::parse(&real()).unwrap();
        let mut f = c.fields_for("RETAIL", "payment").unwrap().to_vec();
        apply_extra_aliases(&c, &mut f, r#"{"installment_status": {"kpl": "PAID"}}"#).unwrap();
        assert_eq!(f[9].extra_aliases["KPL"], "PAID");
        let bad = r#"{"installment_status": {"kpl": "SETTLED"}}"#;
        assert!(apply_extra_aliases(&c, &mut f, bad).is_err());
    }
}
