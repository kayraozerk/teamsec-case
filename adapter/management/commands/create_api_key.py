"""`manage.py create_api_key --tenant <TENANT_ID> --name demo` — prints the key exactly once."""

from django.core.management.base import BaseCommand, CommandError

from adapter.keys import generate_api_key
from adapter.models import Tenant


class Command(BaseCommand):
    help = "Create an API key for a tenant and print it (it cannot be shown again)."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--name", required=True)

    def handle(self, *args, **opts):
        tenant = Tenant.objects.filter(pk=opts["tenant"]).first()
        if tenant is None:
            raise CommandError(f"Unknown tenant {opts['tenant']!r}")
        key = generate_api_key(tenant, opts["name"])
        self.stdout.write(key)
        self.stderr.write("Store it now: only its hash is kept, it cannot be shown again.")
