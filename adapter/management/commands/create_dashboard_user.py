"""`manage.py create_dashboard_user --tenant <TENANT_ID> --username ayse`: prints the password.

NEDEN a random password that we print, and no --password option: a password typed on the command
line stays in the shell history and is visible in `ps`.
"""

import secrets

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from adapter.models import Tenant, UserTenant


class Command(BaseCommand):
    help = "Create a dashboard user for one bank and print the random password (only once)."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--username", required=True)
        parser.add_argument(
            "--reset-password", action="store_true", help="new password if the user exists"
        )

    @transaction.atomic
    def handle(self, *args, **opts):
        username, password = opts["username"], secrets.token_urlsafe(12)
        tenant = Tenant.objects.filter(pk=opts["tenant"]).first()
        if tenant is None:
            raise CommandError(f"Unknown tenant {opts['tenant']!r}")
        user = User.objects.filter(username=username).first()
        if user is None:
            user = User(username=username)
        elif not opts["reset_password"]:
            raise CommandError(f"User {username!r} already exists (see --reset-password)")
        elif not UserTenant.objects.filter(user=user, tenant=tenant).exists():
            # NEDEN: a password reset must never move a person to another bank's data.
            raise CommandError(f"User {username!r} does not belong to {tenant.pk}")
        user.set_password(password)
        try:
            user.full_clean()  # NEDEN: save() alone accepts any text as a user name
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        user.save()
        UserTenant.objects.get_or_create(user=user, tenant=tenant)
        self.stdout.write(password)
        self.stderr.write("Store it now: only its hash is kept, it cannot be shown again.")
