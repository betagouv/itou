"""Background tasks of the universal search."""

from django.core.cache import caches
from django.core.management import call_command
from huey.contrib.djhuey import db_task


# Where the staff page reads how the filling goes: a review app shows no logs to those who use it
DEMO_STATUS_KEY = "universal-search-demo-status"
DEMO_LOCK_KEY = "universal-search-demo-lock"
STEPS = {"services": "les services", "employers": "les employeurs"}


@db_task()
def populate_search_demo():
    """Fill a review app with public services, employers and jobs: a quarter of an hour, too long for a request."""
    cache = caches["failsafe"]
    lock = cache.lock(DEMO_LOCK_KEY, timeout=2 * 60 * 60)
    if not lock.acquire(blocking=False):
        # Why: a filling cut by a redeploy keeps the lock until it expires; the staff page can lift it
        cache.set(DEMO_STATUS_KEY, "Arrêté : un remplissage tient déjà le verrou", None)
        return
    try:
        for step, label in STEPS.items():
            cache.set(DEMO_STATUS_KEY, f"En cours : {label}", None)
            call_command("populate_search_demo", step)
        cache.set(DEMO_STATUS_KEY, "Terminé", None)
    except Exception as error:  # Why: the only way the staff page learns why the filling stopped
        cache.set(DEMO_STATUS_KEY, f"Échec : {error!r}", None)
        raise
    finally:
        lock.release()
