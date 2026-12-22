"""Run loan-normalizer on the 4 real CSVs and compare its report with expected_real.json.

Usage: python3 scripts/check_rust_real.py [--bin PATH] [--data-dir data/raw]
Exit 0 = every check PASS, 1 = at least one FAIL, 2 = binary or CSVs missing.

NEDEN a separate script (not only a pytest): it can be run by hand after a contract edit
and see a PASS/FAIL table per (loan type, file, rule). Stdlib only, never imports Django.
Expected numbers come from tests/fixtures/expected_real.json (AGENTS.md rule 7), never
from this file.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = ROOT / "adapter" / "contracts" / "fields.toml"
EXPECTED = ROOT / "tests" / "fixtures" / "expected_real.json"
DEFAULT_BIN = (
    ROOT / "adapter" / "rust" / "loan-normalizer" / "target" / "release" / "loan-normalizer"
)
FILES = {"credit": "{t}_credit_masked.csv", "payment": "{t}_payment_plan_masked.csv"}

# In-row rules that the Rust binary counts, per file kind (plan §3.5 "Yer = Rust").
RULES = {
    "credit": ("X007", "X008", "X011", "V011", "D001", "D002"),
    "payment": ("X009", "X010", "X015", "D005", "D006"),
}


def resolve_binary(explicit: str | None = None) -> Path | None:
    """--bin > $LOAN_NORMALIZER_BIN > the local release build. None if not found."""
    for candidate in (explicit, os.environ.get("LOAN_NORMALIZER_BIN"), str(DEFAULT_BIN)):
        if not candidate:
            continue
        path = Path(candidate)
        if not path.is_absolute() and os.sep not in candidate:
            found = shutil.which(candidate)
            path = Path(found) if found else ROOT / candidate
        elif not path.is_absolute():
            path = ROOT / path
        if path.is_file():
            return path
    return None


def percent_rate_columns(loan_type: str) -> list[str]:
    """Rate fields with unit = percent: where N013 (unitless 0 < x < 1) can fire."""
    raw = tomllib.loads(CONTRACT.read_text(encoding="utf-8"))
    fields = raw[loan_type.lower()]["credit"]
    return [f["name"] for f in fields if f.get("type") == "rate" and f.get("unit") == "percent"]


def expected_checks(expected: dict, loan_type: str, kind: str) -> dict[str, int]:
    """Expected report numbers for one file, all derived from expected_real.json."""
    block = expected["types"][loan_type]
    facts = block["files"][kind]
    checks = {"exit_code": 0, "error_count": 0, "rows_read": facts["rows"]}
    for rule in RULES[kind]:
        checks[rule] = block["rules"][rule]
    if kind == "credit":
        cols = facts["columns"]
        # NEDEN: N013 = unitless 0 < x < 1 in a percent column; the profiler measures it
        # per column as `open_0_1_rate`.
        checks["N013"] = sum(
            cols[c]["numeric"]["open_0_1_rate"] for c in percent_rate_columns(loan_type)
        )
        # NEDEN: V019 = normalized nominal rate > 1, i.e. raw percent value > 100.
        checks["V019"] = block["highlights"]["nominal_rate_gt_100"]
    return checks


def run_one(binary: Path, data_dir: Path, loan_type: str, kind: str, work: Path) -> dict:
    src = data_dir / FILES[kind].format(t=loan_type.lower())
    report_path = work / f"{loan_type}-{kind}.json"
    proc = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        [
            str(binary),
            "--contract",
            str(CONTRACT),
            "--loan-type",
            loan_type,
            "--kind",
            kind,
            "--input",
            str(src),
            "--output",
            str(work / f"{loan_type}-{kind}.csv"),
            "--report",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    counts = report.get("counts", {})
    actual = {
        "exit_code": proc.returncode,
        "error_count": report.get("error_count"),
        "rows_read": report.get("rows_read"),
    }
    for rule in (*RULES[kind], "N013", "V019"):
        actual[rule] = counts.get(rule, 0)
    return actual


def check(binary: Path, data_dir: Path) -> list[tuple[str, str, str, object, object, bool]]:
    """Rows of (loan_type, kind, check, expected, actual, ok)."""
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for loan_type in ("RETAIL", "COMMERCIAL"):
            for kind in ("credit", "payment"):
                actual = run_one(binary, data_dir, loan_type, kind, Path(tmp))
                for name, want in expected_checks(expected, loan_type, kind).items():
                    got = actual.get(name)
                    rows.append((loan_type, kind, name, want, got, got == want))
    return rows


def missing_inputs(data_dir: Path) -> list[str]:
    return [
        FILES[k].format(t=t)
        for t in ("retail", "commercial")
        for k in FILES
        if not (data_dir / FILES[k].format(t=t)).exists()
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bin")
    parser.add_argument("--data-dir", default=str(ROOT / "data" / "raw"))
    args = parser.parse_args()
    binary = resolve_binary(args.bin)
    data_dir = Path(args.data_dir)
    if binary is None:
        print("loan-normalizer binary not found (cargo build --release)", file=sys.stderr)
        return 2
    if missing := missing_inputs(data_dir):
        print(f"missing CSVs in {data_dir}: {missing}", file=sys.stderr)
        return 2
    rows = check(binary, data_dir)
    print(f"{'type':<11}{'file':<9}{'check':<12}{'expected':>10}{'actual':>10}  result")
    for loan_type, kind, name, want, got, ok in rows:
        print(
            f"{loan_type:<11}{kind:<9}{name:<12}{want!s:>10}{got!s:>10}  {'PASS' if ok else 'FAIL'}"
        )
    failed = sum(not r[-1] for r in rows)
    print(f"\n{len(rows) - failed}/{len(rows)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
