"""Write a large, valid, synthetic snapshot: credit.csv + payment.csv.

Usage:
    python -m scripts.generate_large_dataset --loan-type RETAIL --target-bytes 209715200 \
        --seed 42 --out-dir data/generated/200mib

The payment file is the big one: loans are added until it has at least --target-bytes.

NEDEN synthetic and not copies of the masked CSVs: it runs everywhere, also in CI and for
somebody who does not have the data, and every total is known before the file is loaded.
NEDEN one loan at a time: memory stays the same for 1 MiB and for 200 MiB.
"""

from __future__ import annotations

import argparse
import calendar
import json
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from random import Random

from adapter.contract import LOAN_TYPES, load_contract

MIB = 1024 * 1024
BUFFER = MIB
TERMS = (3, 6, 9, 12, 12, 18)  # installments per loan: 10 on average, close to the real files
FIRST_MONTH = 2024 * 12  # all loans start in 2024; months are counted as year * 12 + month


@dataclass
class Totals:
    """What was written. A test compares these numbers with the warehouse and the API."""

    loans: int = 0
    installments: int = 0
    credit_bytes: int = 0
    payment_bytes: int = 0
    loan_amount: str = "0"  # sum of original_loan_amount


def generate(
    out_dir: Path, loan_type: str, target_bytes: int, seed: int = 42, id_prefix: str = "GEN_"
) -> Totals:
    """Write both files into out_dir; the same arguments always give the same bytes."""
    contract = load_contract()
    credit_header, payment_header = (
        [f.name for f in contract.fields_for(loan_type, kind)] for kind in ("credit", "payment")
    )
    # NEDEN mode "x" below: never overwrite a file that is already there.
    out_dir.mkdir(parents=True, exist_ok=True)
    random = Random(seed)  # noqa: S311 - test data, not a secret
    totals, cents = Totals(), 0
    with (
        (out_dir / "credit.csv").open("xb", BUFFER) as credit,
        (out_dir / "payment.csv").open("xb", BUFFER) as payment,
    ):
        totals.credit_bytes = credit.write(_line(credit_header))
        totals.payment_bytes = payment.write(_line(payment_header))
        # NEDEN whole loans only: a plan cut in the middle would no longer match its loan, so
        # the file ends up to one plan (about 1.5 KB) above the target.
        while totals.payment_bytes < target_bytes or totals.loans == 0:
            totals.loans += 1
            loan, plan = _loan_and_plan(random, loan_number(id_prefix, totals.loans), totals.loans)
            totals.credit_bytes += credit.write(_line([loan[name] for name in credit_header]))
            totals.payment_bytes += payment.write(b"".join(map(_line, plan)))
            totals.installments += len(plan)
            cents += loan["cents"]
    totals.loan_amount = _money(cents)
    return totals


def loan_number(id_prefix: str, count: int) -> str:
    """The number of the count-th loan: unique up to 100 million, but not in sorted order.

    NEDEN not simply `count`: PostgreSQL sorts and indexes rows that arrive in order much faster,
    and a bank's file is not sorted, so the measured times would look better than they are.
    NEDEN this formula: the factor shares no divisor with 10**8, so no number comes twice, and
    we do not have to remember the numbers already used.
    """
    return f"{id_prefix}{count * 61_803_399 % 10**8:08d}"


def _line(cells: list) -> bytes:
    return (";".join(map(str, cells)) + "\r\n").encode()  # same format as the bank's files


def _money(cents: int) -> str:
    # NEDEN whole cents and never a float: every sum of the plan is exact.
    return f"{cents // 100}.{cents % 100:02d}"


def _day(months: int, day: int) -> str:
    year, month = divmod(months, 12)
    last = calendar.monthrange(year, month + 1)[1]
    return date(year, month + 1, min(day, last)).strftime("%Y%m%d")


def _loan_and_plan(random: Random, number: str, count: int) -> tuple[dict, list[list]]:
    """One loan with its payment plan; the two agree with each other, so no rule is broken."""
    term = random.choice(TERMS)
    paid = random.randint(0, term)
    closed = paid == term
    amount = random.randrange(100_000, 50_000_000)  # cents
    rate = random.randrange(1000, 6000)  # yearly interest in hundredths of a percent
    start, day = FIRST_MONTH + random.randrange(12), random.randint(1, 31)

    plan, left, interest_total = [], amount, 0
    for n in range(1, term + 1):
        principal = amount // term if n < term else left
        interest = left * rate // 120_000
        kkdf, bsmv = interest * 15 // 100, interest * 5 // 100
        left -= principal
        interest_total += interest
        due = _day(start + n, day)
        parts = [_money(part) for part in (principal, interest, kkdf, bsmv)]
        is_paid = n <= paid
        plan.append(
            [
                number,
                n,
                due if is_paid else "",
                due,
                _money(principal + interest + kkdf + bsmv),
                *parts,
                "K" if is_paid else "A",
                *(["0"] * 4 if is_paid else parts),
            ]
        )

    # Columns of both loan types; the header picks the ones it needs.
    loan = {
        "cents": amount,
        "loan_account_number": number,
        "customer_id": f"CUST_{count:08d}",
        "customer_type": random.choice("TVI"),
        "loan_status_code": "K" if closed else "A",
        "days_past_due": 0,
        "final_maturity_date": plan[-1][3],
        "total_installment_count": term,
        "outstanding_installment_count": term - paid,
        "paid_installment_count": paid,
        "first_payment_date": plan[0][3],
        "original_loan_amount": _money(amount),
        "outstanding_principal_balance": _money(0 if closed else amount - paid * (amount // term)),
        "nominal_interest_rate": _money(rate),
        "total_interest_amount": _money(interest_total),
        "kkdf_rate": "15",
        "kkdf_amount": _money(interest_total * 15 // 100),
        "bsmv_rate": "5",
        "bsmv_amount": _money(interest_total * 5 // 100),
        "grace_period_months": 0,
        "installment_frequency": 1,
        "loan_start_date": _day(start, day),
        "loan_closing_date": plan[-1][3] if closed else "",
        "internal_rating": random.randint(1, 10),
        "external_rating": random.randrange(1900) if count % 20 else "",
        # RETAIL
        "insurance_included": random.choice("EH"),
        "customer_district_code": f"DISTRICT_{random.randint(1, 900)}",
        "customer_province_code": f"PROVINCE_{random.randint(1, 81)}",
        # COMMERCIAL
        "loan_product_type": "4",
        "loan_status_flag": "A",
        "customer_region_code": f"REGION_{random.randint(1, 7)}",
        "sector_code": random.randint(1, 20),
        "internal_credit_rating": random.randint(1, 10),
        "default_probability": f"0.{random.randrange(10_000):04d}",
        "risk_class": random.randint(1, 3),
        "customer_segment": random.randint(1, 4),
    }
    return loan, plan


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--loan-type", choices=LOAN_TYPES, default="RETAIL")
    parser.add_argument("--target-bytes", type=int, default=200 * MIB)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--id-prefix", default="GEN_")
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    totals = generate(args.out_dir, args.loan_type, args.target_bytes, args.seed, args.id_prefix)
    print(json.dumps(asdict(totals), indent=2))


if __name__ == "__main__":
    main()
