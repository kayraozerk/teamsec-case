"""Worker entrypoint (placeholder until WP10).

WP01 only needs the process to exist so docker-compose has all five services. The real loop
(reaper, SKIP LOCKED queue, manifest polling) arrives in WP10.
"""

import time

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Poll the bank for new snapshots and process queued sync jobs."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=int, default=30)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, interval: int, once: bool, **options):
        self.stdout.write("sync_worker: placeholder (pipeline lands in WP10)")
        while not once:
            time.sleep(interval)
