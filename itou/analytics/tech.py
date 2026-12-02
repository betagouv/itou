from dateutil.relativedelta import relativedelta

from itou.analytics import models
from itou.utils.apis.github import GithubApiClient
from itou.utils.apis.updown import UpdownApiClient


def collect_analytics_data(before):
    start = (before - relativedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = before.replace(hour=0, minute=0, second=0, microsecond=0)
    # uptime is already multiplied by 100 by Updown.
    updown_metrics = UpdownApiClient().get_metrics(start=start, end=end)
    github_metrics = GithubApiClient().get_metrics(start=start)
    data = {
        models.DatumCode.TECH_UPDOWN_UPTIME: round(updown_metrics["uptime"]),
        models.DatumCode.TECH_GH_TOTAL_BUGS: github_metrics["total_pr_bugs"],
    }
    if updown_metrics.get("apdex"):
        data[models.DatumCode.TECH_UPDOWN_APDEX] = round(updown_metrics["apdex"] * 10000)

    return data
