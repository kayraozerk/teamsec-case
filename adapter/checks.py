"""Cross-row and cross-file validation rules, as SQL on the staging tables (plan §3.5).

NEDEN here and not in Rust: these rules need every key of the file at once (duplicates,
orphans, sums per loan). Rust streams one row at a time with bounded memory; PostgreSQL
already has the whole snapshot in the staging tables.

NEDEN plain SELECT strings in one list: every rule reads as "return the rows that break me".
Adding a rule = one severity line in fields.toml + one Check(...) line below.

NEDEN every query touches only stg_loan / stg_installment / stg_plan: they hold exactly one
snapshot of one (tenant, loan type). A payment can therefore never be "saved" by a loan of an
older snapshot, another tenant or the other loan type (VA-04); no filter can be forgotten.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from psycopg import sql

from adapter.contract import Contract
from adapter.findings import Finding


@dataclass(frozen=True)
class Check:
    rule_id: str
    file: str
    query: str  # must return the columns: source_row, field, value
    needs_unique_loans: bool = False  # True: joins stg_loan by loan number, see run_checks()


# NEDEN one shared aggregate: X005, X006, X012, X013 and X016 all compare a loan with its
# whole plan; the biggest table is grouped once instead of five times.
CREATE_PLAN = """
CREATE TEMP TABLE stg_plan ON COMMIT DROP AS
SELECT loan_account_number,
       MIN(source_row)                    AS source_row,
       COUNT(*)                           AS plan_rows,
       COUNT(DISTINCT installment_number) AS distinct_numbers,
       MIN(installment_number)            AS first_number,
       MAX(installment_number)            AS last_number,
       MIN(scheduled_payment_date)        AS first_date,
       MAX(scheduled_payment_date)        AS last_date,
       SUM(principal_component)           AS principal_total
FROM stg_installment
GROUP BY loan_account_number
"""

CHECKS = (
    # X001: every row after the first one with the same loan number.
    Check(
        "X001",
        "credit",
        """
        SELECT source_row, 'loan_account_number' AS field, loan_account_number AS value
        FROM (SELECT source_row, loan_account_number,
                     ROW_NUMBER() OVER (PARTITION BY loan_account_number
                                        ORDER BY source_row) AS occurrence
              FROM stg_loan) numbered
        WHERE occurrence > 1
        """,
    ),
    # X002: the same idea for (loan, installment number).
    Check(
        "X002",
        "payment",
        """
        SELECT source_row, 'installment_number' AS field,
               loan_account_number || ' #' || installment_number AS value
        FROM (SELECT source_row, loan_account_number, installment_number,
                     ROW_NUMBER() OVER (PARTITION BY loan_account_number, installment_number
                                        ORDER BY source_row) AS occurrence
              FROM stg_installment) numbered
        WHERE occurrence > 1
        """,
    ),
    # X003: orphan payment = anti-join inside the snapshot.
    # NEDEN NOT EXISTS, not NOT IN: NOT IN returns no rows at all if the subquery has a NULL.
    Check(
        "X003",
        "payment",
        """
        SELECT i.source_row, 'loan_account_number' AS field, i.loan_account_number AS value
        FROM stg_installment i
        WHERE NOT EXISTS (SELECT 1 FROM stg_loan l
                          WHERE l.loan_account_number = i.loan_account_number)
        """,
    ),
    # X004: the opposite direction, a loan without any payment plan row.
    Check(
        "X004",
        "credit",
        """
        SELECT l.source_row, 'loan_account_number' AS field, l.loan_account_number AS value
        FROM stg_loan l
        WHERE NOT EXISTS (SELECT 1 FROM stg_plan p
                          WHERE p.loan_account_number = l.loan_account_number)
        """,
    ),
    # X005: numbers 1,2,4 -> the range 1..4 has 4 places but only 3 distinct numbers.
    Check(
        "X005",
        "payment",
        """
        SELECT source_row, 'installment_number' AS field,
               loan_account_number || ': ' || distinct_numbers || ' numbers in '
                   || first_number || '..' || last_number AS value
        FROM stg_plan
        WHERE last_number - first_number + 1 <> distinct_numbers
        """,
    ),
    # X006: NEDEN inner join (also X012, X013, X016): a loan without a plan is X004's finding
    # and must not be reported a second time here.
    Check(
        "X006",
        "credit",
        """
        SELECT l.source_row, 'total_installment_count' AS field,
               l.loan_account_number || ': ' || p.plan_rows || '!='
                   || l.total_installment_count AS value
        FROM stg_loan l JOIN stg_plan p USING (loan_account_number)
        WHERE p.plan_rows <> l.total_installment_count
        """,
        needs_unique_loans=True,
    ),
    Check(
        "X012",
        "credit",
        """
        SELECT l.source_row, 'first_payment_date' AS field,
               l.loan_account_number || ': ' || p.first_date || '!='
                   || l.first_payment_date AS value
        FROM stg_loan l JOIN stg_plan p USING (loan_account_number)
        WHERE p.first_date <> l.first_payment_date
        """,
        needs_unique_loans=True,
    ),
    Check(
        "X013",
        "credit",
        """
        SELECT l.source_row, 'final_maturity_date' AS field,
               l.loan_account_number || ': ' || p.last_date || '>'
                   || l.final_maturity_date AS value
        FROM stg_loan l JOIN stg_plan p USING (loan_account_number)
        WHERE p.last_date > l.final_maturity_date
        """,
        needs_unique_loans=True,
    ),
    Check(
        "X014",
        "payment",
        """
        SELECT i.source_row, 'scheduled_payment_date' AS field,
               i.loan_account_number || ' #' || i.installment_number || ': '
                   || i.scheduled_payment_date || '<' || l.loan_start_date AS value
        FROM stg_installment i JOIN stg_loan l USING (loan_account_number)
        WHERE i.scheduled_payment_date < l.loan_start_date
        """,
        needs_unique_loans=True,
    ),
    Check(
        "X016",
        "credit",
        """
        SELECT l.source_row, 'original_loan_amount' AS field,
               l.loan_account_number || ': ' || p.principal_total || '!='
                   || l.original_loan_amount AS value
        FROM stg_loan l JOIN stg_plan p USING (loan_account_number)
        WHERE ABS(p.principal_total - l.original_loan_amount) > {tolerance}
        """,
        needs_unique_loans=True,
    ),
)

# NEDEN COUNT(*) OVER (): it is computed before LIMIT, so one query returns both the full
# count and at most N sample rows, however many rows are broken (VA-07).
COUNT_AND_SAMPLES = """
SELECT source_row, field, value, COUNT(*) OVER () AS total
FROM ({query}) broken
ORDER BY source_row
LIMIT {limit}
"""


def run_checks(cursor, contract: Contract) -> list[Finding]:
    """Run every SQL rule on the staging tables; rules without a hit are left out."""
    cursor.execute(CREATE_PLAN)
    findings = []
    duplicate_loans = False  # known after X001, the first entry of CHECKS
    for check in CHECKS:
        # NEDEN skip: with two "L1" loans a payment of L1 has two possible parents, so these
        # answers would be meaningless. X014 would also build every pair: 100k copies of one
        # loan x 100k payments = 10 billion rows, and a data error would end as a timeout
        # (FAILED, retried) instead of REJECTED. Duplicate payments (X002) are harmless here:
        # each still joins at most one loan.
        if duplicate_loans and check.needs_unique_loans:
            continue
        # NEDEN severity and tolerance from fields.toml: changing a policy is a contract edit,
        # not a code edit (VA-06). No tolerance in the contract means an exact comparison.
        rule = contract.rules[check.rule_id]
        tolerance = sql.Literal(Decimal(rule.params.get("tolerance", "0")))
        # NEDEN at least 1: LIMIT 0 would also hide the count and an ERROR would go unseen.
        limit = sql.Literal(max(1, contract.meta["max_samples_per_rule"]))
        query = sql.SQL(check.query).format(tolerance=tolerance)
        cursor.execute(sql.SQL(COUNT_AND_SAMPLES).format(query=query, limit=limit))
        rows = cursor.fetchall()
        if rows:
            samples = [{"row": r, "field": f, "value": v} for r, f, v, _ in rows]
            findings.append(Finding(check.rule_id, rule.severity, check.file, rows[0][3], samples))
            duplicate_loans = duplicate_loans or check.rule_id == "X001"
    return findings
