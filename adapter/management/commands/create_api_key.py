"""`manage.py create_api_key --tenant <TENANT_ID> --name demo` — prints the key exactly once."""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from adapter.keys import generate_api_key
from adapter.models import ApiKey, Tenant


class Command(BaseCommand):
    help = "Create an API key for a tenant and print it (it cannot be shown again)."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument(
            "--replace", action="store_true", help="revoke the tenant's older keys of this name"
        )

    def handle(self, *args, **opts):
        tenant = Tenant.objects.filter(pk=opts["tenant"]).first()
        if tenant is None:
            raise CommandError(f"Unknown tenant {opts['tenant']!r}")
        if opts["replace"]:
            old = ApiKey.objects.filter(tenant=tenant, name=opts["name"], revoked_at=None)
            old.update(revoked_at=timezone.now())
        key = generate_api_key(tenant, opts["name"])
        self.stdout.write(key)
        self.stderr.write("Store it now: only its hash is kept, it cannot be shown again.")
