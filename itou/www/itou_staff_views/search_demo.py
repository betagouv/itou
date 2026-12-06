"""Fill a review app with the public data the universal search reads, where nobody can run a command."""

from django.conf import settings
from django.contrib import messages
from django.core.cache import caches
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from itou.companies.enums import CompanySource
from itou.companies.models import Company, JobDescription
from itou.insertion.models import Service, Structure
from itou.universal_search.tasks import DEMO_LOCK_KEY, DEMO_REPORT_KEY, DEMO_STATUS_KEY, populate_search_demo
from itou.utils.auth import check_user
from itou.utils.enums import ItouEnvironment
from itou.utils.readonly import http_methods


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_user(lambda user: user.is_staff)
def search_demo(request):
    if settings.ITOU_ENVIRONMENT == ItouEnvironment.PROD:
        raise Http404
    if request.method == "POST" and request.POST.get("action") == "unlock":
        caches["failsafe"].delete(DEMO_LOCK_KEY)
        caches["failsafe"].set(DEMO_STATUS_KEY, "Verrou levé", None)
        return HttpResponseRedirect(reverse("itou_staff_views:search_demo"))
    if request.method == "POST":
        caches["failsafe"].set(DEMO_STATUS_KEY, "En file d’attente", None)
        action = request.POST.get("action")
        populate_search_demo((action,) if action in ("services", "dump") else ("services", "employers"))
        messages.success(request, "Remplissage lancé : comptez un quart d’heure.", extra_tags="toast")
        return HttpResponseRedirect(reverse("itou_staff_views:search_demo"))
    context = {
        "status": caches["failsafe"].get(DEMO_STATUS_KEY, "Jamais lancé"),
        "report": caches["failsafe"].get(DEMO_REPORT_KEY, []),
        "structures": Structure.include_inactive.count(),
        "inactive_services": Service.include_inactive.filter(is_active=False).count(),
        "has_api_token": bool(settings.API_DATA_INCLUSION_TOKEN),
        "services": Service.objects.count(),
        "employers": Company.objects.filter(source=CompanySource.STAFF_CREATED).count(),
        "jobs": JobDescription.objects.count(),
    }
    return render(request, "itou_staff_views/search_demo.html", context)
