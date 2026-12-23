"""WP11: read API contract (plan §7.3-7.5, K22/K30). Rows are inserted directly, so these
tests do not depend on the publish step."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from adapter.keys import generate_api_key
from adapter.models import (
    DatasetState,
    FactInstallment,
    FactLoan,
    FieldProfile,
    SyncJob,
    Tenant,
    UserTenant,
    ValidationSummary,
)

pytestmark = pytest.mark.django_db

ENDPOINTS = (
    "/api/data?loan_type=RETAIL",
    "/api/data?loan_type=RETAIL&resource=installments",
    "/api/profiling?loan_type=RETAIL",
    "/api/jobs",
    "/api/validation",
)


# --- row builders ------------------------------------------------------------------------
def _client(tenant_id="BANK001"):
    tenant, _ = Tenant.objects.get_or_create(pk=tenant_id, defaults={"name": tenant_id})
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=generate_api_key(tenant, "test"))
    return client


def _loan(number, tenant="BANK001", loan_type="RETAIL", amount="98940.00", status="ACTIVE"):
    money = Decimal("10.50")
    retail = loan_type == "RETAIL"
    return FactLoan.unscoped.create(
        tenant_id=tenant,
        loan_type=loan_type,
        loan_account_number=number,
        customer_id="CUST_1",
        customer_type="I",
        loan_status=status,
        days_past_due=0,
        final_maturity_date=date(2027, 3, 2),
        total_installment_count=12,
        outstanding_installment_count=12,
        paid_installment_count=0,
        first_payment_date=date(2025, 4, 2),
        original_loan_amount=Decimal(amount),
        outstanding_principal_balance=money,
        nominal_interest_rate=Decimal("0.5547"),
        total_interest_amount=money,
        kkdf_rate=Decimal("0"),
        kkdf_amount=money,
        bsmv_rate=Decimal("0.05"),
        bsmv_amount=money,
        grace_period_months=0,
        installment_frequency=1,
        loan_start_date=date(2025, 3, 2),
        insurance_included=False if retail else None,
        sector_code=None if retail else "S1",
        batch_job_id=uuid.uuid4(),
        source_version=7,
    )


def _installment(number, n, tenant="BANK001", loan_type="RETAIL", status="OPEN"):
    money = Decimal("100.10")
    amounts = {
        name: money
        for name in (
            "installment_amount principal_component interest_component kkdf_component "
            "bsmv_component remaining_principal remaining_interest remaining_kkdf "
            "remaining_bsmv"
        ).split()
    }
    return FactInstallment.unscoped.create(
        tenant_id=tenant,
        loan_type=loan_type,
        loan_account_number=number,
        installment_number=n,
        scheduled_payment_date=date(2025, 4, 2),
        installment_status=status,
        **amounts,
    )


def _publish_version(version, tenant="BANK001", loan_type="RETAIL"):
    DatasetState.unscoped.filter(tenant_id=tenant, loan_type=loan_type).update(
        active_version=version
    )


def _profile(tenant="BANK001", loan_type="RETAIL", maximum="200.00"):
    FieldProfile.unscoped.create(
        tenant_id=tenant,
        loan_type=loan_type,
        dataset="credit",
        field="original_loan_amount",
        kind="numeric",
        row_count=2,
        null_count=0,
        null_pct=Decimal("0"),
        min_value="100.00",
        max_value=maximum,
        avg_value=Decimal("150"),
        stddev_pop=Decimal("50"),
        snapshot_version=7,
        computed_at=datetime(2026, 12, 23, tzinfo=UTC),
    )


def _job(tenant="BANK001", loan_type="RETAIL", status="SUCCEEDED", **extra):
    return SyncJob.unscoped.create(
        tenant_id=tenant, loan_type=loan_type, trigger="MANUAL", status=status, **extra
    )


def _rule(job, rule_id="N003", severity="ERROR", count=3):
    return ValidationSummary.unscoped.create(
        job=job,
        tenant_id=job.tenant_id,
        loan_type=job.loan_type,
        rule_id=rule_id,
        severity=severity,
        file="credit",
        count=count,
        samples=[{"row": 2, "value": "x"}],
    )


def _ids(response):
    return [row["loan_account_number"] for row in response.json()["results"]]


# --- /api/data ---------------------------------------------------------------------------
def test_data_contract():
    client = _client()
    for number in ("L2", "L1", "L3"):  # inserted out of order on purpose
        _loan(number)
    _publish_version(7)

    body = client.get("/api/data?tenant_id=BANK001&loan_type=RETAIL&page_size=2").json()
    results = body.pop("results")
    assert body == {
        "tenant_id": "BANK001",
        "loan_type": "RETAIL",
        "resource": "loans",
        "snapshot_version": 7,
        "count": 3,
        "page": 1,
        "page_size": 2,
        "next": "/api/data?tenant_id=BANK001&loan_type=RETAIL&page_size=2&page=2",
    }
    assert [r["loan_account_number"] for r in results] == ["L1", "L2"]
    assert results[0]["loan_start_date"] == "2025-03-02"
    assert results[0]["insurance_included"] is False
    assert not {"tenant_id", "loan_type", "batch_job_id", "source_version"} & set(results[0])

    last = client.get(body["next"])
    assert _ids(last) == ["L3"] and last.json()["next"] is None


def test_installments_ordered_by_primary_key():
    client = _client()
    for number in ("L2", "L1"):
        _loan(number)
        for n in (2, 1):
            _installment(number, n)

    body = client.get("/api/data?loan_type=RETAIL&resource=installments").json()
    keys = [(r["loan_account_number"], r["installment_number"]) for r in body["results"]]
    assert keys == [("L1", 1), ("L1", 2), ("L2", 1), ("L2", 2)]
    assert body["count"] == 4 and body["resource"] == "installments"


def test_data_isolated_by_tenant_and_loan_type():
    client = _client()
    _client("BANK002")
    # the same loan number everywhere: only the amount tells the slots apart
    for tenant, loan_type, amount in (
        ("BANK001", "RETAIL", "111.00"),
        ("BANK001", "COMMERCIAL", "222.00"),
        ("BANK002", "RETAIL", "333.00"),
    ):
        _loan("L1", tenant, loan_type, amount)
        _installment("L1", 1, tenant, loan_type)
    _loan("ONLY_BANK002", "BANK002")

    for loan_type, amount in (("RETAIL", "111.00"), ("COMMERCIAL", "222.00")):
        loans = client.get(f"/api/data?loan_type={loan_type}").json()
        assert loans["count"] == 1
        assert loans["results"][0]["original_loan_amount"] == amount
        url = f"/api/data?loan_type={loan_type}&resource=installments"
        assert client.get(url).json()["count"] == 1
    foreign = client.get("/api/data?loan_type=RETAIL&loan_account_number=ONLY_BANK002")
    assert foreign.status_code == 200 and foreign.json()["results"] == []


def test_filters():
    client = _client()
    _loan("L1")
    _loan("L2", status="CLOSED")
    _installment("L1", 1, status="PAID")
    _installment("L1", 2)
    _installment("L2", 1)

    assert _ids(client.get("/api/data?loan_type=RETAIL&status=CLOSED")) == ["L2"]
    assert _ids(client.get("/api/data?loan_type=RETAIL&loan_account_number=L1")) == ["L1"]
    base = "/api/data?loan_type=RETAIL&resource=installments"
    assert client.get(f"{base}&loan_account_number=L1").json()["count"] == 2
    assert client.get(f"{base}&loan_account_number=L1&status=PAID").json()["count"] == 1


@pytest.mark.parametrize(
    "url",
    [
        "/api/data?loan_type=RETAIL&staus=PAID",
        "/api/data?loan_type=RETAIL&customer_id=CUST_1",
        "/api/data?loan_type=RETAIL&tenant=BANK002",
        "/api/data?loan_type=RETAIL&status=PAID",  # an installment status, resource=loans
        "/api/data?loan_type=RETAIL&status=",
        "/api/data?loan_type=RETAIL&loan_account_number=",
        "/api/data?loan_type=RETAIL&loan_account_number=%00",
        "/api/data?loan_type=RETAIL&status=ACTIVE&status=CLOSED",
        "/api/data?loan_type=RETAIL&resource=customers",
        "/api/profiling?loan_type=RETAIL&page=1",
        "/api/jobs?status=FAILED",
        "/api/jobs?job_id=1",
        "/api/validation?page=1",
        "/api/validation?job_id=not-a-uuid",
        "/api/data?loan_type=RETAIL&tenant_id=BANK001&tenant_id=BANK001",
        "/api/jobs?tenant_id=BANK002&tenant_id=BANK001",
    ],
)
def test_unknown_filter_400(url):
    response = _client().get(url)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


@pytest.mark.parametrize(
    "url",
    [
        "/api/data",
        "/api/data?loan_type=retail",
        "/api/profiling",
        "/api/profiling?loan_type=MORTGAGE",
        "/api/jobs?loan_type=",
        "/api/validation?loan_type=x",
    ],
)
def test_invalid_loan_type_400(url):
    assert _client().get(url).status_code == 400


@pytest.mark.parametrize("url", ["/api/data?loan_type=RETAIL&", "/api/jobs?"])
@pytest.mark.parametrize(
    "bad",
    ["page=0", "page=-1", "page=abc", "page=1.5", "page=", "page=%2B1", "page=1_0", "page=%C2%B2"]
    + ["page=9999999999", "page_size=0", "page_size=ten", "page_size=" + "9" * 5000],
)
def test_bad_page_values_400(url, bad):
    assert _client().get(url + bad).status_code == 400


def test_page_size_capped():
    client = _client()
    for i in range(201):
        _loan(f"L{i:03}")

    assert client.get("/api/data?loan_type=RETAIL").json()["page_size"] == 50
    body = client.get("/api/data?loan_type=RETAIL&page_size=100000").json()
    assert (body["page_size"], len(body["results"]), body["count"]) == (200, 200, 201)
    assert _ids(client.get(body["next"])) == ["L200"]
    past_end = client.get("/api/data?loan_type=RETAIL&page=999999999").json()
    assert past_end["results"] == [] and past_end["next"] is None


def test_decimals_are_strings():
    client = _client()
    _loan("L1", amount="98940")
    _installment("L1", 1)

    loan = client.get("/api/data?loan_type=RETAIL").json()["results"][0]
    assert loan["original_loan_amount"] == "98940.00"
    assert loan["nominal_interest_rate"] == "0.5547000000"
    assert loan["kkdf_rate"] == "0.0000000000"  # not "0E-10"
    url = "/api/data?loan_type=RETAIL&resource=installments"
    assert client.get(url).json()["results"][0]["installment_amount"] == "100.10"


def test_snapshot_version_is_of_the_requested_slot():
    client = _client()
    _client("BANK002")
    _publish_version(7)
    _publish_version(9, loan_type="COMMERCIAL")
    _publish_version(11, tenant="BANK002")

    for loan_type, version in (("RETAIL", 7), ("COMMERCIAL", 9)):
        for resource in ("loans", "installments"):
            url = f"/api/data?loan_type={loan_type}&resource={resource}"
            assert client.get(url).json()["snapshot_version"] == version


def test_next_link_keeps_the_filters():
    client = _client()
    for number in ("L1", "L2"):
        _loan(number)
        _installment(number, 1, status="PAID")
        _installment(number, 2)
        _installment(number, 3, status="PAID")
    _loan("L3", status="CLOSED")

    url = (
        "/api/data?loan_type=RETAIL&resource=installments"
        "&loan_account_number=L2&status=PAID&page_size=1"
    )
    seen = []
    while url:
        body = client.get(url).json()
        assert body["count"] == 2
        seen += [(r["loan_account_number"], r["installment_number"]) for r in body["results"]]
        url = body["next"]
    assert seen == [("L2", 1), ("L2", 3)]
    second = client.get("/api/data?loan_type=RETAIL&status=ACTIVE&page_size=1").json()["next"]
    assert client.get(second).json()["count"] == 2


def _order_by(sql):
    """The ORDER BY of a captured query as ["column ASC", ...]."""

    def name(column):
        return column.split(" AS ")[-1].split(".")[-1].strip('"')

    selected = [name(c) for c in sql.removeprefix("SELECT ").split(" FROM ")[0].split(", ")]
    parts = sql.split("ORDER BY ")[1].split(" LIMIT")[0].split(", ")
    pairs = [part.rsplit(" ", 1) for part in parts]
    # NEDEN digits: for .values() queries Django writes the SELECT position, not the name.
    return [f"{selected[int(c) - 1] if c.isdigit() else name(c)} {way}" for c, way in pairs]


# NEDEN the SQL is checked too: without the last ORDER BY column PostgreSQL may still return
# the right order by luck (index scan), so rows alone cannot prove the order is guaranteed.
@pytest.mark.parametrize(
    ("url", "table", "order"),
    [
        ("/api/data?loan_type=RETAIL", "dw_fact_loan", ["loan_account_number ASC"]),
        (
            "/api/data?loan_type=RETAIL&resource=installments",
            "dw_fact_installment",
            ["loan_account_number ASC", "installment_number ASC"],
        ),
        ("/api/jobs", "ctl_sync_job", ["created_at DESC", "id ASC"]),
    ],
)
def test_pages_are_ordered_by_a_unique_key(url, table, order):
    client = _client()
    with CaptureQueriesContext(connection) as queries:
        assert client.get(url).status_code == 200
    sql = next(
        q["sql"] for q in queries if f'FROM "{table}"' in q["sql"] and "ORDER BY" in q["sql"]
    )
    assert _order_by(sql) == order


def test_jobs_with_equal_timestamps_are_ordered_by_id():
    client = _client()
    for n in (5, 4, 3, 2, 1):  # inserted in the opposite order
        _job(id=uuid.UUID(int=n))
    SyncJob.unscoped.all().update(created_at=datetime(2026, 12, 23, tzinfo=UTC))

    pages = [client.get(f"/api/jobs?page_size=1&page={n}").json() for n in range(1, 6)]
    ids = [page["results"][0]["job_id"] for page in pages]
    assert ids == [str(uuid.UUID(int=n)) for n in range(1, 6)]


# --- /api/profiling ----------------------------------------------------------------------
def test_profiling_contract():
    client = _client()
    _client("BANK002")
    _profile()
    _profile(loan_type="COMMERCIAL", maximum="300.00")
    _profile("BANK002", maximum="400.00")

    body = client.get("/api/profiling?tenant_id=BANK001&loan_type=RETAIL").json()
    assert body["tenant_id"] == "BANK001" and body["snapshot_version"] == 7
    assert body["computed_at"].startswith("2026-12-23T")
    assert body["datasets"]["credit"]["row_count"] == 2
    assert body["datasets"]["credit"]["fields"]["original_loan_amount"] == {
        "kind": "numeric",
        "min": "100.00",
        "max": "200.00",
        "avg": "150.00",
        "stddev_pop": "50.00",
        "null_pct": "0.0000",
    }
    other_type = client.get("/api/profiling?loan_type=COMMERCIAL").json()
    assert other_type["datasets"]["credit"]["fields"]["original_loan_amount"]["max"] == "300.00"


# --- /api/jobs, /api/validation ----------------------------------------------------------
def test_job_status_and_foreign_404():
    client = _client()
    _client("BANK002")
    old = _job(status="REJECTED", source_version=8, timings={"fetch": 812})
    new = _job(loan_type="COMMERCIAL")
    other = _job("BANK002")
    _rule(old)
    _rule(other, rule_id="X003")

    jobs = client.get("/api/jobs").json()
    assert [j["job_id"] for j in jobs["results"]] == [str(new.id), str(old.id)]
    assert jobs["count"] == 2
    retail = client.get("/api/jobs?loan_type=RETAIL").json()["results"]
    assert [(j["job_id"], j["status"], j["timings_ms"]) for j in retail] == [
        (str(old.id), "REJECTED", {"fetch": 812})
    ]

    foreign = client.get(f"/api/validation?job_id={other.id}")
    missing = client.get(f"/api/validation?job_id={uuid.uuid4()}")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


def test_validation_summary_and_default_job():
    client = _client()
    _client("BANK002")
    old = _job(status="REJECTED", source_version=8)
    _rule(old, rule_id="X003", count=37)
    _rule(old, rule_id="N003")
    new = _job(loan_type="COMMERCIAL")
    _rule(new, rule_id="B001", severity="WARNING")
    _rule(_job("BANK002"), rule_id="Z999")  # newer than ours, must not become "latest"

    latest = client.get("/api/validation").json()
    assert latest["job_id"] == str(new.id)
    assert [r["rule_id"] for r in latest["rules"]] == ["B001"]
    retail = client.get("/api/validation?loan_type=RETAIL").json()
    assert retail == client.get(f"/api/validation?job_id={old.id}").json()
    assert (retail["status"], retail["source_version"]) == ("REJECTED", 8)
    assert [r["rule_id"] for r in retail["rules"]] == ["N003", "X003"]
    assert retail["rules"][1] == {
        "rule_id": "X003",
        "severity": "ERROR",
        "file": "credit",
        "count": 37,
        "samples": [{"row": 2, "value": "x"}],
    }
    wrong_type = client.get(f"/api/validation?job_id={old.id}&loan_type=COMMERCIAL")
    assert wrong_type.status_code == 404


def test_never_loaded_slot_is_empty_not_an_error():
    client = _client()

    data = client.get("/api/data?loan_type=COMMERCIAL").json()
    assert (data["count"], data["results"], data["snapshot_version"]) == (0, [], None)
    profile = client.get("/api/profiling?loan_type=COMMERCIAL").json()
    assert (profile["datasets"], profile["snapshot_version"]) == ({}, None)
    jobs = client.get("/api/jobs").json()
    assert (jobs["count"], jobs["results"]) == (0, [])
    validation = client.get("/api/validation").json()
    assert (validation["job_id"], validation["rules"]) == (None, [])


# --- credential, tenant, paths, envelope -------------------------------------------------
@pytest.mark.parametrize("url", ENDPOINTS)
def test_no_credential_401(url):
    assert APIClient().get(url).status_code == 401


@pytest.mark.parametrize("url", ENDPOINTS)
def test_foreign_tenant_403(url):
    client = _client()
    joiner = "&" if "?" in url else "?"
    for tenant in ("BANK002", "BANK999"):
        response = client.get(f"{url}{joiner}tenant_id={tenant}")
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "TENANT_FORBIDDEN"
    assert client.get(f"{url}{joiner}tenant_id=BANK001").status_code == 200


@pytest.mark.parametrize("url", ENDPOINTS)
def test_session_login_is_scoped_to_its_tenant(url):
    user = get_user_model().objects.create_user("dash", password="x")
    UserTenant.objects.create(user=user, tenant=Tenant.objects.get(pk="BANK001"))
    client = APIClient()
    client.force_login(user)
    joiner = "&" if "?" in url else "?"

    assert client.get(url).status_code == 200
    assert client.get(f"{url}{joiner}tenant_id=BANK001").status_code == 200
    assert client.get(f"{url}{joiner}tenant_id=BANK002").status_code == 403


def _assert_error(response, status, code):
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert error["request_id"] == response["X-Request-ID"]


def test_too_many_query_fields_400():
    for client in (APIClient(), _client()):
        _assert_error(client.get("/api/jobs?" + "&" * 1001), 400, "INVALID_REQUEST")


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ('{"x": "' + "a" * 3_000_000 + '"}', 413, "PAYLOAD_TOO_LARGE"),
        ("[" * 200_000, 400, "INVALID_REQUEST"),
    ],
    ids=["too_large", "too_deep"],
)
def test_hostile_get_body_is_a_client_error(body, status, code):
    client = _client()
    response = client.generic("GET", "/api/jobs", body, content_type="application/json")
    _assert_error(response, status, code)


@pytest.mark.parametrize("method", ["get", "post", "delete", "options"])
def test_unknown_api_url_is_a_json_404(method):
    for client in (APIClient(), _client()):
        for url in ("/api/nope", "/api/", "/api/data/extra", "/api/health/"):
            _assert_error(getattr(client, method)(url), 404, "NOT_FOUND")


@pytest.mark.parametrize("name", ["data", "profiling", "jobs", "validation"])
def test_no_trailing_slash_redirect(name):
    client = _client()
    for path in (f"/api/{name}", f"/api/{name}/"):
        assert client.get(f"{path}?loan_type=RETAIL").status_code == 200


def test_error_envelope():
    client = _client()
    for response in (
        client.get("/api/data"),
        client.get("/api/data?loan_type=RETAIL&tenant_id=BANK002"),
        client.get(f"/api/validation?job_id={uuid.uuid4()}"),
        client.post("/api/data", {}, format="json"),
        APIClient().get("/api/jobs"),
    ):
        error = response.json()["error"]
        assert set(error) == {"code", "message", "request_id"}
        assert error["request_id"] == response["X-Request-ID"]


# --- query counts and consistency --------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "/api/data?loan_type=RETAIL",
        "/api/data?loan_type=RETAIL&resource=installments",
        "/api/jobs?loan_type=RETAIL",
    ],
)
def test_query_count_does_not_grow_with_page_size(url):
    client = _client()
    for i in range(20):
        _loan(f"L{i:02}")
        _installment(f"L{i:02}", 1)
        _job()
    client.get(url)  # the first request of a new key also writes last_used_at

    counts = []
    for size in (1, 20):
        with CaptureQueriesContext(connection) as queries:
            assert len(client.get(f"{url}&page_size={size}").json()["results"]) == size
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_validation_and_profiling_query_counts_do_not_grow():
    client = _client()
    job = _job()
    _rule(job)
    _profile()
    urls = ("/api/validation", "/api/profiling?loan_type=RETAIL")
    client.get(urls[0])

    def count(url):
        with CaptureQueriesContext(connection) as queries:
            assert client.get(url).status_code == 200
        return len(queries)

    before = [count(url) for url in urls]
    for i in range(10):
        _rule(job, rule_id=f"R{i}")
    _profile(loan_type="COMMERCIAL")
    assert [count(url) for url in urls] == before


def _data_view(body):
    return body["snapshot_version"], [r["loan_account_number"] for r in body["results"]]


def _jobs_view(body):
    return [job["status"] for job in body["results"]]


def _validation_view(body):
    return body["status"], [rule["count"] for rule in body["rules"]]


RENAME = "UPDATE dw_fact_loan SET loan_account_number = 'NEW'"
NEXT_VERSION = "UPDATE ctl_dataset_state SET active_version = 8 WHERE loan_type = 'RETAIL'"
FAIL_JOB = "UPDATE ctl_sync_job SET status = 'FAILED'"
NEW_COUNT = "UPDATE ctl_validation_summary SET count = 99"


# NEDEN seeded_db (tests/conftest.py): the request must own its real transaction and a
# second connection must be able to commit.
@pytest.mark.django_db(transaction=True, available_apps=["adapter"])
@pytest.mark.parametrize(
    ("url", "commit_after", "changes", "read", "before", "after"),
    [
        (
            "/api/data?loan_type=RETAIL",
            "ctl_dataset_state",
            (RENAME, NEXT_VERSION),
            _data_view,
            (7, ["OLD"]),
            (8, ["NEW"]),
        ),
        (
            "/api/data?loan_type=RETAIL",
            "COUNT(*)",
            (RENAME, NEXT_VERSION),
            _data_view,
            (7, ["OLD"]),
            (8, ["NEW"]),
        ),
        ("/api/jobs", "COUNT(*)", (FAIL_JOB,), _jobs_view, ["SUCCEEDED"], ["FAILED"]),
        (
            "/api/validation",
            'FROM "ctl_sync_job"',
            (FAIL_JOB, NEW_COUNT),
            _validation_view,
            ("SUCCEEDED", [3]),
            ("FAILED", [99]),
        ),
    ],
    ids=["data-after-version", "data-after-count", "jobs", "validation"],
)
def test_one_response_reads_one_snapshot(
    seeded_db, url, commit_after, changes, read, before, after
):
    client = _client()
    _publish_version(7)
    _loan("OLD")
    _rule(_job())
    publisher = connection.copy()  # second database session, autocommit
    published = []

    def publish_between(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if commit_after in sql and not published:
            published.append(True)
            with publisher.cursor() as cur:
                for change in changes:
                    cur.execute(change)
        return result

    try:
        with connection.execute_wrapper(publish_between):
            during = client.get(url)
    finally:
        publisher.close()

    assert published
    assert read(during.json()) == before
    assert read(client.get(url).json()) == after
