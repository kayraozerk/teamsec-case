"""WP14: a 200 MiB payment file goes through the whole chain without being held in memory.

Slow (about five minutes, 4 GB of disk), so only `make test-slow` runs it.
"""

import os
import resource
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from django.db import connection
from django.db.models import Sum
from rest_framework.test import APIClient

from adapter.keys import generate_api_key
from adapter.models import FactLoan, Tenant, ValidationSummary
from scripts.check_rust_real import resolve_binary
from scripts.generate_large_dataset import MIB, generate
from tests.sync_helpers import KEYS, running_bank

ROOT = Path(__file__).resolve().parent.parent
SIZE = 200 * MIB
# NEDEN 150 MiB: less than the file, so reading it as a whole cannot pass. Measured values are
# in docs/performance.md; most of them is Python with Django itself.
MEMORY_LIMIT = 150 * MIB
RSS_UNIT = 1 if sys.platform == "darwin" else 1024  # macOS counts bytes, Linux KiB

APPS = ["adapter", "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions"]
pytestmark = [
    pytest.mark.slow,
    pytest.mark.perf,
    pytest.mark.django_db(transaction=True, available_apps=APPS),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]


@pytest.fixture
def big_folder():
    # NEDEN not tmp_path: pytest keeps the folders of the last three runs, here 1 GB each.
    with tempfile.TemporaryDirectory(prefix="large-files-") as folder:
        yield Path(folder)


def _upload(bank_url, folder):
    # NEDEN file objects and not bytes: the test itself must not hold the file in memory.
    with (folder / "credit.csv").open("rb") as credit, (folder / "payment.csv").open("rb") as pay:
        response = httpx.post(
            f"{bank_url}/bank/BANK001/RETAIL/uploads?publish=true",
            files={"credit": credit, "payment": pay},
            headers={"X-Bank-Key": KEYS["BANK001"]},
            timeout=300,
        )
    assert response.status_code == 201, response.text


def _run_worker(bank_url, temp_folder):
    """The worker as its own process, as in production; returns the peak memory in bytes."""
    environ = os.environ | {
        "POSTGRES_DB": connection.settings_dict["NAME"],
        "BANK_BASE_URL": bank_url,
        "BANK_KEYS": ",".join(f"{tenant}:{key}" for tenant, key in KEYS.items()),
        "TMPDIR": str(temp_folder),
    }
    command = [sys.executable, "manage.py", "sync_worker", "--once"]
    process = subprocess.Popen(command, cwd=ROOT, env=environ)  # noqa: S603
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)  # NEDEN: Popen did not see it end
    assert process.returncode == 0
    return usage.ru_maxrss * RSS_UNIT  # the bigger one of the worker and its Rust child


def _own_peak():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * RSS_UNIT


def test_200mib_payment_end_to_end(big_folder):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=generate_api_key(Tenant.objects.get(pk="BANK001"), "test"))
    temp_folder = big_folder / "tmp"
    temp_folder.mkdir()
    peak_before = _own_peak()

    with running_bank(big_folder / "bank") as bank_url:
        # NEDEN twice: the second version also has to delete millions of old rows.
        for version in (1, 2):
            files = big_folder / f"v{version}"
            totals = generate(files, "RETAIL", SIZE, seed=version, id_prefix=f"V{version}_")
            assert (files / "payment.csv").stat().st_size >= SIZE
            _upload(bank_url, files)
            shutil.rmtree(files)
            posted = client.post("/api/sync", {"loan_type": "RETAIL"}, format="json").json()
            worker_peak = _run_worker(bank_url, temp_folder)

            job = client.get(posted["status_url"]).json()
            print(f"\nv{version}: worker peak {worker_peak // MIB} MiB, {job['timings_ms']} ms")
            assert (job["status"], job["active_version"]) == ("SUCCEEDED", version)
            assert job["counts"] == {"credit": totals.loans, "payment": totals.installments}
            assert worker_peak < MEMORY_LIMIT
            leftovers = [path for path in temp_folder.rglob("*") if path.is_file()]
            assert leftovers == []

    # Exactly the second version is in the warehouse, seen through the API.
    for resource_name, count in (("loans", totals.loans), ("installments", totals.installments)):
        page = client.get(f"/api/data?loan_type=RETAIL&resource={resource_name}").json()
        assert (page["count"], page["snapshot_version"]) == (count, 2)
        assert all(row["loan_account_number"].startswith("V2_") for row in page["results"])
    loans = FactLoan.objects.for_tenant("BANK001").filter(loan_type="RETAIL")
    total = loans.aggregate(total=Sum("original_loan_amount"))["total"]
    assert total == Decimal(totals.loan_amount)
    datasets = client.get("/api/profiling?loan_type=RETAIL").json()["datasets"]
    assert datasets["payment"]["row_count"] == totals.installments
    assert set(ValidationSummary.unscoped.values_list("severity", flat=True)) == {"FIX"}

    # This process was the client that uploads, the bank and the API.
    print(f"client + bank + API: {(_own_peak() - peak_before) // MIB} MiB more than before")
    assert _own_peak() - peak_before < MEMORY_LIMIT
