"""Background tasks of the universal search."""

from django.core.management import call_command
from huey.contrib.djhuey import db_task


@db_task()
def populate_search_demo():
    """Fill a review app with public services, employers and jobs: a quarter of an hour, too long for a request."""
    call_command("populate_search_demo", "services", "employers")
