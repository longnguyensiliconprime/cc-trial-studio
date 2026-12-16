"""Background jobs: plain functions taking the app's current time and returning how much work they did."""

import logging

from core import clock
from jobs.tasks import (
    auto_mark_attended,
    close_started_waitlists,
    expire_checkouts,
    expire_waitlist_offers,
    extend_series,
    send_reminders,
)

log = logging.getLogger(__name__)

# Each job is a callable(now) -> int (items handled); all run on every tick.
JOBS = [expire_checkouts, send_reminders, expire_waitlist_offers, close_started_waitlists, auto_mark_attended,
        extend_series]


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
