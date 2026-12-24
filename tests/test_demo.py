"""`make demo` and `make scenarios`: the parts that work without Docker."""

import json
import stat
from io import StringIO

import pytest
from django.contrib.auth import authenticate
from django.core.management import CommandError, call_command

from adapter.keys import verify_api_key
from adapter.models import DatasetState, SyncStatus, Tenant, UserTenant, ValidationSummary
from scripts import demo, scenarios
from scripts.demo_data import invented_snapshot, split_masked_files
from scripts.live_stack import Response, Stack, StackError, SyncTimeout
from tests.sync_helpers import fake_bank, run_new_job, snapshot_handler


# ---- create_dashboard_user, create_tenant ------------------------------------------------
def _create_user(*extra, tenant="BANK001", username="ayse") -> str:
    out = StringIO()
    args = ("--tenant", tenant, "--username", username, *extra)
    call_command("create_dashboard_user", *args, stdout=out, stderr=StringIO())
    return out.getvalue().strip()


@pytest.mark.django_db
def test_create_dashboard_user_prints_a_working_password():
    password = _create_user()
    user = authenticate(username="ayse", password=password)
    assert UserTenant.objects.get(user=user).tenant_id == "BANK001"
    assert not user.is_staff and not user.is_superuser


@pytest.mark.django_db
def test_existing_user_only_gets_a_new_password_when_asked():
    old = _create_user()
    with pytest.raises(CommandError, match="already exists"):
        _create_user()
    assert authenticate(username="ayse", password=old)
    new = _create_user("--reset-password")
    assert authenticate(username="ayse", password=new)
    assert authenticate(username="ayse", password=old) is None


@pytest.mark.django_db
def test_create_dashboard_user_refuses_wrong_input():
    _create_user()
    with pytest.raises(CommandError, match="does not belong to BANK002"):
        _create_user("--reset-password", tenant="BANK002")
    with pytest.raises(CommandError, match="Unknown tenant"):
        _create_user(tenant="BANK999", username="mehmet")
    with pytest.raises(CommandError, match="valid username"):
        _create_user(username="a b")
    assert UserTenant.objects.count() == 1


@pytest.mark.django_db
def test_create_tenant_twice_gives_one_bank_with_two_slots():
    for _ in range(2):
        call_command("create_tenant", "--tenant", "BANK004", "--name", "Bank Four", stdout=None)
    assert Tenant.objects.filter(pk="BANK004").count() == 1
    assert DatasetState.objects.for_tenant("BANK004").count() == 2


@pytest.mark.django_db
def test_replacing_an_api_key_revokes_only_the_older_keys_of_that_name():
    def create(tenant, name, *extra):
        out = StringIO()
        args = ("--tenant", tenant, "--name", name, *extra)
        call_command("create_api_key", *args, stdout=out, stderr=StringIO())
        return out.getvalue().strip()

    old, other_name = create("BANK001", "demo"), create("BANK001", "mobile")
    other_bank = create("BANK002", "demo")
    new = create("BANK001", "demo", "--replace")
    assert verify_api_key(old) is None
    assert all(verify_api_key(key) for key in (new, other_name, other_bank))


# ---- demo data ---------------------------------------------------------------------------
def test_invented_data_is_deterministic_and_different_per_bank():
    first = invented_snapshot("BANK001", "RETAIL", 50)
    assert first == invented_snapshot("BANK001", "RETAIL", 50)
    assert first != invented_snapshot("BANK002", "RETAIL", 50)


@pytest.mark.django_db(transaction=True, available_apps=["adapter"])
@pytest.mark.parametrize("loan_type", ["RETAIL", "COMMERCIAL"])
def test_invented_data_loads_and_has_something_to_show(seeded_db, loan_type):
    data = invented_snapshot("BANK001", loan_type, demo.BANKS["BANK001"][loan_type])
    job = run_new_job(fake_bank(snapshot_handler(data, 1)), slot=("BANK001", loan_type))
    assert job.status == SyncStatus.SUCCEEDED
    assert job.counts["credit"] == len(data.loan_ids)
    found = ValidationSummary.objects.for_tenant("BANK001").filter(job=job)
    rules = {rule: severity for rule, severity in found.values_list("rule_id", "severity")}
    assert set(rules.values()) == {"FIX", "WARNING"}
    # Dates, all three rate spellings, categories; counters and sums that do not add up.
    assert {"N002", "N004", "N005", "N006", "N008", "X007", "X010"} <= set(rules)


def test_masked_files_are_split_by_customer_without_loss(tmp_path):
    data = invented_snapshot("masked", "RETAIL", 200)
    (tmp_path / "retail_credit_masked.csv").write_bytes(data.credit)
    (tmp_path / "retail_payment_plan_masked.csv").write_bytes(data.payment)
    banks = ("BANK001", "BANK002", "BANK003")
    parts = split_masked_files(tmp_path, "RETAIL", banks)

    seen_customers, loans, payments = set(), [], []
    for part in parts.values():
        header, *credit = part.credit.splitlines()
        assert header == data.credit.splitlines()[0]
        customers = {line.split(b";")[0] for line in credit}
        assert customers and not customers & seen_customers
        seen_customers |= customers
        plan = part.payment.splitlines()[1:]
        assert {line.split(b";")[0].decode() for line in plan} == set(part.loan_ids)
        loans += credit
        payments += plan
    assert sorted(loans) == sorted(data.credit.splitlines()[1:])
    assert sorted(payments) == sorted(data.payment.splitlines()[1:])


def test_credentials_file_is_private(tmp_path):
    path = tmp_path / ".local" / "secret.json"
    path.parent.mkdir()
    path.write_text("old, readable for everybody")
    path.chmod(0o644)
    demo.save_private(path, "new")
    assert path.read_text() == "new"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ---- scenarios on the running stack ------------------------------------------------------
class FakeStack(Stack):
    """Answers like the API; `jobs` is the history, newest first, jobs[0] is our own job."""

    def __init__(self, *jobs):
        self.jobs = [
            {"job_id": str(number), "status": status, "source_version": version}
            for number, (status, version) in enumerate(jobs)
        ]

    def post(self, tenant, path, payload):
        return Response(202, b'{"status_url": "/api/sync/0"}')

    def get(self, tenant, path, **params):
        body = {"results": self.jobs}
        if path != "/api/jobs":
            body = self.jobs[int(path.rsplit("/", 1)[1])]
        return Response(200, json.dumps(body).encode())


@pytest.mark.parametrize("status", ["SUCCEEDED", "REJECTED"])
def test_unchanged_is_traced_back_to_the_job_that_did_the_work(status):
    stack = FakeStack(("UNCHANGED", 7), ("UNCHANGED", 7), (status, 7), ("SUCCEEDED", 6))
    job = stack.sync("SCN001", "RETAIL", 7)
    assert (job["job_id"], job["status"]) == ("2", status)


def test_unchanged_alone_is_not_a_success():
    stack = FakeStack(("UNCHANGED", 7), ("SUCCEEDED", 6))
    assert stack.sync("SCN001", "RETAIL", 7)["status"] == "UNCHANGED"


def test_a_job_for_another_version_is_an_error():
    with pytest.raises(StackError):
        FakeStack(("SUCCEEDED", 6)).sync("SCN001", "RETAIL", 7)


def test_table_shows_pass_and_fail(capsys):
    def good(harness):
        """iyi"""

    def bad(harness):
        """kotu"""
        assert harness == "something else"

    assert scenarios.run("harness", (good, bad)) == 1
    printed = capsys.readouterr().out
    assert "PASS  1  iyi" in printed
    assert "FAIL  2  kotu" in printed
    assert 'assert harness == "something else"' in printed


def test_scenarios_stop_when_the_worker_does_not_answer():
    calls = []

    def check(harness):
        """One scenario."""
        calls.append(harness)
        raise SyncTimeout("no worker")

    with pytest.raises(SyncTimeout):
        scenarios.run(None, (check, check))
    assert len(calls) == 1


def test_all_four_scenarios_run_and_only_on_test_banks():
    assert len(scenarios.CHECKS) == 4
    assert not set(scenarios.TEST_BANKS.values()) & set(demo.BANKS)
