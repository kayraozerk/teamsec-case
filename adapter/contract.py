"""Load and check adapter/contracts/fields.toml (plan §3.2).

Python side of the field contract: pytest, profiling and the UI read field lists, maps and
rule severities from here. The Rust normalizer reads the same TOML file with serde.

NEDEN validation on load: a typo in fields.toml (unknown map, severity "WARN", duplicate
field) must fail loudly at startup / in test_contract.py, not as a confusing Rust error in
the middle of a sync.
"""

from __future__ import annotations

import tomllib
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent / "contracts" / "fields.toml"

SEVERITIES = frozenset({"FIX", "WARNING", "ERROR"})
FIELD_TYPES = frozenset({"id", "text", "int", "money", "decimal", "rate", "date", "enum", "bool"})
RATE_UNITS = frozenset({"percent", "fraction"})
PROFILES = frozenset({"numeric", "categorical", "date", "id"})
LOAN_TYPES = ("RETAIL", "COMMERCIAL")
KINDS = ("credit", "payment")
REQUIRED_META = (
    "contract_version",
    "date_formats",
    "money_scale",
    "max_samples_per_rule",
    "max_samples_total",
)
FIELD_KEYS = frozenset(
    {
        "name",
        "column",
        "type",
        "required",
        "unit",
        "map",
        "min",
        "max",
        "min_rule",
        "max_rule",
        "profile",
    }
)


class ContractError(ValueError):
    """fields.toml is malformed or inconsistent."""


def normalize_key(value: str) -> str:
    """Category lookup key: NFKC -> trim -> Unicode upper (plan §3.3).

    NEDEN default (not Turkish-locale) upper: Rust's str::to_uppercase does the same, so
    both sides agree; Turkish spellings are covered by listing both forms in the map.
    """
    return unicodedata.normalize("NFKC", value).strip().upper()


@dataclass(frozen=True)
class Rule:
    id: str
    severity: str
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    required: bool
    profile: str
    column: str
    unit: str | None = None
    map: str | None = None
    min: Decimal | None = None
    max: Decimal | None = None
    min_rule: str | None = None
    max_rule: str | None = None


@dataclass(frozen=True)
class Contract:
    meta: dict
    rules: dict[str, Rule]
    enums: dict[str, dict[str, str]]  # map name -> {alias key: canonical}
    bools: dict[str, dict[str, bool]]  # map name -> {alias key: True/False}
    fields: dict[tuple[str, str], tuple[Field, ...]]  # (loan_type, kind) -> fields

    def fields_for(self, loan_type: str, kind: str) -> tuple[Field, ...]:
        try:
            return self.fields[(loan_type.upper(), kind)]
        except KeyError:
            raise ContractError(f"no field list for {loan_type}/{kind}") from None

    def severity(self, rule_id: str) -> str:
        return self.rules[rule_id].severity


def _fail(msg: str) -> None:
    raise ContractError(msg)


def _parse_rules(raw: dict) -> dict[str, Rule]:
    rules = {}
    for rule_id, value in raw.items():
        if isinstance(value, str):
            severity, params = value, {}
        elif isinstance(value, dict) and "severity" in value:
            params = {k: v for k, v in value.items() if k != "severity"}
            severity = value["severity"]
        else:
            _fail(f"rule {rule_id}: expected a severity string or a table with 'severity'")
        if severity not in SEVERITIES:
            _fail(f"rule {rule_id}: severity {severity!r} not in {sorted(SEVERITIES)}")
        rules[rule_id] = Rule(rule_id, severity, params)
    return rules


def _parse_alias_map(kind: str, name: str, raw: dict, convert) -> dict:
    out: dict = {}
    for canonical, aliases in raw.items():
        if not isinstance(aliases, list) or not aliases:
            _fail(f"{kind}.{name}.{canonical}: expected a non-empty list of aliases")
        for alias in aliases:
            if alias != normalize_key(alias):
                _fail(f"{kind}.{name}: alias {alias!r} is not in NFKC+trim+upper form")
            if alias in out:
                _fail(f"{kind}.{name}: alias {alias!r} maps to two values")
            out[alias] = convert(canonical)
    return out


def _bool_value(key: str) -> bool:
    if key not in ("true", "false"):
        _fail(f"bool map key must be 'true' or 'false', got {key!r}")
    return key == "true"


def _decimal(where: str, value) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(f"{where}: bounds must be strings (Decimal, never float), got {value!r}")
    try:
        return Decimal(value)
    except InvalidOperation:
        _fail(f"{where}: {value!r} is not a decimal")


def _parse_field(where: str, raw: dict, contract: dict) -> Field:
    unknown = set(raw) - FIELD_KEYS
    if unknown:
        _fail(f"{where}: unknown keys {sorted(unknown)}")
    for key in ("name", "type", "required", "profile"):
        if key not in raw:
            _fail(f"{where}: missing key {key!r}")
    name, ftype = raw["name"], raw["type"]
    where = f"{where} ({name})"
    if ftype not in FIELD_TYPES:
        _fail(f"{where}: unknown type {ftype!r}")
    if not isinstance(raw["required"], bool):
        _fail(f"{where}: required must be true/false")
    if raw["profile"] not in PROFILES:
        _fail(f"{where}: unknown profile {raw['profile']!r}")
    unit, map_name = raw.get("unit"), raw.get("map")
    if ftype == "rate":
        if unit not in RATE_UNITS:
            _fail(f"{where}: rate needs unit in {sorted(RATE_UNITS)}, got {unit!r}")
    elif unit is not None:
        _fail(f"{where}: unit is only valid for rate fields")
    if ftype in ("enum", "bool"):
        table = "enums" if ftype == "enum" else "bools"
        if map_name not in contract.get(table, {}):
            _fail(f"{where}: map {map_name!r} not found under [{table}]")
    elif map_name is not None:
        _fail(f"{where}: map is only valid for enum/bool fields")
    for bound in ("min", "max"):
        rule = raw.get(f"{bound}_rule")
        if (raw.get(bound) is None) != (rule is None):
            _fail(f"{where}: {bound} and {bound}_rule must be given together")
        if rule is not None and rule not in contract.get("rules", {}):
            _fail(f"{where}: {bound}_rule {rule!r} is not defined in [rules]")
    return Field(
        name=name,
        type=ftype,
        required=raw["required"],
        profile=raw["profile"],
        column=raw.get("column", name),
        unit=unit,
        map=map_name,
        min=_decimal(f"{where}.min", raw.get("min")),
        max=_decimal(f"{where}.max", raw.get("max")),
        min_rule=raw.get("min_rule"),
        max_rule=raw.get("max_rule"),
    )


def _parse_field_list(where: str, raw_list, contract: dict) -> tuple[Field, ...]:
    if not isinstance(raw_list, list) or not raw_list:
        _fail(f"{where}: expected a non-empty [[{where}]] list")
    fields = tuple(_parse_field(f"{where}[{i}]", r, contract) for i, r in enumerate(raw_list))
    seen: set[str] = set()
    for f in fields:
        if f.name in seen:
            _fail(f"{where}: duplicate field {f.name!r}")
        seen.add(f.name)
    return fields


def load_contract(path: str | Path = DEFAULT_PATH) -> Contract:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)

    meta = raw.get("meta", {})
    for key in REQUIRED_META:
        if key not in meta:
            _fail(f"[meta] missing {key!r}")
    for section in ("rules", "enums", "bools", "retail", "commercial", "payment"):
        if section not in raw:
            _fail(f"missing section [{section}]")

    rules = _parse_rules(raw["rules"])
    enums = {n: _parse_alias_map("enums", n, m, str) for n, m in raw["enums"].items()}
    bools = {n: _parse_alias_map("bools", n, m, _bool_value) for n, m in raw["bools"].items()}
    payment = _parse_field_list("payment", raw["payment"], raw)
    fields = {}
    for loan_type in LOAN_TYPES:
        section = raw[loan_type.lower()]
        fields[(loan_type, "credit")] = _parse_field_list(
            f"{loan_type.lower()}.credit", section.get("credit"), raw
        )
        # NEDEN: both loan types send the same payment-plan header (plan §3.1).
        fields[(loan_type, "payment")] = payment
    return Contract(meta=meta, rules=rules, enums=enums, bools=bools, fields=fields)
