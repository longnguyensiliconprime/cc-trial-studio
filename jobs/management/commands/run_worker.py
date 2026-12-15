import logging
import signal
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from jobs.runner import run_due_jobs

log = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run background jobs in a loop (default every 30 seconds)."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=30.0)
        parser.add_argument("--once", action="store_true", help="Run one tick and exit.")

    def handle(self, *args, interval, once, **opts):
        stop = False

        def on_signal(signum, frame):
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        log.info("worker started, interval=%ss", interval)
        while not stop:
            close_old_connections()
            try:
                ran = run_due_jobs()
                if ran:
                    log.info("tick: %s job(s) did work", ran)
            except Exception:  # noqa: BLE001 - keep the loop alive (e.g. DB restarting)
                log.exception("tick failed")
            if once:
                break
            deadline = time.monotonic() + interval
            while not stop and time.monotonic() < deadline:
                time.sleep(0.5)
        log.info("worker stopped")
