"""Profile the four masked TeamSec CSVs and emit `expected_real.json` (plan §3.1, §3.5).

Usage:
    python scripts/profile_real_data.py --data-dir data/raw \
        --out tests/fixtures/expected_real.json

Only aggregate numbers are written, never rows or id values.
Stdlib only, so it runs anywhere without `uv sync`.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from collections.abc import Iterator
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path

ID_COLS = {"loan_account_number", "customer_id"}
# NEDEN 0.01: amounts carry 2 decimals, so differences up to one cent are rounding noise
# (plan X010).
TOLERANCE = Decimal("0.01")
# NEDEN: a column with more distinct values is not categorical; stop counting.
CATEGORY_CAP = 1000
LARGE_TARGET = 209_715_200  # 200 MiB
LARGE_TARGET_DECIMAL = 200_000_000
CLAIMED_GROUPS = 227_530  # unverified draft claim (plan §3.1) -> 199,999,921 bytes
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")
Q10 = Decimal("0.0000000001")
DOTTED = re.compile(r"\d\d\.\d\d\.\d{4}")


def dstr(value: Decimal) -> str:
    # NEDEN: format 'f' avoids exponent notation so the JSON is stable and readable.
    return format(value, "f")


def q(value: Decimal, exp: Decimal) -> str:
    return dstr(value.quantize(exp, rounding=ROUND_HALF_UP))


# --- parsing helpers -----------------------------------------------------------------------


def parse_date(value: str) -> tuple[str, date] | None:
    """Return (format name, date) for YYYYMMDD / YYYY-MM-DD / DD.MM.YYYY, else None."""
    try:
        if len(value) == 8 and value.isdigit():
            return "YYYYMMDD", date(int(value[:4]), int(value[4:6]), int(value[6:]))
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            return "YYYY-MM-DD", date(int(value[:4]), int(value[5:7]), int(value[8:]))
        if len(value) == 10 and value[2] == "." and value[5] == ".":
            return "DD.MM.YYYY", date(int(value[6:]), int(value[3:5]), int(value[:2]))
    except ValueError:
        return None
    return None


def to_decimal(value: str) -> Decimal | None:
    try:
        number = Decimal(value)
    except ArithmeticError:
        return None
    return number if number.is_finite() else None


class FileFacts:
    """Raw-file facts collected while the file streams through."""

    def __init__(self) -> None:
        self.bytes = 0
        self.crlf_lines = 0
        self.lf_lines = 0
        self.bom = False
        self.max_line = 0  # bytes, line terminator excluded
        self.last_len = 0  # raw length of the line most recently read (terminator included)
        self.header_len = 0


def iter_lines(path: Path, facts: FileFacts) -> Iterator[str]:
    # NEDEN streaming: files go up to 200 MiB in the large-file test; never load them whole.
    with path.open("rb") as handle:
        for number, raw in enumerate(handle):
            facts.bytes += len(raw)
            facts.last_len = len(raw)
            if number == 0:
                facts.bom = raw.startswith(b"\xef\xbb\xbf")
                facts.header_len = len(raw)
            body = raw.rstrip(b"\r\n")
            if raw.endswith(b"\r\n"):
                facts.crlf_lines += 1
            elif raw.endswith(b"\n"):
                facts.lf_lines += 1
            facts.max_line = max(facts.max_line, len(body))
            yield raw.decode("utf-8")


class Column:
    """Streaming per-column statistics. All arithmetic is Decimal (never float)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.is_date = name.endswith("_date")
        self.is_id = name in ID_COLS
        self.n = self.empty = 0
        self.numeric = not (self.is_date or self.is_id)
        self.count = 0
        self.total = self.squares = Decimal(0)
        self.min: Decimal | None = None
        self.max: Decimal | None = None
        self.scale = self.negative = self.non_integer = self.open_unit = 0
        self.cats: Counter[str] | None = None if (self.is_date or self.is_id) else Counter()
        self.date_formats: Counter[str] = Counter()
        self.unparseable = 0
        self.bad_id = 0

    def add(self, value: str) -> None:
        self.n += 1
        if value == "":
            self.empty += 1
            return
        if self.is_date:
            parsed = parse_date(value)
            if parsed:
                self.date_formats[parsed[0]] += 1
            else:
                self.unparseable += 1
            return
        if self.is_id:
            # NEDEN V002: control characters or > 64 chars are rejected by the adapter.
            if len(value) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in value):
                self.bad_id += 1
            return
        if self.cats is not None:
            self.cats[value] += 1
            if len(self.cats) > CATEGORY_CAP:
                self.cats = None
        if self.numeric:
            number = to_decimal(value)
            if number is None:
                self.numeric = False
                return
            self.count += 1
            self.total += number
            self.squares += number * number
            self.min = number if self.min is None else min(self.min, number)
            self.max = number if self.max is None else max(self.max, number)
            self.scale = max(self.scale, max(0, -number.as_tuple().exponent))  # type: ignore[operator]
            self.negative += number < 0
            self.non_integer += number != number.to_integral_value()
            self.open_unit += self.name.endswith("_rate") and 0 < number < 1

    def report(self) -> dict:
        out: dict = {"empty": self.empty}
        # NEDEN: 100*n_empty/n_rows in Decimal; integer division would give 25, not 25.0000.
        out["null_pct"] = null_pct(self.empty, self.n)
        if self.is_id:
            out["kind"] = "id"
            out["bad_id"] = self.bad_id
        elif self.is_date:
            out["kind"] = "date"
            out["formats"] = dict(sorted(self.date_formats.items()))
            out["unparseable"] = self.unparseable
        else:
            out["kind"] = "numeric" if self.numeric and self.count else "categorical"
            if self.numeric and self.count:
                out["numeric"] = numeric_report(self)
            if self.cats is not None:
                out["categorical"] = categorical_report(self.cats)
        return out


def null_pct(empty: int, rows: int) -> str:
    return q(Decimal(100) * empty / rows, Q4) if rows else "0.0000"


def stddev_pop(count: int, total: Decimal, squares: Decimal) -> Decimal:
    # NEDEN: E[x^2]-E[x]^2 in 50-digit Decimal is exact enough; float would drift on 1e9 sums.
    mean = total / count
    return (squares / count - mean * mean).sqrt()


def numeric_report(col: Column) -> dict:
    assert col.min is not None and col.max is not None
    return {
        "min": dstr(col.min),
        "max": dstr(col.max),
        "sum": dstr(col.total),
        "avg": q(col.total / col.count, Q4),
        "stddev_pop": q(stddev_pop(col.count, col.total, col.squares), Q2),
        "stddev_pop_full": q(stddev_pop(col.count, col.total, col.squares), Q10),
        "max_scale": col.scale,
        "negative": col.negative,
        "non_integer": col.non_integer,
        "open_0_1_rate": col.open_unit,
    }


def categorical_report(cats: Counter[str]) -> dict:
    # NEDEN alphabetical tie-break: Counter.most_common depends on insertion order.
    value, count = sorted(cats.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    return {"unique": len(cats), "most_frequent": value, "most_frequent_count": count}


# --- one CSV -------------------------------------------------------------------------------


class Table:
    """Streams one CSV; `rows()` yields dicts keyed by header name (not by position)."""

    def __init__(self, path: Path, exact: tuple[str, ...] = ()) -> None:
        self.path = path
        # NEDEN: exact value counts for a few low-cardinality-in-practice rate columns.
        self.exact: dict[str, Counter[str]] = {name: Counter() for name in exact}
        self.facts = FileFacts()
        self.header: list[str] = []
        self.columns: dict[str, Column] = {}
        self.rows_n = self.empty_rows = self.bad_width = 0
        self.patterns: Counter[str] = Counter()

    def rows(self) -> Iterator[dict[str, str]]:
        reader = csv.reader(iter_lines(self.path, self.facts), delimiter=";")
        for number, record in enumerate(reader):
            if number == 0:
                self.header = record
                self.columns = {name: Column(name) for name in record}
                continue
            if not record:
                self.empty_rows += 1
                continue
            if len(record) != len(self.header):
                self.bad_width += 1
                continue
            self.rows_n += 1
            for name, value in zip(self.header, record, strict=True):
                self.columns[name].add(value)
                self._patterns(value)
                if name in self.exact:
                    self.exact[name][value] += 1
            yield dict(zip(self.header, record, strict=True))

    def _patterns(self, value: str) -> None:
        # NEDEN: proves the "unit/locale" variants of the task text never occur in the real data.
        if "%" in value:
            self.patterns["percent_sign"] += 1
        if "bps" in value.lower():
            self.patterns["bps"] += 1
        if len(value) == 10 and DOTTED.fullmatch(value):
            self.patterns["DD.MM.YYYY"] += 1
        if "Kapal" in value:
            self.patterns["Kapali"] += 1
        if "paid" in value.lower():
            self.patterns["Paid"] += 1

    def report(self) -> dict:
        f = self.facts
        return {
            "bytes": f.bytes,
            "rows": self.rows_n,
            "empty_rows": self.empty_rows,
            "wrong_width_rows": self.bad_width,
            "delimiter": ";",
            "crlf": f.crlf_lines > 0 and f.lf_lines == 0,
            "crlf_lines": f.crlf_lines,
            "lf_only_lines": f.lf_lines,
            "bom": f.bom,
            "header": self.header,
            "max_line_bytes": f.max_line,
            "pattern_counts": {
                k: self.patterns.get(k, 0)
                for k in ("percent_sign", "bps", "DD.MM.YYYY", "Kapali", "Paid")
            },
            "columns": {name: col.report() for name, col in self.columns.items()},
        }


# --- rule families -------------------------------------------------------------------------


def dec(row: dict[str, str], key: str) -> Decimal:
    value = to_decimal(row[key])
    return value if value is not None else Decimal(0)


def dt(row: dict[str, str], key: str) -> date | None:
    parsed = parse_date(row[key]) if row[key] else None
    return parsed[1] if parsed else None


def credit_pass(table: Table) -> tuple[dict[str, dict], Counter, set[str]]:
    """Collect per-loan facts and the credit-only rules (X007, X008, X011, V011, D001, D002)."""
    loans: dict[str, dict] = {}
    rules: Counter[str] = Counter()
    dupes = 0
    customers: set[str] = set()
    for row in table.rows():
        key = row["loan_account_number"]
        dupes += key in loans
        customers.add(row["customer_id"])
        loan = {
            "total": dec(row, "total_installment_count"),
            "outstanding": dec(row, "outstanding_installment_count"),
            "paid": dec(row, "paid_installment_count"),
            "original": dec(row, "original_loan_amount"),
            "balance": dec(row, "outstanding_principal_balance"),
            "start": dt(row, "loan_start_date"),
            "first": dt(row, "first_payment_date"),
            "final": dt(row, "final_maturity_date"),
        }
        loans[key] = loan
        rules["X007"] += loan["paid"] + loan["outstanding"] != loan["total"]
        rules["X008"] += loan["outstanding"] > loan["total"]
        rules["X011"] += loan["balance"] > loan["original"]
        rules["V011"] += loan["total"] == 0
        rules["D001"] += bool(loan["start"] and loan["first"] and loan["start"] > loan["first"])
        rules["D002"] += bool(loan["first"] and loan["final"] and loan["first"] > loan["final"])
    rules["duplicate_loan_keys"] = dupes
    return loans, rules, customers


def payment_pass(table: Table, loans: dict[str, dict]) -> tuple[dict, Counter, dict]:
    """Row-level plan rules (X009, X010, X014, X015, D005, D006, ...) and per-loan aggregates."""
    rules: Counter[str] = Counter()
    agg: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()
    orphan_rows = 0
    loan_bytes: dict[str, int] = {}
    for row in table.rows():
        key = row["loan_account_number"]
        loan_bytes[key] = loan_bytes.get(key, 0) + table.facts.last_len
        rules["duplicate_loan_installment_keys"] += (key, row["installment_number"]) in seen
        seen.add((key, row["installment_number"]))
        amount, principal = dec(row, "installment_amount"), dec(row, "principal_component")
        parts = principal + dec(row, "interest_component") + dec(row, "kkdf_component")
        parts += dec(row, "bsmv_component")
        rules["X009"] += amount < principal
        rules["X010"] += abs(amount - parts) > TOLERANCE
        rules["principal_component_zero"] += principal == 0
        status, actual = row["installment_status"], dt(row, "actual_payment_date")
        sched = dt(row, "scheduled_payment_date")
        remaining = any(dec(row, k) > 0 for k in row if k.startswith("remaining_"))
        rules["X015"] += status == "K" and remaining
        rules["D005"] += status == "K" and row["actual_payment_date"] == ""
        rules["D006"] += status == "A" and row["actual_payment_date"] != ""
        rules["paid_before_due"] += bool(actual and sched and actual < sched)
        loan = loans.get(key)
        if loan is None:
            orphan_rows += 1
            continue
        rules["X014"] += bool(sched and loan["start"] and sched < loan["start"])
        entry = agg.setdefault(key, {"n": 0, "principal": Decimal(0), "plan": []})
        entry["n"] += 1
        entry["principal"] += principal
        entry["plan"].append((int(dec(row, "installment_number")), sched))
    rules["orphan_payment_rows"] = orphan_rows
    rules["orphan_payment_loans"] = len(set(loan_bytes) - set(loans))
    return agg, rules, loan_bytes


def plan_rules(loans: dict[str, dict], agg: dict[str, dict]) -> Counter:
    """Loan-level rules that compare the credit row with its whole plan (X005, X006, X012, ...)."""
    rules: Counter[str] = Counter()
    for key, loan in loans.items():
        entry = agg.get(key)
        if entry is None:
            rules["loans_without_plan"] += 1
            continue
        rules["X006"] += entry["n"] != loan["total"]
        rules["X016"] += entry["principal"] != loan["original"]
        numbers = sorted({n for n, _ in entry["plan"]})
        rules["X005"] += numbers != list(range(numbers[0], numbers[-1] + 1))
        dates = [d for _, d in sorted(entry["plan"], key=lambda p: p[0]) if d]
        if dates:
            rules["X012"] += bool(loan["first"] and min(dates) != loan["first"])
            rules["X013"] += bool(loan["final"] and max(dates) > loan["final"])
        rules["equal_consecutive_dates_loans"] += any(
            a == b for a, b in zip(dates, dates[1:], strict=False)
        )
    return rules


def credit_highlights(table: Table) -> dict:
    """Per-type counts the plan quotes in §3.1 (rates, ratings, past-due)."""
    cols = table.columns
    nominal = table.exact["nominal_interest_rate"]
    kkdf = table.exact["kkdf_rate"]
    dpd = table.exact["days_past_due"]

    def count_where(counter: Counter[str], test) -> int:
        return sum(n for v, n in counter.items() if (d := to_decimal(v)) is not None and test(d))

    return {
        "nominal_rate_eq_0": count_where(nominal, lambda d: d == 0),
        "nominal_rate_eq_100": count_where(nominal, lambda d: d == 100),
        "nominal_rate_gt_100": count_where(nominal, lambda d: d > 100),
        "nominal_rate_0_lt_x_le_1": count_where(nominal, lambda d: 0 < d <= 1),
        "nominal_rate_min_nonzero": min_nonzero(nominal),
        "kkdf_rate_eq_0": count_where(kkdf, lambda d: d == 0),
        "days_past_due_gt_0": count_where(dpd, lambda d: d > 0),
        "rating_blank_internal": cols["internal_rating"].empty,
        "rating_blank_external": cols["external_rating"].empty,
    }


# --- assembly ------------------------------------------------------------------------------


def large_file_estimate(facts: FileFacts, order: list[int]) -> dict:
    """How many byte-identical copies of the plan (header once) reach the 200 MiB target."""
    body = facts.bytes - facts.header_len
    copies = -(-(LARGE_TARGET - facts.header_len) // body)
    cum = [0]
    for size in order:
        cum.append(cum[-1] + size)
    groups = len(order)

    def at_groups(count: int) -> int:
        cycles, rest = divmod(count, groups)
        return facts.header_len + cycles * body + cum[rest]

    def groups_to_reach(target: int) -> int:
        cycles, need = divmod(target - facts.header_len, body)
        return cycles * groups + next(k for k, c in enumerate(cum) if c >= need)

    return {
        "header_bytes": facts.header_len,
        "body_bytes": body,
        "copies_needed_for_200MiB": copies,
        "bytes_at_needed_copies": facts.header_len + copies * body,
        "bytes_at_9_copies": facts.header_len + 9 * body,
        "nine_copies_reach_200MiB": facts.header_len + 9 * body >= LARGE_TARGET,
        "loan_groups_per_copy": groups,
        "bytes_at_227530_groups": at_groups(CLAIMED_GROUPS),
        "groups_to_reach_200MB_decimal": groups_to_reach(LARGE_TARGET_DECIMAL),
        "groups_to_reach_200MiB": groups_to_reach(LARGE_TARGET),
        "group_order_assumption": "loan groups in first-appearance order of the payment file",
    }


def profile_type(data_dir: Path, kind: str) -> tuple[dict, set[str], dict]:
    prefix = kind.lower()
    exact = ("nominal_interest_rate", "kkdf_rate", "days_past_due")
    credit = Table(data_dir / f"{prefix}_credit_masked.csv", exact)
    payment = Table(data_dir / f"{prefix}_payment_plan_masked.csv")
    loans, credit_rules, customers = credit_pass(credit)
    agg, pay_rules, loan_bytes = payment_pass(payment, loans)
    rules = credit_rules + pay_rules + plan_rules(loans, agg)
    status = payment.columns["installment_status"].cats or Counter()
    result = {
        "files": {"credit": credit.report(), "payment": payment.report()},
        "rules": {k: rules[k] for k in sorted(RULE_KEYS)},
        "installment_status_counts": dict(sorted(status.items())),
        "loan_status_code_counts": dict(sorted(credit.columns["loan_status_code"].cats.items())),
        "highlights": credit_highlights(credit),
    }
    return result, customers, {"facts": payment.facts, "order": list(loan_bytes.values())}


RULE_KEYS = (
    "X005 X006 X007 X008 X009 X010 X011 X012 X013 X014 X015 X016 V011 D001 D002 D005 D006 "
    "principal_component_zero paid_before_due equal_consecutive_dates_loans loans_without_plan "
    "duplicate_loan_keys duplicate_loan_installment_keys orphan_payment_rows orphan_payment_loans"
).split()


def min_nonzero(values: Counter[str]) -> str | None:
    numbers = [d for v in values if (d := to_decimal(v)) is not None and d != 0]
    return dstr(min(numbers)) if numbers else None


def build_profile(data_dir: Path) -> dict:
    # NEDEN prec 50: sums of squares of 1e9-scale amounts must stay exact.
    with localcontext() as ctx:
        ctx.prec = 50
        out: dict = {"schema": 1, "types": {}}
        customers: dict[str, set[str]] = {}
        retail_plan: dict = {}
        for kind in ("COMMERCIAL", "RETAIL"):
            out["types"][kind], customers[kind], plan = profile_type(data_dir, kind)
            if kind == "RETAIL":
                retail_plan = plan
        out["common_customer_ids"] = len(customers["COMMERCIAL"] & customers["RETAIL"])
        out["large_file_estimate_retail"] = large_file_estimate(
            retail_plan["facts"], retail_plan["order"]
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, default=Path("data/raw"))
    parser.add_argument("--out", type=Path, default=Path("tests/fixtures/expected_real.json"))
    args = parser.parse_args()
    profile = build_profile(args.data_dir)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(profile, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
