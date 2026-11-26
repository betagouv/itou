"""The « Situation » column of the job seekers' list, within the "Prochaines étapes" experiment.

One badge per job seeker that says why to act and by when, beside the button that says what to do
(ActionForJobSeeker, as in gip-inclusion/les-emplois#9357). The due dates and their wording are the queue's
(actions.py), so the list, the queue and the job seeker's page say the same. An action expected from the user is
orange, red once late: the button beside it asks for it, whatever its due date. Without any action expected, the
badge says where the person stands, in the platform's usual colours: green when all is well, blue when on hold, grey
otherwise.

At the end of a contract or of a PASS IAE (the team's « Actions possibles en fin de contrat »), the badge says which
case it is, from the last contract (any company's) and the PASS IAE:
- a PASS IAE running without contract, the riskiest: never green, red after a week while not suspended;
- an early exit, told by the ASP's actual exit date before the planned end: its reason is to ask the SIAE;
- a PASS IAE ending before the contract: an extension to plan; expired during the contract: an extension still
  possible up to 6 months after its end, else an eligibility to validate again; no PASS IAE: an eligibility to
  validate, the PASS IAE coming with the hiring the SIAE declares;
- a PASS IAE ending the same day as the contract: an extension possible if the SIAE renews;
- a contract ending within 30 days: France Travail to warn before its end, for a person with a France Travail
  identifier (a hint of registration, until the France Travail API tells), unless the user is France Travail.
"""

import dataclasses
import datetime

from dateutil.relativedelta import relativedelta
from django.db.models import Min
from django.utils import timezone

from itou.approvals.enums import ApprovalStatus
from itou.approvals.models import ProlongationRequest
from itou.companies.constants import IAE_CONTRACT_ENDING_SOON_DAYS
from itou.companies.enums import CompanyKind
from itou.companies.models import Contract
from itou.job_applications.models import JobApplication, JobApplicationWorkflow
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.www.job_seekers_views.enums import ActionForJobSeeker
from itou.www.next_steps_views.actions import (
    APPROVAL_SUSPENSION_DAYS,
    JOB_APPLICATION_ANSWER_DAYS,
    PRO_SUPPORT_REPORT_FILL_DAYS,
    PROLONGATION_REQUEST_ANSWER_DAYS,
    Action,
    Group,
    Kind,
)


PASS_IAE = "PASS IAE"


@dataclasses.dataclass
class Situation:
    label: str
    detail: str = ""
    # "danger" for a late action, "warning" for another, "success" or "info" for a situation, "" for grey.
    tone: str = ""

    @property
    def badge_class(self):
        if self.tone:
            return f"bg-{self.tone}-lighter text-{self.tone}"
        return "bg-light text-muted"


def _fr(value):
    return f"{value:%d/%m/%Y}"


def _date(value):
    return timezone.localdate(value) if isinstance(value, datetime.datetime) else value


def _due(label, kind, since, due, details=()):
    """An action expected, as the queue words its due date and sets its group, after the details given."""
    action = Action(kind=kind, job_seeker=None, title=label, reason="", since=since, due=due)
    return Situation(
        label, " · ".join([*details, action.due_display]), "danger" if action.group == Group.LATE else "warning"
    )


def _can_view_contracts(request):
    # Same rule as job_seekers_views.ContractsTabView.
    return request.from_authorized_prescriber or (request.from_employer and request.from_iae_actor)


def _last_contracts(request, job_seeker_ids):
    """The last contract of each job seeker, any company's, as the end of journey lookups."""
    if not _can_view_contracts(request):
        return {}
    contracts = {}
    for contract in (
        Contract.objects.filter(job_seeker__in=job_seeker_ids).select_related("company").order_by("-start_date", "-pk")
    ):
        contracts.setdefault(contract.job_seeker_id, contract)
    return contracts


def _iso_dates(rows, key):
    return [datetime.date.fromisoformat(row[key]) for row in rows if row.get(key)]


def is_early_exit(contract):
    """The ASP's actual exit date (« sortie définitive ») before the contract's planned end: an early exit."""
    rows = contract.details if isinstance(contract.details, list) else [contract.details or {}]
    exits = _iso_dates(rows, "Contrat Date Sortie Definitive")
    planned_ends = _iso_dates(rows, "Contrat Date Fin Contrat")
    return bool(exits and planned_ends and max(exits) < max(planned_ends))


def _after_expiry(job_seeker, approval):
    """What may follow an expired PASS IAE, as Approval and User.new_approval_blocked_by_waiting_period rule it.

    The waiting period is lifted by a valid eligibility diagnosis, from an authorized prescriber.
    """
    if job_seeker.valid_eligibility_diagnosis:
        new_approval = f"nouveau {PASS_IAE} à l’embauche déclarée par la SIAE"
    elif approval.is_in_waiting_period:
        new_approval = f"éligibilité à revalider, carence jusqu’au {_fr(approval.waiting_period_end)}"
    else:
        new_approval = "éligibilité à valider"
    if approval.can_be_prolonged:
        # Up to 6 months after its end, the SIAE may still declare an extension.
        closes = approval.end_at + relativedelta(months=approval.PROLONGATION_CLOSES_MONTHS_AFTER_END)
        return f"prolongation possible par la SIAE jusqu’au {_fr(closes)}, ou {new_approval}"
    return new_approval


def _end_of_journey(request, job_seeker, contract):
    """The end of a contract or of a PASS IAE, as the team's cases; None when none applies."""
    if contract is None or contract.end_date is None:
        return None
    today = timezone.localdate()
    end = contract.end_date
    approval = job_seeker.latest_approval
    approval_valid = approval is not None and approval.is_valid

    if contract.has_ended:
        if not approval_valid:
            return None
        # A PASS IAE running without contract: the riskiest case, to stop it from being counted.
        early = is_early_exit(contract)
        suspended = approval.is_suspended
        details = []
        if early:
            details.append("Motif à demander à la SIAE")
        if not suspended:
            details.append(f"{PASS_IAE} non suspendu")
        return _due(
            f"Sortie anticipée le {_fr(end)}" if early else f"Sans contrat depuis le {_fr(end)}",
            Kind.PRO_SUPPORT_REPORT_REQUEST,
            end,
            # Not suspended, it is as urgent as the employer's suspension; else, the SIAE's report.
            end + datetime.timedelta(days=PRO_SUPPORT_REPORT_FILL_DAYS if suspended else APPROVAL_SUSPENSION_DAYS),
            details,
        )

    where = contract.company.display_name if contract.company else "en structure d’insertion"
    if not approval_valid or approval.end_at < end:
        # The PASS IAE will not cover the contract.
        if approval_valid:
            # The SIAE declares an extension, from 12 months before the end; an authorized prescriber decides.
            label, tone, next_step = f"{PASS_IAE} jusqu’au {_fr(approval.end_at)}", "warning", "prolongation à prévoir"
        elif approval is not None:
            label, tone, next_step = (
                f"{PASS_IAE} expiré le {_fr(approval.end_at)}",
                "danger",
                _after_expiry(job_seeker, approval),
            )
        else:
            # A PASS IAE is issued when the SIAE declares the hiring, on a valid eligibility.
            label, tone = f"Sans {PASS_IAE}", "danger"
            next_step = (
                f"{PASS_IAE} délivré à l’embauche déclarée par la SIAE"
                if job_seeker.valid_eligibility_diagnosis
                else "éligibilité à valider"
            )
        return Situation(label, f"Contrat chez {where} jusqu’au {_fr(end)} · {next_step}", tone)
    if end > today + datetime.timedelta(days=IAE_CONTRACT_ENDING_SOON_DAYS):
        return None

    details = []
    if approval.end_at == end:
        details.append(f"{PASS_IAE} jusqu’à la même date, prolongation possible si la SIAE renouvelle")
    warn_france_travail = bool(job_seeker.jobseeker_profile.pole_emploi_id) and (
        getattr(request.current_organization, "kind", None) != PrescriberOrganizationKind.FT
    )
    if warn_france_travail:
        # Before the end, against a removal from France Travail's list the day after.
        details.append("Prévenir France Travail avant cette date")
    return _due(
        f"Fin de contrat le {_fr(end)}",
        Kind.PRO_SUPPORT_REPORT_REQUEST,
        today,
        end if warn_france_travail else end + datetime.timedelta(days=PRO_SUPPORT_REPORT_FILL_DAYS),
        details,
    )


def _state(job_seeker, contract):
    """Where the person stands, without any action expected."""
    approval = job_seeker.latest_approval
    if approval is None:
        if job_seeker.valid_eligibility_diagnosis:
            return Situation("Éligible à l’IAE", f"Sans {PASS_IAE}", "success")
        return Situation(f"Sans {PASS_IAE}")
    match approval.state:
        case ApprovalStatus.SUSPENDED:
            suspension = approval.ongoing_suspension
            return Situation(
                f"{PASS_IAE} suspendu", f"Jusqu’au {_fr(suspension.end_at)}" if suspension else "", "info"
            )
        case ApprovalStatus.FUTURE:
            return Situation(f"{PASS_IAE} à venir", f"À partir du {_fr(approval.start_at)}", "success")
        case ApprovalStatus.VALID:
            if contract:
                where = contract.company.display_name if contract.company else "en structure d’insertion"
                until = f", jusqu’au {_fr(contract.end_date)}" if contract.end_date else ""
                return Situation("En contrat", f"Chez {where}{until}", "success")
            return Situation(f"{PASS_IAE} valide", f"Jusqu’au {_fr(approval.end_at)}", "success")
    if approval.is_in_waiting_period:
        return Situation(f"{PASS_IAE} expiré", f"Carence jusqu’au {_fr(approval.waiting_period_end)}")
    return Situation(f"{PASS_IAE} expiré", f"Le {_fr(approval.end_at)}")


def describe_situations(request, job_seekers):
    """Set `situation` on each job seeker of the page, annotated with `action_for_job_seeker`."""
    job_seekers = list(job_seekers)
    ids = [job_seeker.pk for job_seeker in job_seekers]
    prolongation_requests = ProlongationRequest.objects.select_related("approval").in_bulk(
        # Only annotated for authorized prescribers, the only ones to process them.
        [pk for job_seeker in job_seekers if (pk := getattr(job_seeker, "pending_prolongation_request", None))]
    )
    # As the queue: the eligibility awaited by an SIAE to answer a pending job application.
    pending_applications = dict(
        JobApplication.objects.filter(
            job_seeker__in=ids,
            state__in=JobApplicationWorkflow.PENDING_STATES,
            to_company__kind__in=CompanyKind.siae_kinds(),
        )
        .values("job_seeker")
        .annotate(first=Min("created_at"))
        .values_list("job_seeker", "first")
    )
    contracts = _last_contracts(request, ids)

    for job_seeker in job_seekers:
        contract = contracts.get(job_seeker.pk)
        # The extension to process comes first; then the end of a contract or of a PASS IAE.
        if job_seeker.action_for_job_seeker != ActionForJobSeeker.PROLONG_IAE_PASS and (
            end_of_journey := _end_of_journey(request, job_seeker, contract)
        ):
            job_seeker.situation = end_of_journey
            continue
        match job_seeker.action_for_job_seeker:
            case ActionForJobSeeker.PROLONG_IAE_PASS:
                prolongation_request = prolongation_requests[job_seeker.pending_prolongation_request]
                situation = _due(
                    "Prolongation à traiter",
                    Kind.PROLONGATION_REQUEST,
                    _date(prolongation_request.created_at),
                    min(
                        _date(prolongation_request.created_at)
                        + datetime.timedelta(days=PROLONGATION_REQUEST_ANSWER_DAYS),
                        prolongation_request.approval.end_at,
                    ),
                )
            case ActionForJobSeeker.ASK_FOR_REPORT:
                # Seen by the end of journey above, unless the contracts may not be seen.
                end_date = job_seeker.last_contract_end_date
                label = (
                    f"Sans contrat depuis le {_fr(end_date)}"
                    if job_seeker.last_contract_ended_with_valid_approval
                    else f"Fin de contrat le {_fr(end_date)}"
                )
                # The SIAE's due date for the report, as the queue.
                situation = _due(
                    label,
                    Kind.PRO_SUPPORT_REPORT_REQUEST,
                    end_date,
                    end_date + datetime.timedelta(days=PRO_SUPPORT_REPORT_FILL_DAYS),
                )
            case ActionForJobSeeker.EVALUATE_IAE_ELIGIBILITY:
                if applied_at := pending_applications.get(job_seeker.pk):
                    situation = _due(
                        "Éligibilité à valider",
                        Kind.ELIGIBILITY,
                        _date(applied_at),
                        _date(applied_at) + datetime.timedelta(days=JOB_APPLICATION_ANSWER_DAYS),
                    )
                else:
                    situation = Situation("Éligibilité à valider", "Aucune candidature en attente", "warning")
            case _:
                ongoing = contract if contract and not contract.has_ended else None
                situation = _state(job_seeker, ongoing)
        job_seeker.situation = situation
