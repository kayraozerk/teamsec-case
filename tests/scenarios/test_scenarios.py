"""The four test scenarios from the TeamSec task text (plan §10.1, SC-1..SC-4).

RULE (AGENTS.md): the assertions mirror the task text. Fix the code, never the assertions.

They were written before the code and start RED (xfail strict). When they pass for real, the
`pending` marker below is removed; the assertions stay as they are.
"""

import pytest

from tests.scenarios.factory import build_snapshot, make_invalid

# NEDEN strict xfail: CI stays green while the system is being built, but the moment a
# scenario starts passing, strict mode turns it into a failure, so nobody forgets to
# remove the marker and the scenarios become real, blocking tests.
pending = pytest.mark.xfail(
    strict=True,
    # NEDEN raises: only "not built yet" (NotImplementedError) or a failing assertion count
    # as expected failures; a bug inside the test itself (e.g. TypeError) still fails CI.
    raises=(NotImplementedError, AssertionError),
    reason="RED until WP10/WP11/WP16 (plan §13: 24 Dec)",
)

TENANTS = ("BANK001", "BANK002", "BANK003")


@pending
def test_scenario_1_tenant_isolation(harness):
    """3 tenant için veri yükle -> BANK001 verisi çekerken BANK002 verisi GELMEMELI"""
    # Same loan ids in all three banks, different amounts → any leak is visible in values.
    amounts = {"BANK001": 22222, "BANK002": 44444, "BANK003": 66666}
    for tenant in TENANTS:
        snap = build_snapshot("RETAIL", 10, amount=amounts[tenant])
        harness.upload_and_publish(tenant, "RETAIL", snap.credit, snap.payment)
        assert harness.sync(tenant, "RETAIL")["status"] == "SUCCEEDED"

    rows = harness.all_rows("BANK001", "RETAIL")
    assert len(rows) == 10
    assert {r["original_loan_amount"] for r in rows} == {"22222.00"}

    # Asking for another tenant's data with BANK001's key is forbidden, not empty.
    response = harness.get("BANK001", "/api/data", tenant_id="BANK002", loan_type="RETAIL")
    assert response.status_code == 403
    assert "44444" not in response.content.decode()

    profiling = harness.get(
        "BANK001", "/api/profiling", tenant_id="BANK001", loan_type="RETAIL"
    ).json()
    amount_profile = profiling["datasets"]["credit"]["fields"]["original_loan_amount"]
    assert amount_profile["max"] == "22222.00"


@pending
def test_scenario_2_retail_commercial_separate(harness):
    """Bir tenant için RETAIL + COMMERCIAL yükle -> İkisi de ayrı çekilebilmeli"""
    retail = build_snapshot("RETAIL", 30, id_prefix="LOAN_R")
    commercial = build_snapshot("COMMERCIAL", 20, id_prefix="LOAN_C")
    harness.upload_and_publish("BANK001", "RETAIL", retail.credit, retail.payment)
    harness.upload_and_publish("BANK001", "COMMERCIAL", commercial.credit, commercial.payment)
    assert harness.sync("BANK001", "RETAIL")["status"] == "SUCCEEDED"
    assert harness.sync("BANK001", "COMMERCIAL")["status"] == "SUCCEEDED"

    retail_rows = harness.all_rows("BANK001", "RETAIL")
    commercial_rows = harness.all_rows("BANK001", "COMMERCIAL")
    assert {r["loan_account_number"] for r in retail_rows} == set(retail.loan_ids)
    assert {r["loan_account_number"] for r in commercial_rows} == set(commercial.loan_ids)
    # Different column sets: COMMERCIAL-only and RETAIL-only fields stay in their own type.
    assert all(r.get("sector_code") is None for r in retail_rows)
    assert all(r.get("sector_code") is not None for r in commercial_rows)
    assert all(r.get("insurance_included") is not None for r in retail_rows)

    # Updating RETAIL must not touch COMMERCIAL.
    retail_v2 = build_snapshot("RETAIL", 5, id_prefix="LOAN_R2_")
    harness.upload_and_publish("BANK001", "RETAIL", retail_v2.credit, retail_v2.payment)
    assert harness.sync("BANK001", "RETAIL")["status"] == "SUCCEEDED"
    assert len(harness.all_rows("BANK001", "RETAIL")) == 5
    assert len(harness.all_rows("BANK001", "COMMERCIAL")) == 20


@pending
def test_scenario_3_replace_not_append(harness):
    """1000 kredi yükle, sonra 2000 yükle -> Warehouse'da 2000 olmalı (3000 değil)"""
    v1 = build_snapshot("RETAIL", 1000, id_prefix="LOAN_A")
    v2 = build_snapshot("RETAIL", 2000, id_prefix="LOAN_B")  # different ids on purpose
    harness.upload_and_publish("BANK001", "RETAIL", v1.credit, v1.payment)
    assert harness.sync("BANK001", "RETAIL")["status"] == "SUCCEEDED"
    harness.upload_and_publish("BANK001", "RETAIL", v2.credit, v2.payment)
    assert harness.sync("BANK001", "RETAIL")["status"] == "SUCCEEDED"

    first_page = harness.get("BANK001", "/api/data", tenant_id="BANK001", loan_type="RETAIL").json()
    assert first_page["count"] == 2000

    ids = {r["loan_account_number"] for r in harness.all_rows("BANK001", "RETAIL")}
    assert ids == set(v2.loan_ids)
    assert not ids & set(v1.loan_ids)

    installments = harness.get(
        "BANK001",
        "/api/data",
        tenant_id="BANK001",
        loan_type="RETAIL",
        resource="installments",
    ).json()
    assert installments["count"] == 2000 * 2  # no v1 installments left behind

    profiling = harness.get(
        "BANK001", "/api/profiling", tenant_id="BANK001", loan_type="RETAIL"
    ).json()
    assert profiling["datasets"]["credit"]["row_count"] == 2000


@pending
def test_scenario_4_invalid_keeps_old(harness):
    """Geçerli veri yükle, sonra geçersiz yükle -> Eski veri korunmalı"""
    valid = build_snapshot("RETAIL", 50, amount=12346)
    v1 = harness.upload_and_publish("BANK001", "RETAIL", valid.credit, valid.payment)
    assert harness.sync("BANK001", "RETAIL")["status"] == "SUCCEEDED"
    rows_before = harness.all_rows("BANK001", "RETAIL")
    profile_before = harness.get(
        "BANK001", "/api/profiling", tenant_id="BANK001", loan_type="RETAIL"
    ).json()

    invalid = make_invalid(build_snapshot("RETAIL", 80, id_prefix="LOAN_X", amount=99998))
    harness.upload_and_publish("BANK001", "RETAIL", invalid.credit, invalid.payment)
    job = harness.sync("BANK001", "RETAIL")

    assert job["status"] == "REJECTED"
    assert job["active_version"] == v1
    assert job["previous_data_preserved"] is True
    # NEDEN yalnız N003: the Rust ERROR stops the pipeline before the SQL cross-file
    # checks (plan §4.4 step C), so X003 is not guaranteed here; it has its own test.
    rule_ids = {rule["rule_id"] for rule in job["validation"]["rules"]}
    assert "N003" in rule_ids

    # Old data is preserved with its values, not just its row count.
    assert harness.all_rows("BANK001", "RETAIL") == rows_before
    profile_after = harness.get(
        "BANK001", "/api/profiling", tenant_id="BANK001", loan_type="RETAIL"
    ).json()
    assert profile_after["snapshot_version"] == v1
    assert profile_after["datasets"] == profile_before["datasets"]
