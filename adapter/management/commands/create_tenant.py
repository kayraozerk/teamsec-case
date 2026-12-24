"""`manage.py create_tenant --tenant <TENANT_ID> --name "Bank Four"` — add a bank. Safe to repeat.

The new bank also needs a key in BANK_KEYS (.env); web, worker and bank read it when they start.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from adapter.models import DatasetState, Tenant
from adapter.tenancy import LOAN_TYPES


class Command(BaseCommand):
    help = "Create a tenant and its two dataset rows, which the worker then scans."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--name", required=True)

    @transaction.atomic
    def handle(self, *args, **opts):
        tenant, created = Tenant.objects.get_or_create(
            pk=opts["tenant"], defaults={"name": opts["name"]}
        )
        for loan_type in LOAN_TYPES:
            DatasetState.unscoped.get_or_create(tenant=tenant, loan_type=loan_type)
        self.stdout.write(f"tenant {tenant.pk} {'created' if created else 'already exists'}")
