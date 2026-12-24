"""Turn a clean snapshot into other snapshots whose correct result is known.

Usage:
    python -m scripts.make_variants --mode messy --loan-type RETAIL --seed 42 \
        --credit clean/credit.csv --payment clean/payment.csv --out-dir data/generated/messy

    messy      other spellings of the same values -> must load exactly like the clean snapshot
    invalid    cells/ (broken values, found by loan-normalizer) and
               links/ (orphans and duplicates, found by the SQL checks) -> both must be rejected
    isolation  BANK001/ BANK002/ BANK003/: the same loan numbers, every amount times 1, 2, 3

NEDEN every cell is rewritten from its OWN value and nothing is invented: 18.5 may become 18.5%
or 1850 bps, never a random rate. Only spellings that adapter/contracts/fields.toml accepts are
used, so a difference in the warehouse is a bug in the product and not in this script.
NEDEN one row at a time: it also works on the 200 MiB files of generate_large_dataset.py.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from random import Random

from adapter.contract import KINDS, LOAN_TYPES, Contract, Field, load_contract, normalize_key

TENANTS = ("BANK001", "BANK002", "BANK003")
BOM = "\ufeff"
EXTRA_COLUMN = "bank_note"

# (file, column, broken value, the rule that must report it)
BROKEN_CELLS = (
    ("credit", "loan_start_date", "20240230", "N003"),  # not in the calendar
    ("credit", "original_loan_amount", "0", "V006"),
    ("credit", "nominal_interest_rate", "-5", "V018"),
    ("credit", "loan_status_code", "XYZ", "N009"),
    ("credit", "customer_id", "", "V001"),
    ("payment", "scheduled_payment_date", "02.13.2024", "N003"),  # month 13
    ("payment", "principal_component", "-5", "V005"),
    ("payment", "remaining_interest", "1.005", "V016"),
    ("payment", "installment_amount", "1,000.50", "V004"),
    ("payment", "installment_status", "XYZ", "N009"),
    ("payment", "installment_number", "0", "V009"),
)
DUPLICATES = 3
ORPHAN_SHARE = 100  # one payment row in a hundred

Snapshot = dict[str, Path]  # {"credit": path, "payment": path}


# ---- reading and writing -----------------------------------------------------------------
def _rows(path: Path) -> Iterator[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as source:
        yield from csv.reader(source, delimiter=";")


def _write(path: Path, rows: Iterator[list[str]]) -> None:
    """In the format of the bank's own files: ';' and CRLF."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # NEDEN "x": with --out-dir = the input folder, "w" would destroy the input.
    with path.open("x", encoding="utf-8", newline="") as out:
        csv.writer(out, delimiter=";", lineterminator="\r\n").writerows(rows)


def _random(seed: int, kind: str) -> Random:
    # NEDEN a text seed: Python turns it into the same numbers in every process (unlike hash()).
    return Random(f"{seed}-{kind}")  # noqa: S311 - test data, not a secret


# ---- messy -------------------------------------------------------------------------------
class CellWriter:
    """Writes a value in another spelling that the contract accepts for this field."""

    def __init__(self, contract: Contract, random: Random):
        self.contract, self.random = contract, random
        self.spellings: dict[tuple[str, object], list[str]] = {}
        for name, aliases in (contract.enums | contract.bools).items():
            for alias, meaning in aliases.items():
                known = self.spellings.setdefault((name, meaning), [])
                for text in (alias, alias.lower(), alias.capitalize(), _full_width(alias)):
                    # NEDEN the check: Python's lower() of "İ" is two characters that do not
                    # become "İ" again, so that text is not a spelling of the alias.
                    if normalize_key(text) == alias and text not in known:
                        known.append(text)

    def write(self, field: Field, value: str) -> str:
        if value:
            options = getattr(self, f"_{field.type}", lambda field, value: [value])(field, value)
            value = self.random.choice(options)
        if self.random.random() < 0.1:  # N001: outer whitespace, also around an empty cell
            value = self.random.choice((f" {value}", f"{value}  ", f"\t{value} "))
        return value

    def _date(self, field: Field, value: str) -> list[str]:
        day = _parse_date(value, self.contract.meta["date_formats"])
        return [day.strftime(date_format) for date_format in self.contract.meta["date_formats"]]

    def _rate(self, field: Field, value: str) -> list[str]:
        percent = Decimal(value) * (1 if field.unit == "percent" else 100)
        bps = f"{percent * 100:f}"
        return [value, f"{percent:f}%", f"{percent:f} %", f"{bps} bps", f"{bps}BPS"]

    def _money(self, field: Field, value: str) -> list[str]:
        amount = Decimal(value)
        texts = [f"{amount:.{scale}f}" for scale in range(self.contract.meta["money_scale"] + 1)]
        return [text for text in texts if Decimal(text) == amount]  # 5.10 -> 5.1, never 5

    def _enum(self, field: Field, value: str) -> list[str]:
        return self.spellings[field.map, self.contract.enums[field.map][normalize_key(value)]]

    def _bool(self, field: Field, value: str) -> list[str]:
        return self.spellings[field.map, self.contract.bools[field.map][normalize_key(value)]]


def _full_width(text: str) -> str:
    """'K' -> 'Ｋ' (U+FF2B), as some Asian keyboards write it; NFKC turns it back."""
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


def _parse_date(value: str, formats: list[str]) -> datetime:
    for date_format in formats:
        try:
            day = datetime.strptime(value, date_format)
        except ValueError:
            continue
        if day.strftime(date_format) == value:  # strptime alone also reads "2024115"
            return day
    raise ValueError(f"not a clean snapshot: date {value!r}")


def make_messy(clean: Snapshot, loan_type: str, out_dir: Path, seed: int = 42) -> Snapshot:
    """Same content, other form: cells, column order, extra column, BOM, LF, blank lines."""
    contract = load_contract()
    out_dir.mkdir(parents=True, exist_ok=True)
    for kind in KINDS:
        random = _random(seed, kind)
        cells = CellWriter(contract, random)
        fields = {f.name: f for f in contract.fields_for(loan_type, kind)}
        rows = _rows(clean[kind])
        header = next(rows)
        order = random.sample(range(len(header)), len(header))
        with (out_dir / f"{kind}.csv").open("x", encoding="utf-8", newline="") as out:
            writer = csv.writer(out, delimiter=";", lineterminator="")
            out.write(BOM)
            writer.writerow([*(header[i] for i in order), EXTRA_COLUMN])
            for row in rows:
                # NEDEN the line end comes first: the last line of the file then has none.
                out.write("\n\n" if random.random() < 0.01 else "\n")
                messy = [cells.write(fields[header[i]], row[i]) for i in order]
                writer.writerow([*messy, "checked"])
    return snapshot_in(out_dir)


# ---- invalid -----------------------------------------------------------------------------
def make_broken_cells(clean: Snapshot, out_dir: Path, seed: int = 42) -> Snapshot:
    """Every entry of BROKEN_CELLS once, each in a row of its own."""
    for kind in KINDS:
        broken = [(column, value) for file, column, value, _ in BROKEN_CELLS if file == kind]
        chosen = _choose_rows(clean[kind], len(broken), _random(seed, kind))
        damage = dict(zip(chosen, broken, strict=True))

        def rows(kind=kind, damage=damage) -> Iterator[list[str]]:
            source = _rows(clean[kind])
            header = next(source)
            yield header
            for number, row in enumerate(source):
                if number in damage:
                    column, value = damage[number]
                    row[header.index(column)] = value
                yield row

        _write(out_dir / f"{kind}.csv", rows())
    return snapshot_in(out_dir)


def make_broken_links(
    clean: Snapshot, out_dir: Path, seed: int = 42
) -> tuple[Snapshot, dict[str, int]]:
    """Valid cells, but orphan payments and repeated keys; returns also {rule: rows} to expect."""
    expected = Counter()
    for kind in KINDS:
        random = _random(seed, kind)
        orphans = 0 if kind == "credit" else _count_rows(clean[kind]) // ORPHAN_SHARE + 1
        chosen = _choose_rows(clean[kind], DUPLICATES + orphans, random)
        repeated, orphaned = set(chosen[:DUPLICATES]), set(chosen[DUPLICATES:])
        expected["X001" if kind == "credit" else "X002"] = DUPLICATES
        expected["X003"] += orphans

        def rows(kind=kind, repeated=repeated, orphaned=orphaned) -> Iterator[list[str]]:
            source = _rows(clean[kind])
            header = next(source)
            yield header
            for number, row in enumerate(source):
                if number in orphaned:
                    row[header.index("loan_account_number")] = f"ORPHAN_{number}"
                yield row
                if number in repeated:
                    yield row

        _write(out_dir / f"{kind}.csv", rows())
    return snapshot_in(out_dir), dict(expected)


def _count_rows(path: Path) -> int:
    return sum(1 for _ in _rows(path)) - 1


def _choose_rows(path: Path, count: int, random: Random) -> list[int]:
    return random.sample(range(_count_rows(path)), count)


# ---- isolation ---------------------------------------------------------------------------
def make_isolation(clean: Snapshot, loan_type: str, out_dir: Path) -> dict[str, Snapshot]:
    """One snapshot per tenant: same keys, other amounts, so a mix-up is visible in the values.

    NEDEN a factor for ALL money columns: sums still fit together and no rule is broken.
    """
    contract = load_contract()
    for factor, tenant in enumerate(TENANTS, start=1):
        for kind in KINDS:
            money = {f.name for f in contract.fields_for(loan_type, kind) if f.type == "money"}

            def rows(kind=kind, money=money, factor=factor) -> Iterator[list[str]]:
                source = _rows(clean[kind])
                header = next(source)
                yield header
                for row in source:
                    yield [
                        f"{Decimal(value) * factor:f}" if name in money else value
                        for name, value in zip(header, row, strict=True)
                    ]

            _write(out_dir / tenant / f"{kind}.csv", rows())
    return {tenant: snapshot_in(out_dir / tenant) for tenant in TENANTS}


def snapshot_in(folder: Path) -> Snapshot:
    return {kind: folder / f"{kind}.csv" for kind in KINDS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("messy", "invalid", "isolation"), required=True)
    parser.add_argument("--loan-type", choices=LOAN_TYPES, default="RETAIL")
    parser.add_argument("--credit", type=Path, required=True)
    parser.add_argument("--payment", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    clean = {"credit": args.credit, "payment": args.payment}
    if args.mode == "messy":
        make_messy(clean, args.loan_type, args.out_dir, args.seed)
    elif args.mode == "isolation":
        make_isolation(clean, args.loan_type, args.out_dir)
    else:
        make_broken_cells(clean, args.out_dir / "cells", args.seed)
        _, expected = make_broken_links(clean, args.out_dir / "links", args.seed)
        print(json.dumps({"links": expected}))


if __name__ == "__main__":
    main()
