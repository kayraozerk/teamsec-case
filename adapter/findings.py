"""Validation findings: the common shape of what Rust and the SQL checks report (plan §3.5).

NEDEN one shape: the validation screen shows one list; it must not matter whether a rule was
checked by loan-normalizer (single row) or by PostgreSQL (several rows).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace

from adapter.contract import KINDS, Contract


@dataclass(frozen=True)
class Finding:
    """One rule's result for one file = one row of ctl_validation_summary."""

    rule_id: str
    severity: str  # FIX | WARNING | ERROR
    file: str  # credit | payment
    count: int
    samples: list[dict] = field(default_factory=list)  # [{"row", "field", "value"}], as in Rust


def rust_findings(rust_reports: list[dict]) -> list[Finding]:
    """Turn the two loan-normalizer reports, ordered [credit, payment], into findings.

    NEDEN the order matters: the Rust report JSON does not say which file it describes.
    """
    return [
        Finding(rule, report["severities"][rule], kind, count, report["samples"].get(rule, []))
        for kind, report in zip(KINDS, rust_reports, strict=True)
        for rule, count in report["counts"].items()
    ]


def has_errors(findings: list[Finding]) -> bool:
    return any(f.severity == "ERROR" for f in findings)


def limit_samples(findings: list[Finding], contract: Contract) -> list[Finding]:
    """Keep the report small (VA-07): samples are cut, `count` always stays the full number."""
    per_rule = contract.meta["max_samples_per_rule"]
    total = contract.meta["max_samples_total"]
    used: Counter[str] = Counter()  # samples kept so far, per rule id
    limited = []
    # NEDEN ERRORs first: when the budget runs out, the reason of a rejection keeps its samples.
    for f in sorted(findings, key=lambda f: (f.severity != "ERROR", f.rule_id, f.file)):
        # NEDEN per rule and not per file: V004 can come from credit AND payment; together they
        # share the same 10 places.
        room = min(per_rule - used[f.rule_id], total - used.total())
        samples = f.samples[:room]
        used[f.rule_id] += len(samples)
        limited.append(replace(f, samples=samples))
    return limited


def storable_samples(samples: list[dict]) -> list[dict]:
    """The samples with every NUL character written visibly as the four characters \\x00.

    NEDEN: a broken file can contain NUL (e.g. UTF-16 sent as UTF-8). It is legal UTF-8 and JSON,
    but PostgreSQL jsonb refuses it, and then the whole rejection report would be lost.
    NEDEN field too: an unknown column name comes from the file as well (F012).
    """
    return [
        {k: v.replace("\0", "\\x00") if isinstance(v, str) else v for k, v in sample.items()}
        for sample in samples
    ]
