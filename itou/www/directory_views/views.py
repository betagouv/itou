import itertools

from django.conf import settings
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.measure import D
from django.db import models
from django.shortcuts import render

from itou.common_apps.organizations.models import OrganizationKind
from itou.companies.models import Company, CompanyMembership
from itou.prescribers.models import PrescriberMembership
from itou.utils.auth import check_request
from itou.utils.pagination import pager
from itou.utils.readonly import readonly_view
from itou.www.directory_views.perms import can_access_directory


DIRECTORY_RADIUS_KM = 20


def directory_membership_qs(organization_kind, origin):
    within = (origin, D(km=DIRECTORY_RADIUS_KM))

    def membership_qs(base_queryset, org_fieldname):
        coords_lookup = {f"{org_fieldname}__coords__dwithin": within}
        return (
            base_queryset.filter(**coords_lookup)
            .exclude(user__directory_profile__is_opted_out=True)
            .annotate(org_directory_distance_km=Distance(f"{org_fieldname}__coords", origin) / 1_000)
            .annotate(org_kind=models.Value(organization_kind))
            .select_related("user", org_fieldname)
        )

    match organization_kind:
        case OrganizationKind.COMPANY:
            base_queryset = CompanyMembership.objects.filter(company__in=Company.objects.active())
        case OrganizationKind.PRESCRIBER_ORGANIZATION:
            base_queryset = PrescriberMembership.objects.all()
        case _:
            raise ValueError(organization_kind)

    return membership_qs(base_queryset, organization_kind)


@check_request(can_access_directory)
@readonly_view
def people_results(request, template_name="directory/people_results.html"):
    # Users from ~1,000 organizations have >5K memberships around them. Pulling
    # them all into Python to sort would be simpler, but takes about a second
    # of CPU time on my idle development machine, so it would take several
    # seconds on production.
    # Using a SQL query to identify memberships ids keeps this view cheap
    # enough (<300 ms).

    MEMBERSHIP_SORT_COLUMNS = [
        "user__last_name",
        "user__first_name",
        "user_id",
        "org_directory_distance_km",
        "org_kind",
        "pk",
    ]

    origin = request.current_organization.coords
    company_membership_qs = directory_membership_qs(OrganizationKind.COMPANY, origin).values_list(
        *MEMBERSHIP_SORT_COLUMNS, named=True
    )
    prescriber_membership_qs = directory_membership_qs(OrganizationKind.PRESCRIBER_ORGANIZATION, origin).values_list(
        *MEMBERSHIP_SORT_COLUMNS, named=True
    )
    memberships = company_membership_qs.union(prescriber_membership_qs).order_by(*MEMBERSHIP_SORT_COLUMNS)

    memberships_page = pager(memberships, request.GET.get("page"), items_per_page=settings.PAGE_SIZE_SMALL)

    # Hydrate page memberships.
    company_membership_ids = []
    prescriber_membership_ids = []
    page_index = {}
    for i, membership in enumerate(memberships_page):
        match membership.org_kind:
            case OrganizationKind.COMPANY:
                company_membership_ids.append(membership.pk)
            case OrganizationKind.PRESCRIBER_ORGANIZATION:
                prescriber_membership_ids.append(membership.pk)
            case _:
                raise ValueError(membership.org_kind)
        page_index[(membership.org_kind, membership.pk)] = i
    company_memberships = CompanyMembership.objects.filter(pk__in=company_membership_ids).select_related(
        "user", "company"
    )
    prescriber_memberships = PrescriberMembership.objects.filter(pk__in=prescriber_membership_ids).select_related(
        "user", "organization"
    )

    results = list(itertools.chain(company_memberships, prescriber_memberships))
    results.sort(key=lambda m: page_index[(m.get_organization().ORGANIZATION_KIND, m.pk)])

    memberships_page.object_list = results

    context = {
        "results": memberships_page,
        "matomo_custom_title": "Annuaire pro - Personnes",
    }
    return render(request, template_name, context)
