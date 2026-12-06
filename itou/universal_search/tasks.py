"""Background tasks of the universal search."""

import logging
import re
import time
from collections import Counter

from django.core.cache import caches
from django.core.management import call_command
from huey.contrib.djhuey import db_task

from itou.insertion.models import Service, Structure


# Where the staff page reads how the filling goes: a review app shows no logs to those who use it
DEMO_STATUS_KEY = "universal-search-demo-status"
DEMO_REPORT_KEY = "universal-search-demo-report"
DEMO_LOCK_KEY = "universal-search-demo-lock"
STEPS = {"services": "les services", "employers": "les employeurs", "dump": "les services depuis le dump"}


class Report(logging.Handler):
    """What a step says while it runs: the summaries of its imports and its most frequent warnings."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.summaries, self.warnings = [], Counter()

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("SUMMARY"):
            self.summaries.append(message.removeprefix("SUMMARY ")[:300])
        elif record.levelno >= logging.WARNING:
            self.warnings[re.sub(r"=\S+", "=…", message)[:200]] += 1


def run_step(step, label, cache, report_lines):
    report, logger = Report(), logging.getLogger("itou")
    logger.addHandler(report)
    started = time.monotonic()
    try:
        call_command("populate_search_demo", step)
    finally:
        logger.removeHandler(report)
        minutes = round((time.monotonic() - started) / 60, 1)
        report_lines += [f"{label} : {minutes} min", *report.summaries]
        report_lines += [f"{count} × {message}" for message, count in report.warnings.most_common(5)]
        report_lines.append(
            f"structures : {Structure.include_inactive.count()}, services actifs : {Service.objects.count()}, "
            f"services en tout : {Service.include_inactive.count()}"
        )
        cache.set(DEMO_REPORT_KEY, report_lines, None)


@db_task()
def populate_search_demo(steps=tuple(STEPS)):
    """Fill a review app with public services, employers and jobs: a quarter of an hour, too long for a request."""
    cache = caches["failsafe"]
    lock = cache.lock(DEMO_LOCK_KEY, timeout=2 * 60 * 60)
    if not lock.acquire(blocking=False):
        # Why: a filling cut by a redeploy keeps the lock until it expires; the staff page can lift it
        cache.set(DEMO_STATUS_KEY, "Arrêté : un remplissage tient déjà le verrou", None)
        return
    report_lines = []
    try:
        for step in steps:
            cache.set(DEMO_STATUS_KEY, f"En cours : {STEPS[step]}", None)
            run_step(step, STEPS[step], cache, report_lines)
        cache.set(DEMO_STATUS_KEY, "Terminé", None)
    except Exception as error:  # Why: the only way the staff page learns why the filling stopped
        cache.set(DEMO_STATUS_KEY, f"Échec : {error!r}", None)
        raise
    finally:
        lock.release()
