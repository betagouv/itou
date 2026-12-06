from itou.universal_search import index
from itou.utils.command import BaseCommand


PARTS = {
    "organizations": index.rebuild_organizations,
    "reference": index.rebuild_reference,
    "services": index.rebuild_mention_frequency,
    "suggestions": index.rebuild_suggestions,
}


class Command(BaseCommand):
    """Rebuild what the universal search reads from the database: run after the services import, and hourly."""

    ATOMIC_HANDLE = True

    def add_arguments(self, parser):
        parser.add_argument("parts", nargs="*", choices=PARTS, help="Every part when none is given")

    def handle(self, *, parts, **options):
        for name in parts or PARTS:
            self.logger.info("Rebuilding %s", name)
            PARTS[name]()
