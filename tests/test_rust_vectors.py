"""Contract parity: the shared vectors through the REAL binary (plan §6.4, P0).

`cargo test` checks the vectors at function level; this file checks the same vectors end to
end: a one-row CSV per vector is written, loan-normalizer runs on it, and the output column
and report counts must match. Skipped when the binary is not built (CI builds it first).

How a vector becomes a file: a known-good base row (payment or COMMERCIAL credit) gets the
vector input in one target column. The base row's own rules are measured per target and
subtracted, so the remaining counts are exactly the vector's rules.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import time
import tomllib
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.check_rust_real import CONTRACT, resolve_binary

ROOT = Path(__file__).resolve().parent.parent
VECTORS = ROOT / "adapter" / "contracts" / "normalization_cases.csv"
BINARY = resolve_binary()

pytestmark = pytest.mark.skipif(BINARY is None, reason="loan-normalizer binary not built")

PAYMENT_BASE = {
    "loan_account_number": "LOAN_1",
    "installment_number": "1",
    "actual_payment_date": "",
    "scheduled_payment_date": "2025-01-10",
    "installment_amount": "100.00",
    "principal_component": "80.00",
    "interest_component": "15.00",
    "kkdf_component": "3.00",
    "bsmv_component": "2.00",
    "installment_status": "OPEN",
    "remaining_principal": "0.00",
    "remaining_interest": "0.00",
    "remaining_kkdf": "0.00",
    "remaining_bsmv": "0.00",
}

CREDIT_VALUES = (
    "LOAN_1;V;CUST_1;4;ACTIVE;A;0;2026-01-01;1;1;0;2025-01-01;1000;500;5.5;10;0;0;5;1;0;1;"
    "2024-12-01;;REGION_1;4;3;0.02;1;1;8;"
)

# (field_type, unit_or_map) -> (kind, CSV column, warehouse column)
TARGETS = {
    ("date", ""): ("payment", "scheduled_payment_date", "scheduled_payment_date"),
    ("money", ""): ("payment", "remaining_interest", "remaining_interest"),
    ("enum", "installment_status"): ("payment", "installment_status", "installment_status"),
    ("rate", "percent"): ("credit", "kkdf_rate", "kkdf_rate"),
    ("rate", "fraction"): ("credit", "default_probability", "default_probability"),
    ("enum", "loan_status"): ("credit", "loan_status_code", "loan_status"),
}


# NEDEN marker: every unitless value in a percent column is N006, so the target column
# cannot carry a rule-free value in the baseline; it carries "1%" (exactly one N004).
MARKERS = {("rate", "percent"): ("1%", "N004")}


def credit_base() -> dict[str, str]:
    """COMMERCIAL credit base row, header in contract order."""
    data = tomllib.loads(CONTRACT.read_text(encoding="utf-8"))
    names = [f["name"] for f in data["commercial"]["credit"]]
    return dict(zip(names, CREDIT_VALUES.split(";"), strict=True))


def run_binary(tmp: Path, kind: str, row: dict[str, str], contract: Path = CONTRACT):
    src, out, rep = tmp / "in.csv", tmp / "out.csv", tmp / "report.json"
    with src.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter=";", lineterminator="\r\n")
        writer.writerow(row.keys())
        writer.writerow(row.values())
    proc = subprocess.run(  # noqa: S603 - fixed argument list
        [
            str(BINARY),
            "--contract",
            str(contract),
            "--loan-type",
            "COMMERCIAL",
            "--kind",
            kind,
            "--input",
            str(src),
            "--output",
            str(out),
            "--report",
            str(rep),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(rep.read_text()) if rep.exists() else {}
    rows = list(csv.DictReader(out.open(encoding="utf-8"))) if out.exists() else []
    return proc.returncode, report, rows


def top_rule(delta: Counter, severities: dict[str, str]) -> str:
    """Most severe rule, README convention: ERROR > WARNING > conversion FIX > N001."""
    rank = {"ERROR": 3, "WARNING": 2, "FIX": 1}

    def key(rule: str) -> int:
        return 0 if rule == "N001" else rank[severities[rule]]

    return max(delta, key=key) if delta else ""


def selected_vectors() -> list[dict[str, str]]:
    out = []
    with VECTORS.open(encoding="utf-8", newline="") as fh:
        for v in csv.DictReader(fh):
            if (v["field_type"], v["unit_or_map"]) not in TARGETS or v["input"] == "":
                continue  # empty input in a required column is V001, tested elsewhere
            # NEDEN skip: in default_probability a negative is V017 (field bound), while the
            # vector states the type default V018; cargo test covers that row.
            if v["unit_or_map"] == "fraction" and v["expected_rule"] == "V018":
                continue
            out.append(v)
    return out


def test_binary_matches_vector_file(tmp_path):
    bases = {"payment": PAYMENT_BASE, "credit": credit_base()}
    baseline = {}
    for target, (kind, column, _) in TARGETS.items():
        row = dict(bases[kind])
        marker, marker_rule = MARKERS.get(target, (row[column], None))
        row[column] = marker
        code, report, _ = run_binary(tmp_path, kind, row)
        assert code == 0, (target, report)
        baseline[target] = Counter(report["counts"])
        if marker_rule:
            baseline[target][marker_rule] -= 1

    vectors = selected_vectors()
    assert len(vectors) >= 60
    failures = []
    for v in vectors:
        target = (v["field_type"], v["unit_or_map"])
        kind, column, out_column = TARGETS[target]
        row = dict(bases[kind])
        row[column] = v["input"]
        if kind == "payment" and v["expected"] == "PAID":
            row["actual_payment_date"] = "2025-01-10"  # NEDEN: else D005 (PAID, no date)
        code, report, rows = run_binary(tmp_path, kind, row)
        delta = Counter(report["counts"])
        delta.subtract(baseline[target])
        delta = +delta  # drop zero / negative
        got_rule = top_rule(delta, report["severities"])
        got = rows[0][out_column] if rows else ""
        expected = v["expected"] if v["expected"] != "UNKNOWN" else ""  # ERROR row: not written
        same = got == expected
        if v["field_type"] in ("rate", "money") and got and expected:
            same = Decimal(got) == Decimal(expected)
        want_code = 2 if report["severities"].get(v["expected_rule"]) == "ERROR" else 0
        if not (same and got_rule == v["expected_rule"] and code == want_code):
            failures.append(f"{v}: got value={got!r} rule={got_rule!r} exit={code}")
    assert not failures, "\n".join(failures)


def test_exit_codes(tmp_path):
    code, report, rows = run_binary(tmp_path, "payment", PAYMENT_BASE)
    assert (code, report["error_count"], len(rows)) == (0, 0, 1)

    bad_row = dict(PAYMENT_BASE, scheduled_payment_date="2024-02-30")
    code, report, _ = run_binary(tmp_path, "payment", bad_row)
    assert code == 2
    assert report["counts"]["N003"] == 1

    broken = tmp_path / "broken.toml"
    broken.write_text(CONTRACT.read_text(encoding="utf-8").replace("[rules]", "[rules"))
    code, _, _ = run_binary(tmp_path, "payment", PAYMENT_BASE, contract=broken)
    assert code == 3


# ---- WP09b: adapter.normalizer wrapper (plan §4.6 rows 5, 8, 9) -------------------------
def test_missing_binary_fails_loudly(tmp_path, settings):
    from adapter.normalizer import MissingBinary, check_binary, run_normalizer

    settings.LOAN_NORMALIZER_BIN = str(tmp_path / "nope")
    with pytest.raises(MissingBinary, match="no Python fallback"):
        check_binary()
    with pytest.raises(MissingBinary):
        run_normalizer("RETAIL", "payment", tmp_path / "i", tmp_path / "o", tmp_path / "r")


def test_rust_timeout_cleans_up(tmp_path, settings):
    from adapter.normalizer import ProcessorTimeout, run_normalizer

    fake = tmp_path / "fake-normalizer"
    # NEDEN: writes partial output, then hangs, like a stuck real run.
    fake.write_text(
        '#!/bin/sh\nwhile [ "$1" != "--output" ]; do shift; done\necho partial > "$2"\nsleep 30\n'
    )
    fake.chmod(0o755)
    settings.LOAN_NORMALIZER_BIN = str(fake)
    out = tmp_path / "out.csv"
    with pytest.raises(ProcessorTimeout) as exc:
        run_normalizer("RETAIL", "payment", tmp_path / "i.csv", out, tmp_path / "r.json", timeout=1)
    assert exc.value.code == "PROCESSOR_TIMEOUT"
    assert not out.exists()


def test_normalizer_exit2_returns_report(tmp_path, settings):
    from adapter.normalizer import ProcessorError, run_normalizer

    settings.LOAN_NORMALIZER_BIN = str(BINARY)
    src, out, rep = tmp_path / "in.csv", tmp_path / "out.csv", tmp_path / "rep.json"
    src.write_text(
        ";".join(PAYMENT_BASE)
        + "\r\n"
        + ";".join(dict(PAYMENT_BASE, scheduled_payment_date="2024-02-30").values())
        + "\r\n",
        encoding="utf-8",
    )
    result = run_normalizer("COMMERCIAL", "payment", src, out, rep)
    assert result.exit_code == 2
    assert result.report["error_count"] >= 1 and result.report["counts"]["N003"] == 1

    with pytest.raises(ProcessorError) as exc:  # exit 3: unreadable input
        run_normalizer("COMMERCIAL", "payment", tmp_path / "missing.csv", out, rep)
    assert exc.value.code == "PROCESSOR_ERROR"


def _fake_binary(tmp_path, settings, body: str):
    """Shell stand-in for the binary; $out and $rep hold the --output / --report paths."""
    fake = tmp_path / "fake-normalizer"
    fake.write_text(
        "#!/bin/sh\n"
        'while [ $# -gt 1 ]; do case "$1" in --output) out="$2";; --report) rep="$2";; esac; '
        "shift; done\n" + body + "\n"
    )
    fake.chmod(0o755)
    settings.LOAN_NORMALIZER_BIN = str(fake)
    return tmp_path / "i.csv", tmp_path / "out.csv", tmp_path / "rep.json"


@pytest.mark.parametrize(
    "body",
    [
        "exit 0",  # writes nothing: the stale files must not count
        "exit 2",
        'echo x > "$out"; exit 0',  # no report
        "echo '{}' > \"$rep\"; exit 0",  # no output
    ],
)
def test_normalizer_requires_fresh_report_and_output(tmp_path, settings, body):
    from adapter.normalizer import ProcessorError, run_normalizer

    src, out, rep = _fake_binary(tmp_path, settings, body)
    out.write_text("stale")
    rep.write_text('{"error_count": 0}')
    with pytest.raises(ProcessorError):
        run_normalizer("RETAIL", "payment", src, out, rep)
    assert not out.exists()


def test_timeout_kills_grandchildren(tmp_path, settings):
    from adapter.normalizer import ProcessorTimeout, run_normalizer

    pidfile = tmp_path / "pid"
    src, out, rep = _fake_binary(tmp_path, settings, f'sleep 30 &\necho $! > "{pidfile}"\nwait')
    with pytest.raises(ProcessorTimeout):
        run_normalizer("RETAIL", "payment", src, out, rep, timeout=2)
    pid = int(pidfile.read_text())
    for _ in range(100):  # the orphan is reaped by init, give it a moment
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"grandchild {pid} survived the timeout")


def test_stderr_tail_is_bounded_and_stdout_ignored(tmp_path, settings):
    from adapter.normalizer import STDERR_TAIL, ProcessorError, run_normalizer

    body = (
        "i=0; while [ $i -lt 500 ]; do echo 0123456789; echo abcdefghij >&2; "
        "i=$((i+1)); done; echo THE-END >&2; exit 3"
    )
    src, out, rep = _fake_binary(tmp_path, settings, body)
    with pytest.raises(ProcessorError) as exc:
        run_normalizer("RETAIL", "payment", src, out, rep)
    message = str(exc.value)
    assert "THE-END" in message and "0123456789" not in message
    assert len(message) < STDERR_TAIL + 100


def test_killed_by_signal_is_processor_error(tmp_path, settings):
    from adapter.normalizer import ProcessorError, run_normalizer

    src, out, rep = _fake_binary(tmp_path, settings, 'echo partial > "$out"; kill -9 $$')
    with pytest.raises(ProcessorError, match="exit -9"):
        run_normalizer("RETAIL", "payment", src, out, rep)
    assert not out.exists()


def test_non_executable_binary(tmp_path, settings):
    from adapter.normalizer import MissingBinary, check_binary

    fake = tmp_path / "loan-normalizer"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o644)
    settings.LOAN_NORMALIZER_BIN = str(fake)
    with pytest.raises(MissingBinary, match="not executable"):
        check_binary()
