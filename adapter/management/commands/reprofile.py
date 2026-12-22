"""`manage.py reprofile --tenant T --loan-type L` — recompute a slot's profile from dw_fact_*.

NEDEN: the normal path profiles the staging tables inside the publish transaction; this
command repairs or backfills a profile (e.g. after a registry change) without a new sync.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from psycopg import sql

from adapter.contract import LOAN_TYPES, load_contract
from adapter.models import DatasetState, Tenant
from adapter.profiling import compute_profiles, replace_profiles


class Command(BaseCommand):
    help = "Recompute dw_field_profile for one (tenant, loan type) from the warehouse tables."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--loan-type", required=True, choices=LOAN_TYPES)

    def handle(self, *args, **opts):
        tenant, loan_type = opts["tenant"], opts["loan_type"]
        if not Tenant.objects.filter(pk=tenant).exists():
            raise CommandError(f"Unknown tenant {tenant!r}")
        with transaction.atomic(), connection.cursor() as cur:
            # NEDEN FOR UPDATE: publish locks the same dataset_state row (plan §4.4 step 8), so
            # a concurrent publish cannot commit while we read the facts; profile and
            # version always describe the same snapshot.
            state = (
                DatasetState.unscoped.select_for_update()
                .filter(tenant_id=tenant, loan_type=loan_type)
                .first()
            )
            version = state.active_version if state else None
            if version is None:
                raise CommandError(f"{tenant}/{loan_type} has no active snapshot to profile")
            rows = compute_profiles(
                cur,
                load_contract(),
                loan_type,
                sql.Identifier("dw_fact_loan"),
                sql.Identifier("dw_fact_installment"),
                scope=(tenant, loan_type),
            )
            replace_profiles(cur, tenant, loan_type, version, rows)
        self.stdout.write(f"Profiled {len(rows)} fields for {tenant}/{loan_type} (v{version})")
