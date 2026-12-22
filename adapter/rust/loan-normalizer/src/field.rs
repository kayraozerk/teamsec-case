//! One cell -> typed value: trim (N001), type dispatch to normalize.rs / rate.rs,
//! required check (V001) and the field's min/max bounds (compared as Decimal, never float).

use std::fmt::Write as _;

use chrono::NaiveDate;
use rust_decimal::Decimal;

use crate::contract::{Contract, FieldDef, FieldType, RateUnit};
use crate::normalize::{self, FieldError, Outcome, Parsed};
use crate::rate::parse_rate;

#[derive(Debug, Clone, PartialEq)]
pub enum Value<'a> {
    Date(NaiveDate),
    /// money (already at money scale), rate (fraction, normalized) or decimal
    Num(Decimal),
    Int(i64),
    /// id / text, borrowed from the input record
    Text(&'a str),
    /// canonical enum code, borrowed from the contract
    Code(&'a str),
    Bool(bool),
}

impl Value<'_> {
    pub fn as_decimal(&self) -> Option<Decimal> {
        match self {
            Value::Num(d) => Some(*d),
            Value::Int(i) => Some(Decimal::from(*i)),
            _ => None,
        }
    }

    /// Output form for PostgreSQL COPY (CSV): ISO dates, `true`/`false`, plain decimals.
    pub fn write_to(&self, out: &mut String) {
        // NEDEN unwrap-free: writing to a String cannot fail, the Result is discarded.
        let _ = match self {
            Value::Date(d) => write!(out, "{}", d.format("%Y-%m-%d")),
            Value::Num(d) => write!(out, "{d}"),
            Value::Int(i) => write!(out, "{i}"),
            Value::Text(s) | Value::Code(s) => {
                out.push_str(s);
                Ok(())
            }
            Value::Bool(b) => write!(out, "{b}"),
        };
    }
}

/// Result of one cell. `value` has the plan shape: Ok(None) = NULL, Err = rule id.
#[derive(Debug)]
pub struct Cell<'a> {
    pub value: Result<Option<Value<'a>>, FieldError>,
    /// outer whitespace was trimmed (N001)
    pub trimmed: bool,
    /// conversion rule of a successful parse (N002/N004/N005/N006/N008/N010/N013)
    pub note: Option<&'static str>,
    /// min/max rule broken by the value (V005, V017, V019, ...). NEDEN separate from
    /// `value`: a WARNING bound (V019) must keep the value; only a runtime ERROR
    /// severity suppresses the row (pipeline.rs), so the value is never dropped here.
    pub bound: Option<&'static str>,
}

/// Warehouse `smallint` columns (adapter/migrations/0002_warehouse_tables.py); every other
/// int column is `integer`, which parse_int already enforces.
/// NEDEN: a value COPY cannot store would turn a REJECTED-with-report into a FAILED job.
const SMALLINT_FIELDS: &[&str] = &["internal_credit_rating"];

/// Parameters read once from the contract.
pub struct Ctx<'c> {
    pub contract: &'c Contract,
    pub id_max_len: usize,
}

impl<'c> Ctx<'c> {
    pub fn new(contract: &'c Contract) -> Ctx<'c> {
        let id_max_len = contract.int_param("V002", "max_length").unwrap_or(64);
        Ctx {
            contract,
            id_max_len: usize::try_from(id_max_len).unwrap_or(64),
        }
    }
}

fn map<T, U>(o: Outcome<T>, f: impl FnOnce(T) -> U) -> Outcome<U> {
    o.map(|p| {
        p.map(|Parsed { value, note }| Parsed {
            value: f(value),
            note,
        })
    })
}

pub fn parse_cell<'a>(def: &'a FieldDef, raw: &'a str, ctx: &Ctx<'a>) -> Cell<'a> {
    let s = raw.trim();
    let c = ctx.contract;
    let parsed: Outcome<Value<'a>> = match def.ty {
        FieldType::Id => map(normalize::parse_id(s, ctx.id_max_len), Value::Text),
        // NEDEN: text is only trimmed (plan §3.3 "Metin"); undocumented codes stay as-is.
        FieldType::Text if s.is_empty() => Ok(None),
        // NEDEN V004: PostgreSQL text cannot hold a NUL byte; COPY would fail the job.
        FieldType::Text if s.contains('\0') => Err(FieldError::new("V004")),
        FieldType::Text => Ok(Some(Parsed {
            value: Value::Text(s),
            note: None,
        })),
        FieldType::Int => match normalize::parse_int(s) {
            Ok(Some(p))
                if SMALLINT_FIELDS.contains(&def.name.as_str())
                    && i16::try_from(p.value).is_err() =>
            {
                Err(FieldError::new("V004"))
            }
            other => map(other, Value::Int),
        },
        FieldType::Money => map(normalize::parse_money(s, c.meta.money_scale), Value::Num),
        FieldType::Decimal => map(normalize::parse_decimal(s), Value::Num),
        FieldType::Rate => {
            let unit = def.unit.unwrap_or(RateUnit::Fraction); // load() guarantees Some
            map(parse_rate(s, unit, c.meta.rate_scale), Value::Num)
        }
        FieldType::Date => map(normalize::parse_date(s, &c.meta.date_formats), Value::Date),
        FieldType::Enum => {
            let table = &c.enums[def.map.as_deref().unwrap_or_default()];
            map(
                normalize::map_enum(s, table, &def.extra_aliases),
                Value::Code,
            )
        }
        FieldType::Bool => {
            let table = &c.bools[def.map.as_deref().unwrap_or_default()];
            map(normalize::parse_bool(s, table), Value::Bool)
        }
    };
    let (value, note, bound) = match parsed {
        Ok(Some(p)) => {
            let bound = broken_bound(def, &p.value);
            (Ok(Some(p.value)), p.note, bound)
        }
        Ok(None) if def.required => (Err(FieldError::new("V001")), None, None),
        Ok(None) => (Ok(None), None, None),
        Err(e) => (Err(e), None, None),
    };
    Cell {
        value,
        trimmed: s.len() != raw.len(),
        note,
        bound,
    }
}

/// The min/max rule this value breaks, if any (Decimal compare, never float).
fn broken_bound(def: &FieldDef, v: &Value) -> Option<&'static str> {
    let d = v.as_decimal()?;
    match (def.min, def.max) {
        (Some((min, rule)), _) if d < min => Some(rule),
        (_, Some((max, rule))) if d > max => Some(rule),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn contract() -> Contract {
        let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/fields.toml");
        Contract::load(std::path::Path::new(p)).unwrap()
    }

    fn field<'a>(c: &'a Contract, kind: &str, name: &str) -> &'a FieldDef {
        let list = c.fields_for("COMMERCIAL", kind).unwrap();
        list.iter().find(|f| f.name == name).unwrap()
    }

    #[test]
    fn required_empty_optional_empty_and_invalid_differ() {
        let c = contract();
        let ctx = Ctx::new(&c);
        let req = field(&c, "payment", "scheduled_payment_date");
        let opt = field(&c, "payment", "actual_payment_date");
        assert_eq!(parse_cell(req, "", &ctx).value.unwrap_err().rule, "V001");
        assert_eq!(parse_cell(opt, " ", &ctx).value, Ok(None));
        assert_eq!(
            parse_cell(opt, "2024/01/01", &ctx).value.unwrap_err().rule,
            "N003"
        );
    }

    #[test]
    fn field_bounds_use_contract_rules() {
        let c = contract();
        let ctx = Ctx::new(&c);
        let pd = field(&c, "credit", "default_probability");
        assert_eq!(parse_cell(pd, "1.2", &ctx).bound, Some("V017"));
        assert_eq!(parse_cell(pd, "-0.1", &ctx).bound, Some("V017"));
        let nominal = field(&c, "credit", "nominal_interest_rate");
        assert_eq!(
            parse_cell(nominal, "100", &ctx)
                .value
                .unwrap()
                .unwrap()
                .as_decimal(),
            Some(Decimal::ONE)
        );
        // a WARNING bound keeps the value
        let cell = parse_cell(nominal, "100.01", &ctx);
        assert_eq!(cell.bound, Some("V019"));
        assert!(cell.value.unwrap().is_some());
        let amount = field(&c, "payment", "installment_amount");
        assert_eq!(parse_cell(amount, "0", &ctx).bound, Some("V007"));
    }

    #[test]
    fn warehouse_ranges_and_nul() {
        let c = contract();
        let ctx = Ctx::new(&c);
        let rating = field(&c, "credit", "internal_credit_rating");
        assert_eq!(
            parse_cell(rating, "40000", &ctx).value.unwrap_err().rule,
            "V004"
        );
        assert!(parse_cell(rating, "32767", &ctx).value.is_ok());
        let region = field(&c, "credit", "customer_region_code");
        assert_eq!(
            parse_cell(region, "R\u{0}1", &ctx).value.unwrap_err().rule,
            "V004"
        );
    }

    #[test]
    fn trim_is_reported_separately() {
        let c = contract();
        let ctx = Ctx::new(&c);
        let status = field(&c, "payment", "installment_status");
        let cell = parse_cell(status, " K ", &ctx);
        assert!(cell.trimmed);
        assert_eq!(cell.note, Some("N008"));
        assert_eq!(cell.value.unwrap(), Some(Value::Code("PAID")));
    }
}
