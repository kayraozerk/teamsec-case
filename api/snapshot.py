"""One consistent view of the database for a read request that needs several queries."""

from contextlib import contextmanager

from django.db import connection, transaction


@contextmanager
def read_snapshot():
    """Every query inside the block sees the database as of the first one.

    NEDEN: PostgreSQL's default (READ COMMITTED) takes a new snapshot per statement. A
    publish that commits between `count` and the page query would give a count of the old
    version and rows of the new one. REPEATABLE READ keeps one snapshot until commit; a
    read-only transaction takes no row locks, so it never blocks the publish.

    NEDEN the `outermost` check: the level can only be set before a transaction's first
    query. Inside an outer transaction (pytest's default) it cannot be changed;
    test_one_response_reads_one_snapshot runs without one and proves the real path.
    """
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost:
            with connection.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield
