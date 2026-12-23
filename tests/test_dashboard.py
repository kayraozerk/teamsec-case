"""WP15: the web dashboard, driven like a browser does it (login, forms, redirects).

The chain is the real one: the upload goes to the simulated bank over HTTP, the worker command
loads it, and the assertions look at the HTML the user gets.
"""

import logging
import re
import uuid
from urllib.parse import urlencode

import httpx
import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.template import Context, Template
from django.test import Client

from adapter.bank_client import BankClient, BankUnavailable, UploadRefused
from adapter.contract import load_contract
from adapter.failures import MESSAGES
from adapter.job_queue import claim_next_job, fail_job
from adapter.models import SyncJob, SyncStage, SyncStatus, UserTenant
from dashboard.labels import LABELS
from dashboard.views import TABS
from scripts.check_rust_real import resolve_binary
from tests.scenarios.factory import build_snapshot
from tests.sync_helpers import INVALID, KEYS, VALID, VALID_2, fake_bank, running_bank

pytestmark = [
    # NEDEN all apps: the pages need the sessions, templates and static files too (see seeded_db for
    # why available_apps is given at all).
    pytest.mark.django_db(transaction=True, available_apps=django_settings.INSTALLED_APPS),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]

PASSWORD = "correct-horse-1"
LOANS = "/dashboard/RETAIL/loans"
UPLOAD = "/dashboard/RETAIL/upload"
SYNC = "/dashboard/RETAIL/sync"
STATUS = "/dashboard/RETAIL/status"
VALIDATION = "/dashboard/RETAIL/validation"
PAGES = [f"/dashboard/RETAIL/{tab}" for tab in TABS] + [STATUS]


@pytest.fixture
def bank(tmp_path):
    with running_bank(tmp_path / "bank") as url:
        yield url


def create_user(name="ayse", tenant: str | None = "BANK001") -> User:
    user = User.objects.create_user(name, password=PASSWORD)
    if tenant:
        UserTenant.objects.create(user=user, tenant_id=tenant)
    return user


def browser(tenant="BANK001", **options) -> Client:
    """A logged-in browser of an employee of `tenant`."""
    client = Client(**options)
    client.force_login(create_user(f"user-{tenant}", tenant))
    return client


def log_in(client: Client, password=PASSWORD, **fields):
    """Send the login form the way a browser does (Django's test client would send multipart)."""
    form = {"username": "ayse", "password": password} | fields
    kind = "application/x-www-form-urlencoded"
    return client.post("/login", urlencode(form), content_type=kind)


def csv_pair(snapshot) -> dict:
    return {
        "credit": SimpleUploadedFile("my credits.csv", snapshot.credit),
        "payment": SimpleUploadedFile("my payments.csv", snapshot.payment),
    }


def load(client: Client, snapshot, loan_type="RETAIL") -> None:
    """Upload, sync button, worker: what has to happen before a page shows data."""
    uploaded = client.post(f"/dashboard/{loan_type}/upload", csv_pair(snapshot))
    assert uploaded.status_code == 302, uploaded.content.decode()
    assert client.post(f"/dashboard/{loan_type}/sync").status_code == 302
    call_command("sync_worker", "--once")


def html(client: Client, path: str, **params) -> str:
    response = client.get(path, params)
    assert response.status_code == 200
    return response.content.decode()


# ---- login -------------------------------------------------------------------------------
@pytest.mark.parametrize("path", PAGES)
def test_every_page_needs_a_login(path):
    response = Client().get(path)
    assert response.status_code == 302
    assert response.url == f"/login?next={path}"


def test_login_and_logout():
    create_user()
    client = Client()
    wrong = log_in(client, password="wrong")
    assert "Kullanıcı adı veya parola hatalı." in wrong.content.decode()
    log_in(client)
    page = client.get(LOANS)
    assert "BANK001" in page.content.decode()
    assert "no-store" in page["Cache-Control"]  # the Back button after logout shows nothing
    assert client.get("/logout").status_code == 405  # a link cannot log anybody out
    client.post("/logout")
    assert client.get(LOANS).status_code == 302


@pytest.mark.parametrize(
    "target, lands_on", [(VALIDATION, VALIDATION), ("https://evil.example/", "/"), ("//evil", "/")]
)
def test_login_never_redirects_to_another_site(target, lands_on):
    create_user()
    assert log_in(Client(), next=target).url == lands_on


def test_user_without_a_bank_sees_no_page():
    client = Client()
    client.force_login(create_user(tenant=None))
    response = client.get(LOANS)
    assert response.status_code == 403
    assert "bir bankaya bağlı değil" in response.content.decode()


def test_posts_without_csrf_token_are_refused(bank):
    client = browser(enforce_csrf_checks=True)
    assert client.post(SYNC).status_code == 403
    assert client.post(UPLOAD, csv_pair(VALID)).status_code == 403
    assert client.post("/logout").status_code == 403
    assert client.get(SYNC).status_code == 405  # GET has no CSRF check, so it must do nothing
    assert not SyncJob.unscoped.exists()
    # The same browser with the token of the page may do it.
    token = re.search(r'name="csrfmiddlewaretoken" value="(\w+)"', html(client, LOANS)).group(1)
    assert client.post(SYNC, {"csrfmiddlewaretoken": token}).status_code == 302
    assert SyncJob.unscoped.count() == 1


# ---- tenant isolation --------------------------------------------------------------------
def test_other_bank_sees_no_data_jobs_or_uploads(bank):
    one, two = browser("BANK001"), browser("BANK002")
    load(one, build_snapshot("RETAIL", 3, id_prefix="SECRET_"))
    foreign = SyncJob.unscoped.get()
    # NEDEN data of its own, and a different version number: an empty page would prove little.
    load(two, VALID)
    load(two, VALID_2)

    assert "<dd>2</dd>" in html(two, LOANS)
    for path in PAGES:
        page = html(two, path)
        assert "SECRET_" not in page
        assert "BANK001" not in page
        assert str(foreign.pk) not in page
    assert two.get(VALIDATION, {"job_id": foreign.pk}).status_code == 404
    assert two.get(VALIDATION, {"job_id": uuid.uuid4()}).status_code == 404
    assert "bir kredi numarası bulunamadı" in html(two, LOANS, search="SECRET_")


def test_foreign_tenant_parameter_is_403():
    client = browser("BANK002")
    for path in PAGES:
        assert client.get(path, {"tenant_id": "BANK001"}).status_code == 403
        assert client.get(path, {"tenant_id": "BANK002"}).status_code == 200


def test_upload_and_sync_use_the_users_bank_whatever_the_form_says(bank):
    client = browser("BANK002")
    client.post(UPLOAD, csv_pair(VALID) | {"tenant_id": "BANK001", "tenant": "BANK001"})
    client.post(SYNC, {"tenant_id": "BANK001"})
    assert SyncJob.unscoped.get().tenant_id == "BANK002"
    answers = {
        tenant: httpx.get(
            f"{bank}/bank/{tenant}/RETAIL/current/manifest", headers={"X-Bank-Key": KEYS[tenant]}
        ).status_code
        for tenant in ("BANK001", "BANK002")
    }
    assert answers == {"BANK001": 404, "BANK002": 200}


# ---- upload, sync, data ------------------------------------------------------------------
def test_upload_then_sync_then_the_data_is_visible(bank, caplog):
    client = browser()
    with caplog.at_level(logging.DEBUG):
        answer = client.post(UPLOAD, csv_pair(VALID), follow=True).content.decode()
    assert "sürüm 1 olarak yayımlandı (3 kredi, 6 taksit satırı)" in answer
    for secret in (KEYS["BANK001"], VALID.loan_ids[0], "my credits"):
        assert secret not in caplog.text
    assert KEYS["BANK001"] not in answer

    assert client.post(SYNC).url == LOANS
    waiting = html(client, LOANS)
    assert "disabled" in waiting and 'data-active="true"' in waiting
    call_command("sync_worker", "--once")

    assert 'data-active="false"' in html(client, STATUS)  # the browser stops asking
    page = html(client, LOANS)
    assert "disabled" not in page
    assert all(loan in page for loan in VALID.loan_ids)
    assert "10.000,00" in page and "%45,50" in page and "01.03.2025" in page
    assert "Ödendi <strong>3</strong> (%50)" in page and "Ödenmedi <strong>3</strong>" in page

    plan = html(client, "/dashboard/RETAIL/installments", loan_account_number=VALID.loan_ids[1])
    assert plan.count('<th scope="row">') == 2
    assert VALID.loan_ids[0] not in plan
    profile = html(client, "/dashboard/RETAIL/profile")
    assert "original_loan_amount" in profile
    assert '<rect class="fill-main" width="50.0000%"' in profile  # actual_payment_date
    history = html(client, "/dashboard/RETAIL/history")
    assert "Tamamlandı" in history and "Elle" in history
    # The other loan type is a data set of its own.
    assert "Henüz veri yok" in html(client, "/dashboard/COMMERCIAL/loans")


def test_second_click_on_sync_does_not_start_a_second_job():
    client = browser()
    client.post(SYNC)
    assert "zaten açık bir iş vardı" in client.post(SYNC, follow=True).content.decode()
    assert SyncJob.unscoped.count() == 1


def test_rejected_version_keeps_the_old_data_and_says_why(bank):
    client = browser()
    load(client, VALID)
    before = html(client, LOANS).split("<tbody>")[1]
    load(client, INVALID)

    page = html(client, LOANS)
    assert page.split("<tbody>")[1] == before
    assert "Sürüm 2 hatalı veri içerdiği için alınmadı." in page
    assert "Sürüm 1 yayında kalmaya devam ediyor." in page
    assert "Teknik bir sorun" not in page
    reasons = html(client, VALIDATION)
    assert LABELS["N003"] in reasons and "20250230" in reasons
    assert reasons.index("Hatalar</h2>") < reasons.index("Otomatik düzeltmeler</h2>")

    # An older job stays readable.
    first = SyncJob.unscoped.get(source_version=1)
    assert LABELS["N003"] not in html(client, VALIDATION, job_id=first.pk)


def test_technical_failure_has_its_own_message():
    client = browser()
    client.post(SYNC)
    fail_job(claim_next_job(), "BANK_UNAVAILABLE")
    page = html(client, LOANS)
    assert "Teknik bir sorun oluştu: Bankaya ulaşılamadı." in page
    assert "yeniden denenecek" in page
    assert "hatalı veri" not in page


# ---- upload problems ---------------------------------------------------------------------
def test_missing_or_too_large_files_never_reach_the_bank(settings, monkeypatch):
    monkeypatch.setattr(BankClient, "upload", lambda *a, **k: pytest.fail("sent to the bank"))
    client = browser()
    assert "Bir CSV dosyası seçin." in client.post(UPLOAD).content.decode()
    settings.MAX_UPLOAD_FILE_BYTES = 1024 * 1024
    large = csv_pair(VALID) | {"credit": SimpleUploadedFile("big.csv", b"x" * (1024 * 1024 + 1))}
    answer = client.post(UPLOAD, large)
    assert "En fazla 1 MiB olabilir." in answer.content.decode()


def test_upload_is_stopped_before_the_files_are_read(settings, monkeypatch):
    """The CSRF check would otherwise write them to the disk, even for people not logged in."""

    def parse(*args):
        pytest.fail("the request body was read")

    monkeypatch.setattr("django.http.request.HttpRequest.parse_file_upload", parse)
    anonymous = Client(enforce_csrf_checks=True)
    anonymous.get("/login")  # gets a CSRF cookie, as an attacker would
    for path in ("/login", UPLOAD):
        assert anonymous.post(path, csv_pair(VALID)).url == "/login?next=/"
    settings.MAX_UPLOAD_REQUEST_BYTES = 100
    assert browser().post(UPLOAD, csv_pair(VALID)).status_code == 413


def test_refused_upload_is_explained(bank):
    broken = {name: SimpleUploadedFile("x.csv", b"no header") for name in ("credit", "payment")}
    answer = browser().post(UPLOAD, broken)
    assert "Banka dosyaları kabul etmedi." in answer.content.decode()


def test_silent_bank_is_explained(settings):
    settings.BANK_BASE_URL, settings.BANK_KEYS = "http://127.0.0.1:1", KEYS
    answer = browser().post(UPLOAD, csv_pair(VALID))
    assert "Bankadan yanıt alınamadı" in answer.content.decode()


@pytest.mark.parametrize(
    "answer, error",
    [
        (httpx.Response(503), BankUnavailable),
        (httpx.Response(201, json={"version": "1"}), BankUnavailable),
        (httpx.Response(413, json={"error": {"code": "PAYLOAD_TOO_LARGE"}}), UploadRefused),
    ],
)
def test_bank_client_never_repeats_an_upload(answer, error, tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return answer

    file = tmp_path / "x.csv"
    file.write_bytes(b"a;b\n")
    with file.open("rb") as credit, file.open("rb") as payment, pytest.raises(error):
        fake_bank(handler).upload("BANK001", "RETAIL", credit, payment)
    assert calls == ["/bank/BANK001/RETAIL/uploads"]


# ---- untrusted values, tables, empty pages -----------------------------------------------
def test_html_in_a_csv_is_shown_as_text(bank):
    client = browser()
    evil = "<script>alert(1)</script>"
    load(client, build_snapshot("RETAIL", 1, id_prefix=evil))
    loan = f"{evil}000001"
    for path, params in [
        (LOANS, {}),
        (LOANS, {"search": evil}),
        (LOANS, {"search": f"{evil}nothing"}),
        ("/dashboard/RETAIL/installments", {"loan_account_number": loan}),
    ]:
        page = html(client, path, **params)
        assert evil not in page
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    # The link to the installments of such a loan works.
    link = re.search(r'href="([^"]*loan_account_number=[^"]*)"', html(client, LOANS)).group(1)
    assert html(client, link).count('<th scope="row">') == 2

    # A rejected value is quoted on the validation page.
    bad = build_snapshot("RETAIL", 1)
    bad = type(bad)(bad.credit.replace(b"20250301", evil.encode()), bad.payment, bad.loan_ids)
    load(client, bad)
    page = html(client, VALIDATION)
    assert evil not in page and "&lt;script&gt;" in page


def test_paging_and_search(bank):
    client = browser()
    load(client, build_snapshot("RETAIL", 120))
    first, third = html(client, LOANS), html(client, LOANS, page=3)
    assert first.count('<th scope="row">') == 50
    assert "Sonraki sayfa" in first and "Önceki sayfa" not in first
    assert third.count('<th scope="row">') == 20
    assert "Sonraki sayfa" not in third and "Önceki sayfa" in third
    assert "Bu sayfada kayıt yok." in html(client, LOANS, page=9)

    found = html(client, LOANS, search="loan_0000")  # 1 to 99, upper and lower case
    assert "Toplam 99 kayıt" in found
    assert "?search=loan_0000&amp;page=2" in found
    assert "bulunamadı" in html(client, LOANS, search="no-such-loan")
    assert client.get(LOANS, {"page": "abc"}).status_code == 400


def test_pages_without_any_data():
    client = browser()
    for tab in ("loans", "installments", "profile"):
        assert "Henüz veri yok" in html(client, f"/dashboard/RETAIL/{tab}")
    assert "Henüz doğrulanan veri yok" in html(client, VALIDATION)
    assert "henüz iş yok" in html(client, "/dashboard/RETAIL/history")
    assert client.get("/dashboard/MORTGAGE/loans").status_code == 404


def test_new_data_replaces_the_old_data_on_the_page(bank):
    client = browser()
    load(client, VALID)
    load(client, VALID_2)
    page = html(client, LOANS)
    assert VALID_2.loan_ids[0] in page and VALID.loan_ids[0] not in page


# ---- texts and files ---------------------------------------------------------------------
def test_every_code_has_a_label():
    codes = {*load_contract().rules, *MESSAGES, *SyncStatus.values, *SyncStage.values}
    assert codes - LABELS.keys() == set()


@pytest.mark.parametrize(
    "template, expected",
    [
        ("{{ v|number }}", "1.234.567,50"),
        ("{{ v|percent }}", "%123.456.750,00"),
        ("{{ none|number }}", "–"),
        ("{{ rate|percent }}", "%45,50"),
        ("{{ day|profile_value:'date' }}", "31.01.2025"),
        ("{{ v|profile_value:'numeric' }}", "1.234.567,50"),
    ],
)
def test_turkish_number_format(template, expected):
    values = {"v": "1234567.50", "rate": "0.4550000000", "none": None, "day": "2025-01-31"}
    assert Template("{% load dashboard_format %}" + template).render(Context(values)) == expected


def test_static_files_are_served_without_debug(settings):
    assert settings.DEBUG is False
    for name in ("dashboard.css", "dashboard.js"):
        assert Client().get(f"/static/dashboard/{name}").status_code == 200
