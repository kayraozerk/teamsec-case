"""WP05 acceptance: the Rust normalizer on the 4 real CSVs (plan §12 WP05).

Exit 0, zero ERRORs, row counts and every in-row WARNING count equal to
tests/fixtures/expected_real.json. The work is done by scripts/check_rust_real.py so the same
table can be printed by hand.
"""

from pathlib import Path

import pytest

from scripts.check_rust_real import check, missing_inputs, resolve_binary

DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "raw"
BINARY = resolve_binary()

pytestmark = [
    pytest.mark.realdata,
    pytest.mark.skipif(bool(missing_inputs(DATA_DIR)), reason="data/raw CSVs missing"),
    pytest.mark.skipif(BINARY is None, reason="loan-normalizer binary not built"),
]


def test_rust_real_counts_match_expected():
    rows = check(BINARY, DATA_DIR)
    failures = [r for r in rows if not r[-1]]
    assert len(rows) >= 30  # 4 files x (exit, errors, rows + in-row rules)
    assert not failures, "\n".join(
        f"{t} {k} {n}: want {w}, got {g}" for t, k, n, w, g, _ in failures
    )
