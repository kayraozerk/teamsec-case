"""`make demo`: users, API keys and data for the three banks on the running Docker stack.

Every step is skipped if its result is already there, so it can be run again at any time.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

from scripts.demo_data import invented_snapshot, split_masked_files
from scripts.live_stack import ROOT, Stack, StackError, manage
from tests.scenarios.factory import make_invalid

# bank -> number of invented loans; different sizes, so that nobody can mix up two banks.
BANKS = {
    "BANK001": {"RETAIL": 900, "COMMERCIAL": 220},
    "BANK002": {"RETAIL": 640, "COMMERCIAL": 150},
    "BANK003": {"RETAIL": 380, "COMMERCIAL": 310},
}
CREDENTIALS = ROOT / ".local" / "demo-credentials.json"
MASKED = ROOT / "data" / "raw"
TRY_IT = ROOT / "data" / "generated" / "demo"


def accounts(stack: Stack) -> tuple[dict, bool]:
    """bank -> user name, password and API key; True if they were created just now."""
    try:
        saved = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
        stack.api_keys = {bank: saved[bank]["api_key"] for bank in BANKS}
        # NEDEN ask the API: after `make clean` the file still exists, but the database is new.
        if all(stack.get(bank, "/api/jobs").status_code == 200 for bank in BANKS):
            return saved, False
    except (FileNotFoundError, ValueError, KeyError):
        pass
    created = {}
    for bank in BANKS:
        username = f"demo-{bank.lower()}"
        user = ("--tenant", bank, "--username", username, "--reset-password")
        created[bank] = {
            "username": username,
            "password": manage("create_dashboard_user", *user),
            "api_key": manage("create_api_key", "--tenant", bank, "--name", "demo", "--replace"),
        }
    save_private(CREDENTIALS, json.dumps(created, indent=2) + "\n")
    stack.api_keys = {bank: account["api_key"] for bank, account in created.items()}
    return created, True


def save_private(path: Path, text: str) -> None:
    """Write a file that only its owner may read."""
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    # NEDEN the mode at creation: with chmod afterwards others could read it for a moment.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(text)


def load_data(stack: Stack, masked: bool) -> None:
    for loan_type in ("RETAIL", "COMMERCIAL"):
        parts = split_masked_files(MASKED, loan_type, tuple(BANKS)) if masked else {}
        for bank, sizes in BANKS.items():
            version = stack.published_version(bank, loan_type)
            if version is None or masked:
                data = parts.get(bank) or invented_snapshot(bank, loan_type, sizes[loan_type])
                version = stack.upload(bank, loan_type, data.credit, data.payment)
            elif loan_count(stack, bank, loan_type):
                # NEDEN not again: the reviewer may have uploaded a file of their own meanwhile.
                show(stack, bank, loan_type, "zaten yüklü")
                continue
            job = stack.sync(bank, loan_type, version)
            if job["status"] != "SUCCEEDED":
                raise StackError(
                    f"{bank}/{loan_type} yüklenemedi: iş {job['status']} "
                    f"({job['error_code'] or 'doğrulama hatası'})."
                )
            show(stack, bank, loan_type, f"bankaya yüklendi, sürüm {version} senkronize edildi")


def loan_count(stack: Stack, bank: str, loan_type: str) -> int:
    answer = stack.get(bank, "/api/data", loan_type=loan_type, page_size=1)
    if answer.status_code != 200:
        raise StackError(f"/api/data HTTP {answer.status_code} döndü.")
    return answer.json()["count"]


def show(stack: Stack, bank: str, loan_type: str, what: str) -> None:
    print(f"  {bank} {loan_type:<10} {loan_count(stack, bank, loan_type):>6} kredi  {what}")


def write_files_to_try() -> None:
    """CSV pairs for the upload page: a good one, one with errors, one with an unknown category."""
    good = invented_snapshot("try-it", "RETAIL", 500)
    TRY_IT.mkdir(parents=True, exist_ok=True)
    # NEDEN KPL: the task's example of a spelling that only the optional LLM can map.
    unknown = replace(good, payment=good.payment.replace(b";K;", b";KPL;"))
    pairs = {"gecerli": good, "hatali": make_invalid(good), "kisaltma": unknown}
    for name, data in pairs.items():
        (TRY_IT / f"{name}_credit.csv").write_bytes(data.credit)
        (TRY_IT / f"{name}_payment.csv").write_bytes(data.payment)


def print_guide(stack: Stack, users: dict, is_new: bool) -> None:
    print(f"\nArayüz: {stack.web.replace('127.0.0.1', 'localhost')}/\n")
    for bank, user in users.items():
        secret = f"parola: {user['password']}" if is_new else "parola: aşağıdaki dosyada"
        print(f"  {bank}  kullanıcı: {user['username']}  {secret}")
        if is_new:
            print(f"           API anahtarı: {user['api_key']}")
    path = CREDENTIALS.relative_to(ROOT)
    if is_new:
        print(f"\nParola ve anahtarlar bir daha gösterilmez; kopyaları {path} dosyasında.")
    else:
        print(f"\nKullanıcılar önceden oluşturulmuştu; parola ve anahtarları {path} dosyasında.")
        print("Yenilerini üretmek için dosyayı silip 'make demo' komutunu tekrarlayın;")
        print("eskiler geçersiz olur.")
    folder = TRY_IT.relative_to(ROOT)
    print(f"""
Deneyin:
  1. BANK001 ile girin; Krediler, Taksitler, Profil ve Doğrulama sekmelerine,
     RETAIL ve COMMERCIAL için ayrı ayrı bakın.
  2. RETAIL > Yükleme: {folder}/gecerli_credit.csv ve gecerli_payment.csv
     dosyalarını yükleyip senkronize edin. Eski veri tamamen değişir (500 kredi).
  3. Aynı yerden hatali_credit.csv ve hatali_payment.csv yükleyin. İş reddedilir,
     500 kredi yerinde kalır; nedeni Doğrulama sekmesindedir.
  4. kisaltma_*.csv dosyalarında ödenmiş taksitler "KPL" yazar. LLM kapalıyken sürüm
     reddedilir; açıkken eşlenir ve AI eşlemeleri sekmesinde görünür (README).
  5. Çıkıp BANK002 ile girin: yalnız o bankanın verisi görünür.
  6. Dört görev senaryosu: make scenarios""")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--masked", action="store_true", help="use the CSVs in data/raw")
    masked = parser.parse_args().masked
    has_masked = len(list(MASKED.glob("*_masked.csv"))) == 4
    if masked and not has_masked:
        raise StackError("data/raw içinde maskeli CSV'ler yok. Önce: make data-link DATA_SRC=...")

    stack = Stack()
    missing = [bank for bank in BANKS if bank not in stack.bank_keys]
    if missing:
        raise StackError(f".env dosyasındaki BANK_KEYS satırında eksik: {', '.join(missing)}")
    print("Kullanıcılar ve API anahtarları hazırlanıyor...")
    users, is_new = accounts(stack)
    print("Maskeli veri üç bankaya bölünüyor:" if masked else "Demo verisi:")
    load_data(stack, masked)
    if has_masked and not masked:
        print("  data/raw dolu; maskeli veriyi yüklemek için: make demo DATA=masked")
    write_files_to_try()
    print_guide(stack, users, is_new)


if __name__ == "__main__":
    try:
        main()
    except StackError as error:
        sys.exit(f"HATA: {error}")
