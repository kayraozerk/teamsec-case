"""Regression guard: re-profile the real CSVs and compare with tests/fixtures/expected_real.json."""

import json
from pathlib import Path

import pytest

from scripts.profile_real_data import build_profile

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "raw"
EXPECTED = ROOT / "tests" / "fixtures" / "expected_real.json"
NAMES = [
    f"{kind}_{part}_masked.csv"
    for kind in ("commercial", "retail")
    for part in ("credit", "payment_plan")
]

pytestmark = [
    pytest.mark.realdata,
    pytest.mark.skipif(
        not all((DATA_DIR / n).exists() for n in NAMES), reason="data/raw CSVs missing"
    ),
]


def test_profile_matches_expected_real_json():
    actual = json.loads(json.dumps(build_profile(DATA_DIR)))
    assert actual == json.loads(EXPECTED.read_text(encoding="utf-8"))
