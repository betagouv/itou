from dateutil.relativedelta import relativedelta
from django.utils import timezone

from itou.insertion.models import ServiceSearch
from itou.utils.command import BaseCommand


class Command(BaseCommand):
    help = "Cleanup service searches older than one year."

    ATOMIC_HANDLE = False
    AUTO_TRIGGER_CONTEXT = False

    def handle(self, *args, **kwargs):
        count, _ = ServiceSearch.objects.filter(created_at__lt=timezone.now() - relativedelta(years=1)).delete()
        self.logger.info("Deleted %d old service searches", count)
