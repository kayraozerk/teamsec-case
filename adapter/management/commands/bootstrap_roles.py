"""Create/refresh the runtime database role `app_rw` (plan §5.1 L6). Safe to run repeatedly.

Run it as the migration owner (POSTGRES_USER, e.g. app_owner) AFTER `migrate`, because the
grants cover the tables that exist at that moment. Tables created by later migrations are
covered by ALTER DEFAULT PRIVILEGES.

NEDEN app_rw is a separate role: if the app connected as the table owner (or a superuser),
row level security (P1) would be silently bypassed. app_rw owns nothing and cannot bypass it.
"""

import os

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

ROLE = "app_rw"


class Command(BaseCommand):
    help = "Create the app_rw runtime role and grant it DML rights (idempotent)."

    def handle(self, *args, **options):
        password = os.environ.get("APP_RW_PASSWORD", "")
        if not password:
            raise CommandError("APP_RW_PASSWORD must be set (see .env.example)")

        with connection.cursor() as cur:
            # NEDEN IF NOT EXISTS via pg_roles: CREATE ROLE has no IF NOT EXISTS clause.
            # Attributes are spelled out even though they are the defaults, so a reader sees
            # what the role may NOT do.
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [ROLE])
            if cur.fetchone() is None:
                cur.execute(
                    f"CREATE ROLE {ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                )
            # NEDEN format('%L'): ALTER ROLE ... PASSWORD cannot take a bind parameter, so
            # the server quotes the literal for us. Re-run = password rotation.
            cur.execute(f"SELECT format('ALTER ROLE {ROLE} PASSWORD %%L', %s::text)", [password])
            cur.execute(cur.fetchone()[0])

            cur.execute("SELECT current_database(), current_user")
            database, owner = cur.fetchone()
            cur.execute(f'GRANT CONNECT, TEMPORARY ON DATABASE "{database}" TO {ROLE}')
            cur.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
            # NEDEN TEMPORARY: staging uses CREATE TEMP TABLE ... ON COMMIT DROP (plan §4.4).
            cur.execute(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {ROLE}"
            )
            cur.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {ROLE}")
            # NEDEN: the only maintenance app_rw may do is refresh fact statistics after a
            # publish, through the owner's SECURITY DEFINER function (migration 0004).
            cur.execute(f"GRANT EXECUTE ON FUNCTION dw_analyze_facts() TO {ROLE}")
            # NEDEN FOR ROLE current_user: default privileges only apply to objects created
            # by the role named here, and the owner is who runs future migrations.
            cur.execute(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA public "
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {ROLE}"
            )
            cur.execute(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA public "
                f"GRANT USAGE, SELECT ON SEQUENCES TO {ROLE}"
            )
        self.stdout.write(self.style.SUCCESS(f"role {ROLE} ready on database {database}"))
