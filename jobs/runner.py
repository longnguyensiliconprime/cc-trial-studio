"""Background jobs: plain functions taking the app's current time and returning how much work they did."""

import logging

from core import clock

log = logging.getLogger(__name__)

# Filled in as features land; each entry is a callable(now) -> int.
JOBS: list = []


def run_due_jobs() -> int:
    """Run every job once at the app's current time; return how many jobs did work."""
    now = clock.now()
    ran = 0
    for job in JOBS:
        try:
            if job(now):
                ran += 1
        except Exception:  # noqa: BLE001
            log.exception("job %s failed", job.__name__)
    return ran
