"""The tiles above the job seekers' list, within the "Prochaines étapes" experiment.

Four groups of the job seekers followed, each a count and a filter, for authorized prescribers, who see contracts:
- « des freins à lever »: a barrier to work on, as the job seeker's page gathers them (barriers.py);
- « à positionner »: eligible (a valid eligibility diagnosis or PASS IAE), without contract nor job application
  awaiting an answer from an SIAE, not at the end of a contract nor waiting for a PASS IAE to start;
- « en contrat »: a contract under way, not at its end;
- « en sortie de contrat »: a contract ending within 30 days, or ended with a PASS IAE still valid, as the end of
  journey lookups of the users' queryset.

The counts are over the whole list (the user's or the structure's), whatever the other filters.
"""

import dataclasses

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from itou.approvals.models import Approval
from itou.companies.enums import CompanyKind
from itou.companies.models import Contract
from itou.eligibility.models.iae import EligibilityDiagnosis
from itou.job_applications.models import JobApplication, JobApplicationWorkflow
from itou.www.next_steps_views.barriers import gather_barriers


@dataclasses.dataclass
class Tile:
    key: str
    label: str
    icon: str
    count: int = 0
    active: bool = False


TILES = [
    ("freins", "des freins à lever", "ri-hand-heart-line"),
    ("candidature", "à positionner", "ri-draft-line"),
    ("contrat", "en contrat", "ri-briefcase-4-line"),
    ("sortie", "en sortie de contrat", "ri-door-open-line"),
]


def _ongoing_contract(**filters):
    today = timezone.localdate()
    return Exists(
        Contract.objects.filter(job_seeker=OuterRef("pk"), start_date__lte=today, **filters).filter(
            Q(end_date=None) | Q(end_date__gte=today)
        )
    )


def _end_of_contract(queryset):
    return Q(queryset.contract_ending_soon_lookup()) | queryset.last_contract_ended_with_valid_approval_lookup()


def _in_contract(queryset):
    # Ending within 30 days, a contract is at its end: « En sortie de contrat ».
    return _ongoing_contract() & ~_end_of_contract(queryset)


def _to_apply(queryset):
    pending_application = Exists(
        JobApplication.objects.filter(
            job_seeker=OuterRef("pk"),
            state__in=JobApplicationWorkflow.PENDING_STATES,
            to_company__kind__in=CompanyKind.siae_kinds(),
        )
    )
    return (
        Q(queryset.get_eligibility_validated_lookup())
        & ~_ongoing_contract()
        & ~pending_application
        & ~_end_of_contract(queryset)
        # A PASS IAE to come: hired, waiting for the contract to start.
        & ~Exists(Approval.objects.filter(user=OuterRef("pk"), start_at__gt=timezone.localdate()))
    )


def _with_barriers_to_work(request, queryset):
    """The job seekers with a barrier to work on, as their page shows them: one by one, for the prototype."""
    ids = []
    for job_seeker in queryset.select_related("jobseeker_profile"):
        diagnosis = EligibilityDiagnosis.objects.last_considered_valid(job_seeker, for_siae=None)
        if gather_barriers(request, job_seeker, diagnosis).to_work:
            ids.append(job_seeker.pk)
    return Q(pk__in=ids)


def tile_filters(request, queryset):
    """The filter of each tile, over the list's job seekers."""
    return {
        "freins": _with_barriers_to_work(request, queryset),
        "candidature": _to_apply(queryset),
        "contrat": _in_contract(queryset),
        "sortie": _end_of_contract(queryset),
    }


def build_tiles(request, queryset, active):
    """The tiles, with their counts over the queryset, and the filter of the active one (None when none is)."""
    filters = tile_filters(request, queryset)
    tiles = [
        Tile(key, label, icon, queryset.filter(filters[key]).count(), active == key) for key, label, icon in TILES
    ]
    return tiles, filters.get(active)
