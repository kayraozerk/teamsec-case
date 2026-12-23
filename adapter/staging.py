"""Load one normalized CSV into a TEMP staging table (plan §4.4 steps D3-D4, K15)."""

from __future__ import annotations

from pathlib import Path

from django.db import connection
from psycopg import sql

from adapter.contract import Contract

COPY_BLOCK = 1024 * 1024  # 1 MiB: a 200 MiB file never sits in memory as a whole
# Contract type -> PostgreSQL type; the same types as the dw_fact_* columns (migration 0002).
PG_TYPES = {
    "id": "text",
    "text": "text",
    "enum": "text",
    "int": "integer",
    "money": "numeric(20,2)",
    "rate": "numeric(14,10)",
    "decimal": "numeric",
    "date": "date",
    "bool": "boolean",
}


def staging_columns(contract: Contract, loan_type: str, kind: str) -> dict[str, str]:
    """{warehouse column: PostgreSQL type}, in the order loan-normalizer writes them.

    NEDEN from the contract: Rust writes its header from the same fields.toml, so both sides
    change together. Names always go through sql.Identifier, never through string formatting.
    """
    return {f.column: PG_TYPES[f.type] for f in contract.fields_for(loan_type, kind)}


def column_list(columns) -> sql.Composed:
    return sql.SQL(", ").join(map(sql.Identifier, columns))


def load_staging(cur, table: sql.Identifier, columns: dict[str, str], path: Path) -> int:
    """CREATE TEMP TABLE, COPY the file into it, return the number of rows."""
    # source_row = data row number in the bank's file (header not counted). Only the validation
    # report needs it, so it exists in staging but not in the warehouse.
    columns = columns | {"source_row": "integer"}
    definitions = sql.SQL(", ").join(
        sql.SQL("{} {}").format(sql.Identifier(name), sql.SQL(pg_type))
        for name, pg_type in columns.items()
    )
    # NEDEN TEMP ... ON COMMIT DROP: private to this connection (parallel jobs cannot collide)
    # and PostgreSQL removes it on COMMIT and on ROLLBACK, so there is no cleanup code.
    # NEDEN no PRIMARY KEY: a duplicate must become an X001/X002 finding, not a COPY crash.
    cur.execute(sql.SQL("CREATE TEMP TABLE {} ({}) ON COMMIT DROP").format(table, definitions))

    # NEDEN COPY: one stream instead of one INSERT per row, much faster on millions of rows.
    # NEDEN HEADER MATCH: PostgreSQL compares the CSV header with the column list; swapped
    # columns fail loudly instead of loading a balance into an amount.
    copy_sql = sql.SQL("COPY {} ({}) FROM STDIN WITH (FORMAT csv, HEADER MATCH)")
    # NEDEN wrap_database_errors: Django does not wrap cursor.copy(); with it every database
    # problem reaches the caller as django.db.DatabaseError.
    with connection.wrap_database_errors, path.open("rb") as source:
        with cur.copy(copy_sql.format(table, column_list(columns))) as copy:
            while block := source.read(COPY_BLOCK):
                copy.write(block)
    rows = cur.rowcount
    # NEDEN ANALYZE: autovacuum never sees temp tables; without statistics the planner could
    # pick a very slow join for the checks.
    cur.execute(sql.SQL("ANALYZE {}").format(table))
    return rows
