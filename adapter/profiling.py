"""Field profiling: a METRIC REGISTRY plus SQL generation (plan §1.9 PR-01..05, §7.4, K32).

NEDEN a registry: a profile is "which metrics for which kind". Adding one (median, a
histogram, ...) is ONE new `Metric(...)` line in REGISTRY; the SQL builder, the result rows
and the tests iterate the registry. Metrics that have a dw_field_profile column (STORED) are
persisted; any other metric is still computed and returned by compute_profiles().

NEDEN SQL, not pandas: exact NUMERIC results, flat memory on 200 MiB snapshots. Column
names come only from the contract whitelist via sql.Identifier; table names arrive as
sql.Identifier too, so this runs on publish's TEMP staging tables (PR-05) and dw_fact_*.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from django.db import connection
from psycopg import sql
from psycopg.types.json import Jsonb

from adapter.contract import KINDS, Contract, load_contract


@dataclass(frozen=True)
class Metric:
    names: tuple[str, ...]  # result name(s); a mode query yields two
    expr: str  # SQL template over {c} (value expression), {t} (table), {w} (scope filter)
    per_column: bool = False  # True: own query (needs GROUP BY), expr is a full SELECT


# NEDEN 100.0 first: Postgres integer division would turn 1 - COUNT(c)/COUNT(*) into 0 or 1.
# NULLIF avoids division by zero on an empty table (K32).
NULL_PCT = "ROUND(100.0 * (COUNT(*) - COUNT({c})) / NULLIF(COUNT(*), 0), 4)"
COMMON = (
    Metric(("row_count",), "COUNT(*)"),
    Metric(("null_count",), "COUNT(*) - COUNT({c})"),
    Metric(("null_pct",), NULL_PCT),
)
# NEDEN alphabetical tie-break (value ASC): the same data always gives the same "most frequent".
MODE = Metric(
    ("most_frequent", "most_frequent_count"),
    "SELECT v, COUNT(*) FROM (SELECT ({c})::text AS v FROM {t} {w}) s WHERE v IS NOT NULL "
    "GROUP BY v ORDER BY 2 DESC, 1 ASC LIMIT 1",
    per_column=True,
)
# NEDEN STDDEV_POP over numeric: the snapshot is the whole population, not a sample (K32);
# the ::numeric cast keeps integer columns exact instead of double precision.
MIN, MAX = Metric(("min",), "MIN({c})::text"), Metric(("max",), "MAX({c})::text")
STDDEV = Metric(("stddev_pop",), "STDDEV_POP({c}::numeric)")
REGISTRY: dict[str, tuple[Metric, ...]] = {
    "numeric": COMMON + (MIN, MAX, Metric(("avg",), "AVG({c}::numeric)"), STDDEV),
    "categorical": COMMON + (Metric(("unique_count",), "COUNT(DISTINCT {c})"), MODE),
    "date": COMMON + (MIN, MAX),
    "id": COMMON + (Metric(("unique_count",), "COUNT(DISTINCT {c})"),),
}
# metric name -> dw_field_profile column
STORED = {
    "row_count": "row_count",
    "null_count": "null_count",
    "null_pct": "null_pct",
    "min": "min_value",
    "max": "max_value",
    "avg": "avg_value",
    "stddev_pop": "stddev_pop",
    "unique_count": "unique_count",
    "most_frequent": "most_frequent",
    "most_frequent_count": "most_frequent_count",
}
TEXT_TYPES = ("id", "text", "enum")
# NEDEN scale by contract type: money 2 (K32 examples), rates 10 (NUMERIC(14,10)), else 4.
SCALES = {"money": 2, "rate": 10}


@dataclass(frozen=True)
class ProfileRow:
    dataset: str  # credit | payment
    field: str
    kind: str
    metrics: dict


def _value_expr(f) -> sql.Composable:
    col = sql.Identifier(f.column)
    # NEDEN NULLIF(col, ''): typed columns cannot hold '', but a text column may; an empty
    # string is "missing" (K32). 0 and false stay values: only NULL / '' count as missing.
    return sql.SQL("NULLIF({}, '')").format(col) if f.type in TEXT_TYPES else col


EMPTY = sql.SQL("")


def _fill(template: str, c, t=EMPTY, w=EMPTY) -> sql.Composable:
    return sql.SQL(template).format(c=c, t=t, w=w)


def _profile_dataset(cur, dataset, fields, table, scope) -> list[ProfileRow]:
    where = sql.SQL("WHERE tenant_id = %s AND loan_type = %s") if scope else sql.SQL("")
    params = list(scope or ())
    exprs, slots = [], []  # slots: (field index, metric name) in SELECT order
    for i, f in enumerate(fields):
        for m in REGISTRY[f.profile]:
            if not m.per_column:
                exprs.append(_fill(m.expr, _value_expr(f)))
                slots.append((i, m.names[0]))
    # NEDEN one SELECT for all simple metrics of a dataset: a single table scan.
    query = sql.SQL("SELECT {} FROM {} {}").format(sql.SQL(", ").join(exprs), table, where)
    cur.execute(query, params)
    values = dict(zip(slots, cur.fetchone(), strict=True))
    out = []
    for i, f in enumerate(fields):
        metrics = {n: v for (j, n), v in values.items() if j == i}
        for m in REGISTRY[f.profile]:
            if m.per_column:  # one grouped query per categorical column
                cur.execute(_fill(m.expr, _value_expr(f), table, where), params)
                row = cur.fetchone() or (None, None)
                metrics.update(zip(m.names, row, strict=True))
        metrics["null_pct"] = metrics["null_pct"] or Decimal("0.0000")  # empty table
        out.append(ProfileRow(dataset, f.name, f.profile, metrics))
    return out


def compute_profiles(
    cursor, contract: Contract, loan_type, credit_table, payment_table, scope=None
) -> list[ProfileRow]:
    """Pure computation. `scope=(tenant_id, loan_type)` filters dw_fact_* tables; staging
    tables hold one slot, so no scope. Credit and payment never join (long plans would
    outweigh the others, K32)."""
    tables = {"credit": credit_table, "payment": payment_table}
    return [
        row
        for ds in KINDS
        for row in _profile_dataset(
            cursor, ds, contract.fields_for(loan_type, ds), tables[ds], scope
        )
    ]


def replace_profiles(cursor, tenant_id, loan_type, snapshot_version, rows) -> None:
    """DELETE + INSERT for one (tenant, loan_type). The caller owns the transaction, so the
    profile changes in the same commit as the data (PR-05, plan §4.4 step 14)."""
    cursor.execute(
        "DELETE FROM dw_field_profile WHERE tenant_id = %s AND loan_type = %s",
        [tenant_id, loan_type],
    )
    cols = list(STORED.values())
    insert = sql.SQL(
        "INSERT INTO dw_field_profile (tenant_id, loan_type, dataset, field, kind, {}, "
        "snapshot_version, computed_at, extra) VALUES ({})"
    ).format(
        sql.SQL(", ").join(map(sql.Identifier, cols)),
        sql.SQL(", ").join([sql.Placeholder()] * (len(cols) + 8)),
    )
    now = datetime.now(UTC)
    for r in rows:
        head = [tenant_id, loan_type, r.dataset, r.field, r.kind]
        # NEDEN extra: metrics without a dedicated column (e.g. a newly added median).
        extra = {k: None if v is None else str(v) for k, v in r.metrics.items() if k not in STORED}
        values = [*head, *map(r.metrics.get, STORED), snapshot_version, now, Jsonb(extra)]
        cursor.execute(insert, values)


def _quant(value, scale: int) -> str | None:
    # NEDEN HALF_UP + fixed-point: same rounding as scripts/profile_real_data.py, and never
    # an exponent like "0E-10" in the API.
    if value is None:
        return None
    return f"{Decimal(value).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP):f}"


def _present(kind: str, ftype: str, name: str, value):
    if value is None or name in ("unique_count", "most_frequent", "most_frequent_count"):
        return value
    if name in ("null_pct", "avg", "stddev_pop") or (kind == "numeric" and ftype in SCALES):
        return _quant(value, 4 if name == "null_pct" else SCALES.get(ftype, 4))
    return value  # dates are ISO text already; int / decimal min and max stay as written


def read_profiles(tenant_id, loan_type, contract: Contract | None = None) -> dict:
    """Build the §7.4 JSON from the precomputed table (API-03). Decimals are strings."""
    contract, columns = contract or load_contract(), list(STORED.values())
    with connection.cursor() as cur:
        cur.execute(
            sql.SQL(
                "SELECT dataset, field, kind, {}, snapshot_version, computed_at, extra "
                "FROM dw_field_profile WHERE tenant_id = %s AND loan_type = %s "
                "ORDER BY dataset, field"
            ).format(sql.SQL(", ").join(map(sql.Identifier, columns))),
            [tenant_id, loan_type],
        )
        found = cur.fetchall()
    out = dict(tenant_id=tenant_id, loan_type=loan_type, snapshot_version=None)
    out |= dict(computed_at=None, datasets={})
    for dataset, field, kind, *rest in found:
        extra = json.loads(rest[-1]) if isinstance(rest[-1], str) else rest[-1]  # Django: text
        data = dict(zip(STORED, rest[: len(columns)], strict=True)) | extra
        out["snapshot_version"], computed = rest[-3], rest[-2]
        out["computed_at"] = computed.isoformat()
        ds = out["datasets"].setdefault(dataset, {"row_count": 0, "fields": {}})
        ds["row_count"] = data["row_count"]
        ftype = next(f.type for f in contract.fields_for(loan_type, dataset) if f.name == field)
        shown = {"kind": kind}
        for m in REGISTRY[kind]:
            for n in m.names:
                if n not in ("row_count", "null_count"):
                    shown[n] = _present(
                        kind, ftype, n, data.get(n)
                    )  # new metric: None until reprofile
        ds["fields"][field] = shown
    return out
