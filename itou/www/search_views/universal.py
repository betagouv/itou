"""The universal search: one box on both home pages, one results page, suggestions while typing."""

from django.contrib.auth.decorators import login_not_required
from django.contrib.gis.measure import D
from django.db.models import Exists, OuterRef, Prefetch
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode

from itou.cities.models import City
from itou.companies.models import Company, JobDescription
from itou.insertion.models import GenericReferenceItem, Service
from itou.insertion.utils import get_orient_for_job_seeker_context
from itou.prescribers.models import PrescriberOrganization
from itou.search.models import MAX_SAVED_SEARCHES_COUNT, SavedSearch
from itou.universal_search.api import search
from itou.universal_search.decide import leading_group
from itou.universal_search.models import Suggestion
from itou.universal_search.rules import LABELS
from itou.universal_search.sources import DatabaseSources
from itou.universal_search.state import Profile
from itou.universal_search.store import RedisStore
from itou.universal_search.suggest import suggest, suggest_places
from itou.users.models import User
from itou.utils.perms.utils import can_view_personal_information
from itou.utils.readonly import readonly_view
from itou.utils.throttling import FailSafeAnonSuggestionsThrottle, FailSafeUserSuggestionsThrottle
from itou.www.apply.views.submit_views import _get_job_seeker_to_apply_for as get_job_seeker_to_apply_for
from itou.www.search_views.forms import NewSavedSearchForm, UniversalFiltersForm


SOURCES = DatabaseSources()
# The kinds whose tab a page can open on: the former results pages, one per kind
FOCUSABLE = ("employers", "job_descriptions", "prescribers", "services")
CARRIED = ("job_seeker_public_id", "city", "place", "where", "distance", "reception")
CARRIED_LISTS = ("kinds", "domains", "criteria", "publics", "categories", "service_kinds")
# The kinds of results the filters of the page narrow
FILTERED = ("employers", "job_descriptions", "services")
SOURCES_WITHOUT_JOB_SEEKERS = DatabaseSources(job_seekers=False)
STORE = RedisStore()
GROUP_LABELS = {
    "job_seekers": "Vos candidats",
    "organizations": "Structures",
    "places": "Lieux",
    "searches": "Rechercher",
}
ICONS = {
    "services": "ri-hand-heart-line",
    "employers": "ri-community-line",
    "job_descriptions": "ri-briefcase-4-line",
    "prescribers": "ri-user-heart-line",
    "job_seekers": "ri-user-line",
}
SUGGESTION_ICONS = {"place": "ri-map-pin-2-line", "place_search": "ri-search-line", "type": "ri-building-line"}
# Why: a place typed alone opens a selector; each button searches that kind of result around the place
SELECTOR_WORDS = {
    "services": "aide",
    "employers": "structure d insertion",
    "job_descriptions": "emploi",
    "prescribers": "accompagnement",
}


def profile_of(request):
    """Who searches: a professional of their current organisation, a job seeker at home, or an anonymous visitor."""
    user = request.user
    if not user.is_authenticated:
        return Profile()
    organization = getattr(request, "current_organization", None)
    if organization and (request.from_prescriber or request.from_employer):
        prefix = "presc" if request.from_prescriber else "siae"
        return Profile("professional", organization_id=f"{prefix}:{organization.pk}")
    if user.is_job_seeker:
        return Profile("job_seeker", home_commune=user.insee_city.code_insee if user.insee_city else None)
    return Profile("signed_in")


def sources_of(request):
    """Job seekers are found by their name only by those who may see their personal information."""
    return SOURCES if request.from_authorized_prescriber or request.from_employer else SOURCES_WITHOUT_JOB_SEEKERS


def place_of(request, job_seeker):
    """The place picked in its own field, the town of a former page, or the town of the job seeker one applies or
    orients for: its id, label and name, as the suggestions give them."""
    if "place" in request.GET or "where" in request.GET:
        entity_id = request.GET.get("place")
    elif slug := request.GET.get("city"):
        entity_id = City.objects.filter(slug=slug).values_list("code_insee", flat=True).first()
    else:
        entity_id = job_seeker.insee_city.code_insee if job_seeker and job_seeker.insee_city else None
    row = entity_id and Suggestion.objects.filter(id=entity_id, kind="place").values_list("label", "target").first()
    return {"id": entity_id, "label": row[0], "name": row[1]["q"]} if row else None


def suggestion_link(item, carried=None):
    """Where a suggestion leads, and whether straight to a result (a job seeker, a structure) rather than a search."""
    family, _, pk = item["id"].partition(":")
    if item["kind"] == "job_seeker":
        return reverse("job_seekers_views:details", kwargs={"public_id": item["id"]}), True
    if item["kind"] == "organization" and family == "siae":
        return reverse("companies_views:card", kwargs={"company_pk": pk}), True
    if item["kind"] == "organization" and family == "presc":
        return reverse("prescribers_views:card", kwargs={"org_id": pk}), True
    return results_url(item["target"]["q"], item["target"].get("tab"), carried), False


def results_url(q, tab=None, carried=None):
    """A results page; `carried` keeps the place, the filters and the job seeker applied for."""
    params = {"q": q} | ({"tab": tab} if tab and tab != "all" else {}) | (carried or {})
    return reverse("search:results") + "?" + urlencode(params, doseq=True)


def carried_params(request):
    """What a search keeps from page to page: its town, its filters, the job seeker applied for."""
    keep = {key: request.GET.get(key) for key in CARRIED} | {key: request.GET.getlist(key) for key in CARRIED_LISTS}
    return {key: value for key, value in keep.items() if value}


def by_key(objects, key):
    return {key(o): o for o in objects}


def with_distance(results, as_measure=False):
    """The objects in the order of the results, each with its distance to the place searched, in km."""
    shown = []
    for result, obj in results:
        if obj is not None:
            distance = result.get("distance")
            obj.distance = D(km=distance) if as_measure and distance is not None else distance
            shown.append(obj)
    return shown


def hydrate(section):
    """The results of a section as the objects La plateforme's cards display."""
    results, vertical = section["results"], section["vertical"]
    if vertical == "employers":
        pks = [int(r["id"].split(":")[1]) for r in results]
        companies = by_key(
            Company.objects.filter(pk__in=pks)
            .prefetch_related(
                Prefetch(
                    "job_description_through",
                    queryset=JobDescription.objects.filter(is_active=True).select_related("appellation", "location"),
                    to_attr="active_job_descriptions",
                )
            )
            .with_has_active_members(),
            lambda c: c.pk,
        )
        return with_distance([(r, companies.get(pk)) for r, pk in zip(results, pks, strict=True)])
    if vertical == "job_descriptions":
        jobs = by_key(
            JobDescription.objects.filter(pk__in=[int(r["id"]) for r in results])
            .with_annotation_is_unpopular()
            .select_related("company", "appellation", "location"),
            lambda j: str(j.pk),
        )
        return with_distance([(r, jobs.get(r["id"])) for r in results])
    if vertical == "prescribers":
        pks = [int(r["id"].split(":")[1]) for r in results]
        orgs = by_key(PrescriberOrganization.objects.filter(pk__in=pks), lambda o: o.pk)
        # Why: the prescriber card reads a measure (`distance.km`), as the prescribers search annotates it
        return with_distance([(r, orgs.get(pk)) for r, pk in zip(results, pks, strict=True)], as_measure=True)
    if vertical == "services":
        services = by_key(
            Service.objects.filter(uid__in=[r["id"] for r in results])
            # Why: the service card reads where a service is met, as the services search annotates it
            .annotate(
                is_in_person=Exists(
                    Service.receptions.through.objects.filter(
                        service=OuterRef("pk"),
                        genericreferenceitem_id__in=GenericReferenceItem.in_person_reception_ids(),
                    )
                ),
                is_remote=Exists(
                    Service.receptions.through.objects.filter(
                        service=OuterRef("pk"), genericreferenceitem_id__in=GenericReferenceItem.remote_reception_ids()
                    )
                ),
            )
            .select_related("structure", "source", "fee")
            .prefetch_related("receptions", "mobilizations"),
            lambda s: s.uid,
        )
        for result in results:
            if service := services.get(result["id"]):
                service.followed_remotely = result.get("remote", False)
        return with_distance([(r, services.get(r["id"])) for r in results])
    people = by_key(User.objects.filter(public_id__in=[r["id"] for r in results]), lambda u: str(u.public_id))
    return [people[r["id"]] for r in results if r["id"] in people]


def with_blocks(section):
    """A section in its blocks: around a place, the services met there come before those followed remotely."""
    remote = [o for o in section["objects"] if getattr(o, "followed_remotely", False)]
    return section | {"near": [o for o in section["objects"] if o not in remote], "remote": remote}


def saved_searches_context(request, query):
    """The user's saved searches, and the form to save this one (its text, lock and filters)."""
    if not request.user.is_authenticated:
        return {"saved_searches": [], "display_save_button": False, "disable_save_button": False,
                "new_saved_search_form": None}  # fmt: skip
    saved_searches = SavedSearch.add_city_name_attr(request.user.saved_searches.all())
    form = NewSavedSearchForm(user=request.user, initial={"name": query, "query_params": request.GET.urlencode()})
    return {
        "saved_searches": saved_searches,
        "display_save_button": bool(query),
        "disable_save_button": len(saved_searches) >= MAX_SAVED_SEARCHES_COUNT,
        "new_saved_search_form": form,
    }


@login_not_required
@readonly_view
def results(request):
    """One page for every search: the sections in the order the engine decided, each with La plateforme's cards.
    The former pages of each kind lead here on their kind's tab; `only`, their former lock, opens that tab too."""
    typed, carried = request.GET.get("q", "").strip(), carried_params(request)
    tab = request.GET.get("tab") or request.GET.get("only") or "all"
    focus = tab if tab in FOCUSABLE else None
    filters = UniversalFiltersForm(data=request.GET)
    # Why: services orient a job seeker towards a service; the other kinds apply for a job seeker
    orientation = get_orient_for_job_seeker_context(request) if focus == "services" else {}
    job_seeker = orientation.get("job_seeker")
    exit_url = orientation.get("exit_url", reverse("home:hp"))
    if focus != "services" and request.user.is_authenticated and (request.from_employer or request.from_prescriber):
        job_seeker = get_job_seeker_to_apply_for(request)
        exit_url = reverse("job_seekers_views:list" if request.from_prescriber else "apply:list_prescriptions")
    filtered = tab if tab in FILTERED else None
    place, where = place_of(request, job_seeker), request.GET.get("where", "").strip()
    # Why: a place typed in its field but not picked in its list is read as a place written in the input
    query = " ".join(text for text in (typed, place["name"] if place else where) if text)
    detail_query = {"back_url": request.get_full_path()} | (
        {"job_seeker_public_id": str(job_seeker.public_id)} if job_seeker else {}
    )
    context = orientation | {
        "r": None,
        "ask_place": False,
        # Why: where a place can be told apart from the rest (a job seeker's town, a town picked), it has its own field
        "with_place": bool(job_seeker or place or where or "place" in request.GET),
        "typed": typed,
        "place": place,
        "where": place["label"] if place else where,
        "exit_url": exit_url,
        "query": query,
        "tab": tab,
        "all_url": results_url(typed, carried=carried),
        "job_seeker": job_seeker,
        "can_view_personal_information": job_seeker and can_view_personal_information(request, job_seeker),
        "detail_query_string": urlencode(detail_query),
        "orientation": bool(orientation),
        "matomo_custom_title": "Recherche universelle",
        **saved_searches_context(request, query),
        # Why: the filters of a kind, offered on its tab
        "filters_form": filters if filtered else None,
        "filtered": filtered,
        "clear_filters_url": results_url(
            typed, tab, {k: v for k, v in carried.items() if k in ("job_seeker_public_id", "city", "place", "where")}
        ),
    }
    if query:
        r = search(
            query, profile_of(request), sources_of(request), store=STORE, parallel=False, focus=focus,
            place=place and place["id"],
            filters=filters.cleaned_data if filters.is_valid() else None,
        )  # fmt: skip
        sections = [with_blocks(s | {"objects": hydrate(s), "url": results_url(typed, s["vertical"], carried),
                                     "icon": ICONS[s["vertical"]]}) for s in r["sections"]]  # fmt: skip
        for section in sections:
            if section["vertical"] == "job_seekers":
                for job_seeker in section["objects"]:
                    job_seeker.can_view_personal_information = can_view_personal_information(request, job_seeker)
        group = leading_group(r["sections"]) if tab == "all" else []
        context |= {
            "r": r,
            "ask_place": r["outcome"] == "ask_city",
            "with_place": context["with_place"] or r["outcome"] == "ask_city",
            "sections": sections,
            "leading": [s for s in sections if s["vertical"] in group],
            "others": [s for s in sections if s["vertical"] not in group],
            "selector": [
                {
                    "label": LABELS[key],
                    "icon": ICONS[key],
                    "count": (r["facets"] or {}).get(key),
                    "url": results_url(f"{SELECTOR_WORDS[key]} {typed}", carried=carried),
                }
                for key in ("services", "employers", "job_descriptions", "prescribers")
            ],  # fmt: skip
            "empty": r["outcome"] == "results" and not any(s["results"] for s in r["sections"]),
            "tab_empty": tab != "all"
            and not any(s["vertical"] == tab and (s["results"] or s.get("missing_place")) for s in r["sections"]),
        }
    template = "search/universal/includes/results.html" if request.htmx else "search/universal/results.html"
    return render(request, template, context)


def link(item, icons, carried):
    """A search starts with a magnifier; a result keeps the icon of its kind and ends with an arrow."""
    url, opens_result = suggestion_link(item, carried)
    icon = (icons.get(item["kind"]) or icons.get(item["vertical"])) if opens_result else "ri-search-line"
    return item | {"url": url, "opens_result": opens_result, "icon": icon or "ri-search-line"}


@login_not_required
@readonly_view
def suggestions(request):
    """What the input may be the start of: people, organisations, places, searches; and quick actions.
    The searches keep the place picked beside the box and the job seeker applied for."""
    query, carried = request.GET.get("q", "").strip(), carried_params(request)
    found = suggest(query, profile_of(request), sources_of(request)) if len(query) >= 3 else {}
    icons = ICONS | SUGGESTION_ICONS
    groups = [
        {
            "label": GROUP_LABELS[group["group"]],
            "key": group["group"],
            "items": [link(item, icons, carried) for item in group["items"]],
        }
        for group in found.get("groups", [])
    ]
    context = {
        "query": query,
        "groups": groups,
        "actions": found.get("actions", []),
        "all_url": results_url(query, carried=carried),
    }
    return render(request, "search/universal/includes/suggestions.html", context)


@login_not_required
@readonly_view
def place_suggestions(request):
    """The places the field of the place may be the start of."""
    places = suggest_places(request.GET.get("where", ""), SOURCES)
    return render(request, "search/universal/includes/place_suggestions.html", {"places": places})


suggestions.throttle_classes = place_suggestions.throttle_classes = (
    FailSafeUserSuggestionsThrottle,
    FailSafeAnonSuggestionsThrottle,
)


def to_results(request, kind, keyword=""):
    """A former results page leads here on its kind's tab, with its keyword, its town and its filters."""
    params = ({"q": keyword} if keyword else {}) | carried_params(request) | {"tab": kind}
    return HttpResponseRedirect(reverse("search:results") + "?" + urlencode(params, doseq=True))


@login_not_required
def employers_results(request):
    return to_results(request, "employers")


@login_not_required
def job_descriptions_results(request):
    return to_results(request, "job_descriptions")


@login_not_required
def prescribers_results(request):
    return to_results(request, "prescribers")


@login_not_required
def services_results(request):
    return to_results(request, "services", request.GET.get("keyword", "").strip())
