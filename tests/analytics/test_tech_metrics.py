from django.utils import timezone
from freezegun import freeze_time

from itou.analytics import models, tech


@freeze_time("2024-12-03")
def test_collect_tech_metrics_return_all_codes(updown_respx_mock, github_respx_mock):
    now = timezone.now()
    assert tech.collect_analytics_data(before=now).keys() == {
        models.DatumCode.TECH_UPDOWN_UPTIME,
        models.DatumCode.TECH_UPDOWN_APDEX,
        models.DatumCode.TECH_GH_TOTAL_BUGS,
    }


@freeze_time("2024-12-03")
def test_collect_tech_metrics_with_data(updown_respx_mock, github_respx_mock):
    now = timezone.now()
    assert tech.collect_analytics_data(before=now) == {
        models.DatumCode.TECH_UPDOWN_UPTIME: 100,
        models.DatumCode.TECH_UPDOWN_APDEX: 9860,
        models.DatumCode.TECH_GH_TOTAL_BUGS: 2,
    }
