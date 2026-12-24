"""No way from one bank to another through the real endpoints.

test_auth.py checks the rules on probe views and test_api.py on rows inserted by hand. Here three
banks are loaded through the whole chain. NEDEN the hardest case: all three send the SAME loan
numbers with different amounts, so one forgotten tenant filter shows a foreign amount.
"""

import uuid
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from adapter.keys import generate_api_key
from adapter.models import SyncJob, Tenant, UserTenant
from api import urls as api_urls
from scripts.generate_large_dataset import generate
from scripts.make_variants import make_broken_links, make_isolation, snapshot_in
from tests.publish_helpers import slot_contents
from tests.scenarios.harness import ScenarioHarness
from tests.sync_helpers import running_bank

TENANTS = ("BANK001", "BANK002", "BANK003")
READ_URLS = (
    "/api/data?loan_type=RETAIL",
    "/api/data?loan_type=RETAIL&resource=installments",
    "/api/profiling?loan_type=RETAIL",
    "/api/jobs?loan_type=RETAIL",
    "/api/llm-mappings?page=1",
    "/api/validation?loan_type=RETAIL",
)
PUBLIC = {"health"}  # needs no credential

APPS = ["adapter", "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions"]
pytestmark = pytest.mark.django_db(transaction=True, available_apps=APPS)


class Banks:
    """The three loaded banks: `jobs[tenant]` is the finished job, `files[tenant]` its CSVs."""

    def __init__(self, url, folder):
        self.harness = ScenarioHarness(url)
        generate(folder / "clean", "RETAIL", 5_000)  # a few loans
        self.files = make_isolation(snapshot_in(folder / "clean"), "RETAIL", folder / "isolation")
        self.jobs = {tenant: self.load(tenant, self.files[tenant]) for tenant in TENANTS}

    def load(self, tenant, files):
        content = {kind: path.read_bytes() for kind, path in files.items()}
        self.harness.upload_and_publish(tenant, "RETAIL", **content)
        return self.harness.sync(tenant, "RETAIL")


@pytest.fixture
def banks(seeded_db, tmp_path):
    with running_bank(tmp_path / "bank") as url:
        banks = Banks(url, tmp_path)
        assert {job["status"] for job in banks.jobs.values()} == {"SUCCEEDED"}
        yield banks


def _client(tenant, credential):
    client = APIClient()
    if credential == "api_key":
        key = generate_api_key(Tenant.objects.get(pk=tenant), "matrix")
        client.credentials(HTTP_X_API_KEY=key)
    else:
        user = get_user_model().objects.create_user(f"user-{tenant}", password="x")
        UserTenant.objects.create(user=user, tenant_id=tenant)
        client.force_login(user)
    return client


def _error(response):
    """Status and error body without the request id, which is different for every request."""
    return response.status_code, response.json()["error"] | {"request_id": None}


@pytest.mark.parametrize("credential", ["api_key", "session"])
def test_cross_tenant_matrix(banks, credential):
    """3 credentials x 3 requested tenants x every endpoint that takes a tenant."""
    jobs_before = SyncJob.unscoped.count()
    for own in TENANTS:
        client = _client(own, credential)
        unknown = _error(client.get(f"{READ_URLS[0]}&tenant_id=BANK999"))
        for asked in TENANTS:
            answers = {url: client.get(f"{url}&tenant_id={asked}") for url in READ_URLS}
            status_url = f"/api/sync/{banks.jobs[own]['job_id']}"
            answers["GET sync"] = client.get(f"{status_url}?tenant_id={asked}")
            for name, response in answers.items():
                if asked == own:
                    assert response.status_code == 200, (own, name)
                    assert response.json()["tenant_id"] == own, (own, name)
                else:
                    # NEDEN equal to `unknown`: the answer must not tell that the bank exists.
                    assert _error(response) == unknown, (own, asked, name)
                    assert response.status_code == 403
            if asked != own:
                body = {"loan_type": "RETAIL", "tenant_id": asked}
                assert client.post("/api/sync", body, format="json").status_code == 403
                # the foreign tenant in the URL, behind an innocent body
                url = f"/api/sync?tenant_id={asked}"
                body["tenant_id"] = own
                assert client.post(url, body, format="json").status_code == 403
        assert SyncJob.unscoped.count() == jobs_before  # nothing was queued for anybody
    for own in TENANTS:
        body = {"loan_type": "RETAIL", "tenant_id": own}
        client = banks.harness
        assert client.post(own, "/api/sync", body).status_code == 202


def test_same_loan_number_in_every_bank(banks):
    rows = {tenant: banks.harness.all_rows(tenant, "RETAIL") for tenant in TENANTS}
    numbers = [[row["loan_account_number"] for row in rows[tenant]] for tenant in TENANTS]
    assert numbers[0] == numbers[1] == numbers[2]
    assert len(set(numbers[0])) == len(numbers[0]) == banks.jobs["BANK001"]["counts"]["credit"]

    loan = numbers[0][0]
    base = Decimal(rows["BANK001"][0]["original_loan_amount"])
    for factor, tenant in enumerate(TENANTS, start=1):
        question = {"loan_type": "RETAIL", "loan_account_number": loan}
        found = banks.harness.get(tenant, "/api/data", **question).json()
        amounts = [Decimal(row["original_loan_amount"]) for row in found["results"]]
        assert amounts == [base * factor]  # one row, and it is the bank's own

        plan = banks.harness.get(tenant, "/api/data", resource="installments", **question).json()
        assert plan["count"] == found["results"][0]["total_installment_count"]
        principal = sum(Decimal(row["principal_component"]) for row in plan["results"])
        assert principal == base * factor

        profile = banks.harness.get(tenant, "/api/profiling", loan_type="RETAIL").json()
        credit = profile["datasets"]["credit"]
        own = [Decimal(row["original_loan_amount"]) for row in rows[tenant]]
        assert credit["row_count"] == len(own)
        assert Decimal(credit["fields"]["original_loan_amount"]["max"]) == max(own)


def test_tenant_filter_survives_pagination(banks):
    for tenant in TENANTS:
        expected = banks.harness.all_rows(tenant, "RETAIL", "installments")
        url, seen = "/api/data?loan_type=RETAIL&resource=installments&page_size=7", []
        while url:
            body = banks.harness.get(tenant, url).json()
            assert body["count"] == banks.jobs[tenant]["counts"]["payment"]
            seen += body["results"]
            url = body["next"]
        assert len(seen) == body["count"] > 7
        assert seen == expected


def test_foreign_job_id_is_404_like_an_unknown_one(banks):
    for own in TENANTS:
        for url in ("/api/sync/{}", "/api/validation?job_id={}"):
            unknown = _error(banks.harness.get(own, url.format(uuid.uuid4())))
            assert unknown[0] == 404
            for owner in TENANTS:
                response = banks.harness.get(own, url.format(banks.jobs[owner]["job_id"]))
                if owner == own:
                    assert response.status_code == 200
                    assert response.json()["tenant_id"] == own
                else:
                    assert _error(response) == unknown, (own, owner, url)


def test_history_and_newest_validation_are_the_own_ones(banks):
    for tenant in TENANTS:
        own = banks.jobs[tenant]["job_id"]
        history = banks.harness.get(tenant, "/api/jobs").json()
        assert [job["job_id"] for job in history["results"]] == [own]
        assert history["count"] == 1
        # NEDEN: BANK003 synced last; without the filter its job would be everybody's newest.
        assert banks.harness.get(tenant, "/api/validation").json()["job_id"] == own


def test_loading_one_bank_does_not_change_the_others(banks, tmp_path):
    """Isolation of WRITES: replacing or refusing BANK002's data touches only BANK002."""
    before = {tenant: slot_contents(tenant) for tenant in TENANTS}

    broken, _ = make_broken_links(banks.files["BANK002"], tmp_path / "broken")
    assert banks.load("BANK002", broken)["status"] == "REJECTED"
    assert {tenant: slot_contents(tenant) for tenant in TENANTS} == before

    assert banks.load("BANK002", banks.files["BANK003"])["status"] == "SUCCEEDED"
    after = {tenant: slot_contents(tenant) for tenant in TENANTS}
    assert after["BANK002"] != before["BANK002"]
    assert after["BANK001"] == before["BANK001"]
    assert after["BANK003"] == before["BANK003"]


def test_no_credential_401_on_every_api_url(db):
    """The list comes from api/urls.py, so an endpoint added later is checked as well."""
    checked = []
    for pattern in api_urls.urlpatterns:
        if pattern.name is None or pattern.name in PUBLIC:
            continue
        kwargs = {name: uuid.uuid4() for name in pattern.pattern.regex.groupindex}
        url = reverse(pattern.name, kwargs=kwargs)
        for method in ("get", "post"):
            response = getattr(APIClient(), method)(url)
            assert response.status_code == 401, (method, url)
            assert response["WWW-Authenticate"] == "X-API-Key"
        checked.append(url.split("/")[2])
    assert {"data", "profiling", "jobs", "validation", "sync"} <= set(checked)
