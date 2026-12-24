"""CSV pairs for `make demo`: invented portfolios, or the masked files split over the banks.

NEDEN invented data by default: the masked CSVs are not in the repository. The portfolios look
like the real files (same columns, ';', CRLF) and are varied on purpose: several date, rate and
category spellings, missing ratings, late payers and a few sums that do not add up. So every tab
of the dashboard has something to show. Same input, same bytes: nothing depends on the clock.
Money is counted in kuruş (int), never in float.
"""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from pathlib import Path
from random import Random

from tests.scenarios.factory import (
    COMMERCIAL_CREDIT_HEADER,
    PAYMENT_HEADER,
    RETAIL_CREDIT_HEADER,
    Snapshot,
)

TODAY = date(2026, 6, 30)  # the day on which the invented banks exported their files
HEADERS = {"RETAIL": RETAIL_CREDIT_HEADER, "COMMERCIAL": COMMERCIAL_CREDIT_HEADER}
DATE_FORMATS = ("%Y%m%d", "%d.%m.%Y", "%Y-%m-%d")
TERMS = {"RETAIL": (3, 6, 12, 18, 24, 36), "COMMERCIAL": (6, 12, 24, 36, 48)}


def invented_snapshot(name: str, loan_type: str, n_loans: int) -> Snapshot:
    """`n_loans` loans with their payment plans; `name` (e.g. the bank) seeds the randomness."""
    random = Random(f"{name}/{loan_type}")  # noqa: S311 - demo data, not a secret
    credit, payment, ids = [HEADERS[loan_type]], [PAYMENT_HEADER], []
    for number in range(1, n_loans + 1):
        loan_id = f"LOAN_{number:06d}"
        loan, plan = _loan(random, loan_type, loan_id, customer=random.randint(1, n_loans))
        # NEDEN by name: the two loan types have different columns in a different order.
        credit.append(";".join(str(loan[column]) for column in HEADERS[loan_type].split(";")))
        payment.extend(plan)
        ids.append(loan_id)
    return Snapshot(_csv(credit), _csv(payment), tuple(ids))


def _csv(lines: list[str]) -> bytes:
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _loan(random: Random, loan_type: str, loan_id: str, customer: int) -> tuple[dict, list[str]]:
    retail = loan_type == "RETAIL"
    term = random.choice(TERMS[loan_type])
    # NEDEN two draws multiplied: many small and few large loans, as in a real portfolio.
    amount = random.randint(5, 60) * random.randint(1, 10) * (100_000 if retail else 2_000_000)
    rate_bps = random.randint(2400, 6900) if retail else random.choice((0, 1850, 2975, 3650, 4420))
    kkdf_pct, bsmv_pct = (15, 15) if retail else (random.choice((0, 0, 15)), 5)
    day_format = random.choice(DATE_FORMATS)
    start = date(2023, 7, 1) + timedelta(days=random.randint(0, 1060))
    due = [_months_later(start, month) for month in range(1, term + 1)]
    missed = random.choice((0,) * 12 + (1, 1, 2, 4))  # most customers pay on time
    paid = max(sum(day <= TODAY for day in due) - missed, 0)
    late_since = due[paid] if paid < term and due[paid] < TODAY else None

    plan, left, interest_total = [], amount, 0
    for index, day in enumerate(due):
        principal = left if index == term - 1 else amount // term
        interest = left * rate_bps // 120_000  # one month of the yearly rate
        kkdf, bsmv = interest * kkdf_pct // 100, interest * bsmv_pct // 100
        parts = (principal, interest, kkdf, bsmv)
        # About one row in 300 does not add up: a WARNING, the bank's numbers are kept.
        total = sum(parts) + (500 if random.randrange(300) == 0 else 0)
        is_paid = index < paid
        plan.append(
            ";".join(
                (
                    loan_id,
                    str(index + 1),
                    day.strftime(day_format) if is_paid else "",
                    day.strftime(day_format),
                    _money(total),
                    *map(_money, parts),
                    random.choice(("K", "K", "Kapalı", "PAID") if is_paid else ("A", "A", "Açık")),
                    *(_money(0 if is_paid else part) for part in parts),
                )
            )
        )
        left -= principal
        interest_total += interest

    finished = paid == term
    # About one loan in 40 reports a wrong number of open installments: also only a WARNING.
    open_count = term - paid + (1 if random.randrange(40) == 0 else 0)
    loan = {
        "customer_id": f"CUST_{customer:05d}",
        "customer_type": random.choice("IIIIV" if retail else "VVVT"),
        "loan_account_number": loan_id,
        "loan_status_code": random.choice(("K", "Kapalı") if finished else ("A", "A", "Aktif")),
        "days_past_due": (TODAY - late_since).days if late_since else 0,
        "final_maturity_date": due[-1].strftime(day_format),
        "total_installment_count": term,
        "outstanding_installment_count": open_count,
        "paid_installment_count": paid,
        "first_payment_date": due[0].strftime(day_format),
        "original_loan_amount": _money(amount),
        "outstanding_principal_balance": _money(0 if finished else amount - amount // term * paid),
        "nominal_interest_rate": _rate(random, rate_bps),
        "total_interest_amount": _money(interest_total),
        "kkdf_rate": kkdf_pct,
        "kkdf_amount": _money(interest_total * kkdf_pct // 100),
        "bsmv_rate": bsmv_pct,
        "bsmv_amount": _money(interest_total * bsmv_pct // 100),
        "grace_period_months": 0,
        "installment_frequency": 1,
        "loan_start_date": start.strftime(day_format),
        "loan_closing_date": due[-1].strftime(day_format) if finished else "",
        "internal_rating": random.choice(("", *range(1, 11), *range(1, 11))),
        "external_rating": random.choice(("", *range(600, 1900, 100))),
        # only RETAIL
        "insurance_included": random.choice(("E", "E", "H", "Hayır")),
        "customer_district_code": f"DISTRICT_{random.choice('AAABBCDEFG')}",
        "customer_province_code": f"PROVINCE_{random.choice((34, 34, 34, 6, 6, 35, 16, 7, 1))}",
        # only COMMERCIAL
        "loan_product_type": 4,
        "loan_status_flag": "A",
        "customer_region_code": f"REGION_{random.choice((1, 1, 1, 2, 2, 3, 4, 5))}",
        "sector_code": random.choice((4, 4, 4, 7, 7, 11, 15, 21)),
        "internal_credit_rating": random.randint(1, 10),
        "default_probability": f"0.{random.randint(5, 40) * random.randint(1, 15):04d}",
        "risk_class": random.choice((1, 1, 1, 2, 2, 3)),
        "customer_segment": random.choice((1, 2, 2, 3, 4)),
    }
    return loan, plan


def _months_later(start: date, months: int) -> date:
    year, month = divmod(start.month - 1 + months, 12)
    return date(start.year + year, month + 1, min(start.day, 28))


def _money(kurus: int) -> str:
    return f"{kurus // 100}.{kurus % 100:02d}"


def _rate(random: Random, bps: int) -> str:
    """The same rate in one of the spellings the task names: 18.50, 18.50%, 1850 bps."""
    percent = _money(bps)
    return random.choice((percent, percent, f"{percent}%", f"{bps} bps"))


# ---- the masked files (make data-link) ---------------------------------------------------
def split_masked_files(folder: Path, loan_type: str, banks: tuple[str, ...]) -> dict:
    """bank -> Snapshot; every customer goes, with all loans and payments, to exactly one bank.

    NEDEN only in memory: the values must not end up in a second file on this disk.
    """
    prefix = loan_type.lower()
    credit = (folder / f"{prefix}_credit_masked.csv").read_bytes().splitlines()
    payment = (folder / f"{prefix}_payment_plan_masked.csv").read_bytes().splitlines()
    columns = credit[0].decode("utf-8-sig").split(";")
    customer_at, loan_at = columns.index("customer_id"), columns.index("loan_account_number")
    payment_loan_at = payment[0].decode("utf-8-sig").split(";").index("loan_account_number")

    credit_of = {bank: [credit[0]] for bank in banks}
    payment_of = {bank: [payment[0]] for bank in banks}
    loans_of: dict[str, list[str]] = {bank: [] for bank in banks}
    bank_of_loan: dict[bytes, str] = {}
    for line in filter(None, credit[1:]):
        cells = line.split(b";")
        # NEDEN a hash and not hash(): the same customer must land in the same bank every time.
        digest = hashlib.sha256(cells[customer_at]).digest()
        bank = banks[digest[0] % len(banks)]
        bank_of_loan[cells[loan_at]] = bank
        credit_of[bank].append(line)
        loans_of[bank].append(cells[loan_at].decode("utf-8"))
    for line in filter(None, payment[1:]):
        # NEDEN a default: a payment without a loan must be found by the adapter, not hidden here.
        payment_of[bank_of_loan.get(line.split(b";")[payment_loan_at], banks[0])].append(line)
    return {
        bank: Snapshot(
            b"\r\n".join(credit_of[bank]) + b"\r\n",
            b"\r\n".join(payment_of[bank]) + b"\r\n",
            tuple(loans_of[bank]),
        )
        for bank in banks
    }
