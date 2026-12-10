from dateutil.relativedelta import relativedelta
from django.core.management import call_command
from django.utils import timezone
from freezegun import freeze_time

from itou.insertion.models import ServiceSearch
from tests.insertion.factories import ServiceSearchFactory


def test_cleanup_service_searches():
    with freeze_time(timezone.now() - relativedelta(years=1, days=1)):
        ServiceSearchFactory()
    with freeze_time(timezone.now() - relativedelta(years=1) + relativedelta(days=1)):
        kept = ServiceSearchFactory()

    call_command("cleanup_service_searches")

    assert list(ServiceSearch.objects.all()) == [kept]
