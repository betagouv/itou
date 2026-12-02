"""The « Situation » and « Prochaine étape » columns of the job seekers' list, in the "Prochaines étapes" experiment.

One rule for every job seeker:
- the badge says the fact, in a few words, without date nor name (why);
- the line beneath it gives the fact's details: its date, the SIAE, the contract;
- the « Prochaine étape » column says what follows: the action expected and its due date, if any (what next);
- the button beside says how to do it on the platform (ActionForJobSeeker, as in gip-inclusion/les-emplois#9357):
  « Postuler » for an eligible person without contract nor job application, else « Voir le dossier » when nothing
  more is expected.

The due dates are the queue's (actions.py), so the list, the queue and the job seeker's page say the same. An action
expected from the user is orange, red once late: the button beside it asks for it, whatever its due date. Without any
action expected, the badge says where the person stands, in the platform's usual colours: green when all is well,
blue when on hold, grey otherwise.

At the end of a contract or of a PASS IAE (the team's « Actions possibles en fin de contrat »), the badge says which
case it is, from the last contract (any company's) and the PASS IAE:
- a PASS IAE running without contract, the riskiest: never green; orange while not suspended, the suspension to ask
  the SIAE for, without due date;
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
import json

from dateutil.relativedelta import relativedelta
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
    JOB_APPLICATION_ANSWER_DAYS,
    PRO_SUPPORT_REPORT_FILL_DAYS,
    PROLONGATION_REQUEST_ANSWER_DAYS,
    Group,
    due_group,
    elapsed_display,
)


PASS_IAE = "PASS IAE"
REPORT = "Bilan à demander à la SIAE"
APPLY = "À positionner"


@dataclasses.dataclass
class Situation:
    # The fact, in a few words.
    label: str
    # Its details: date, SIAE, contract.
    info: str = ""
    # What follows: the action expected and its due date; empty when nothing is expected.
    next_step: str = ""
    # "danger" for a late action, "warning" for another, "success" or "info" for a situation, "" for grey.
    tone: str = ""
    # Eligible, without contract nor job application: « Postuler » is the button, in place of « Voir le dossier ».
    apply: bool = False

    @property
    def badge_class(self):
        if self.tone:
            return f"bg-{self.tone}-lighter text-{self.tone}"
        return "bg-light text-muted"


def _fr(value):
    return f"{value:%d/%m/%Y}"


def _capfirst(text):
    return text[:1].upper() + text[1:]


def _date(value):
    return timezone.localdate(value) if isinstance(value, datetime.datetime) else value


def _join(*parts):
    return " · ".join(part for part in parts if part)


def _where(contract):
    return f"chez {contract.company.display_name}" if contract.company else "en structure d’insertion"


def _due(label, info, what, due, details=()):
    """An action expected: what is to be done and by when, after the details given; red once late, as the queue."""
    today = timezone.localdate()
    if due < today:
        when = f"{what}, en retard de {elapsed_display(due)}"
    elif due == today:
        when = f"{what} aujourd’hui"
    else:
        when = f"{what} d’ici le {_fr(due)}"
    return Situation(label, info, _join(*details, when), "danger" if due_group(due) == Group.LATE else "warning")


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
    details = contract.details
    if isinstance(details, str):
        # Some contracts hold their ASP data encoded twice, as a JSON string.
        try:
            details = json.loads(details)
        except ValueError:
            details = []
    rows = [row for row in (details if isinstance(details, list) else [details]) if isinstance(row, dict)]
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
        return f"Prolongation possible par la SIAE jusqu’au {_fr(closes)}, ou {new_approval}"
    return _capfirst(new_approval)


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
        details = ["Motif de sortie à demander à la SIAE"] if early else []
        label = "Sortie anticipée" if early else "Sans contrat"
        info = _join(
            f"{'Le' if early else 'Depuis le'} {_fr(end)}, {_where(contract)}",
            "" if suspended else f"{PASS_IAE} non suspendu",
        )
        if suspended:
            # The SIAE's report, as the queue.
            return _due(label, info, REPORT, end + datetime.timedelta(days=PRO_SUPPORT_REPORT_FILL_DAYS), details)
        # Not suspended, its days are counted for nothing. No due date: only the SIAE that hired can suspend it, up to
        # a year back (Suspension.MAX_RETROACTIVITY_DURATION_DAYS), and nothing lets the prescriber ask for it but a
        # call or an e-mail. Orange: an action expected, never late.
        return Situation(label, info, _join(*details, f"Suspension du {PASS_IAE} à demander à la SIAE"), "warning")

    contract_info = f"Contrat {_where(contract)} jusqu’au {_fr(end)}"
    if not approval_valid or approval.end_at < end:
        # The PASS IAE will not cover the contract.
        if approval_valid:
            # The SIAE declares an extension, from 12 months before the end; an authorized prescriber decides.
            return Situation(
                f"{PASS_IAE} plus court que le contrat",
                f"{PASS_IAE} jusqu’au {_fr(approval.end_at)} · {contract_info}",
                f"Prolongation à demander par la SIAE avant le {_fr(approval.end_at)}",
                "warning",
            )
        if approval is not None:
            return Situation(
                f"{PASS_IAE} expiré en contrat",
                f"Le {_fr(approval.end_at)} · {contract_info}",
                _after_expiry(job_seeker, approval),
                "danger",
            )
        # A PASS IAE is issued when the SIAE declares the hiring, on a valid eligibility.
        return Situation(
            f"En contrat sans {PASS_IAE}",
            contract_info,
            f"{PASS_IAE} délivré à l’embauche déclarée par la SIAE"
            if job_seeker.valid_eligibility_diagnosis
            else "Éligibilité à valider",
            "danger",
        )
    if end > today + datetime.timedelta(days=IAE_CONTRACT_ENDING_SOON_DAYS):
        return None

    same_day = approval.end_at == end
    info = _join(f"Le {_fr(end)}, {_where(contract)}", f"{PASS_IAE} jusqu’à la même date" if same_day else "")
    details = ["Prolongation possible si la SIAE renouvelle"] if same_day else []
    warn_france_travail = bool(job_seeker.jobseeker_profile.pole_emploi_id) and (
        getattr(request.current_organization, "kind", None) != PrescriberOrganizationKind.FT
    )
    if warn_france_travail:
        # Before the end, against a removal from France Travail's list the day after.
        return _due("Fin de contrat", info, "France Travail à prévenir", end, details)
    return _due("Fin de contrat", info, REPORT, end + datetime.timedelta(days=PRO_SUPPORT_REPORT_FILL_DAYS), details)


def _state(job_seeker, contract):
    """Where the person stands, without any action expected."""
    approval = job_seeker.latest_approval
    if approval is None:
        if job_seeker.valid_eligibility_diagnosis:
            # Eligible, the next step is a job application.
            return Situation(
                "En attente de postuler", f"Éligible à l’IAE, sans {PASS_IAE}", APPLY, "success", apply=True
            )
        return Situation(f"Sans {PASS_IAE}")
    match approval.state:
        case ApprovalStatus.SUSPENDED:
            suspension = approval.ongoing_suspension
            # Suspended between two contracts, it starts again with the hiring: the next step is to apply.
            return Situation(
                f"{PASS_IAE} suspendu",
                f"Jusqu’au {_fr(suspension.end_at)}" if suspension else "",
                APPLY,
                "info",
                apply=True,
            )
        case ApprovalStatus.FUTURE:
            return Situation(
                # Hired, the contract to start: nothing to apply for.
                "En attente du début du contrat",
                f"{PASS_IAE} à partir du {_fr(approval.start_at)}",
                tone="success",
            )
        case ApprovalStatus.VALID:
            if contract:
                until = f", jusqu’au {_fr(contract.end_date)}" if contract.end_date else ""
                return Situation("En contrat", f"{_capfirst(_where(contract))}{until}", tone="success")
            return Situation(f"{PASS_IAE} valide", f"Jusqu’au {_fr(approval.end_at)}", APPLY, "success", apply=True)
    if approval.is_in_waiting_period:
        return Situation(
            f"{PASS_IAE} expiré", f"Le {_fr(approval.end_at)} · carence jusqu’au {_fr(approval.waiting_period_end)}"
        )
    return Situation(f"{PASS_IAE} expiré", f"Le {_fr(approval.end_at)}")


def _without_eligibility(job_seeker):
    """No eligibility nor PASS IAE, and no job application awaiting it: to validate before one."""
    approval = job_seeker.latest_approval
    if approval is not None and approval.is_in_waiting_period:
        # Its PASS IAE expired: the waiting period, which only an authorized prescriber's eligibility lifts.
        return Situation(
            f"{PASS_IAE} expiré",
            f"Le {_fr(approval.end_at)} · carence jusqu’au {_fr(approval.waiting_period_end)}",
            "Éligibilité à revalider avant une candidature",
            "warning",
        )
    return Situation("Sans éligibilité IAE", "", "Éligibilité à valider avant une candidature", "warning")


def describe_situations(request, job_seekers):
    """Set `situation` on each job seeker of the page, annotated with `action_for_job_seeker`."""
    job_seekers = list(job_seekers)
    ids = [job_seeker.pk for job_seeker in job_seekers]
    prolongation_requests = ProlongationRequest.objects.select_related("approval", "declared_by_siae").in_bulk(
        # Only annotated for authorized prescribers, the only ones to process them.
        [pk for job_seeker in job_seekers if (pk := getattr(job_seeker, "pending_prolongation_request", None))]
    )
    # As the queue: the eligibility awaited by an SIAE to answer a pending job application, the oldest.
    pending_applications = {}
    for job_application in (
        JobApplication.objects.filter(
            job_seeker__in=ids,
            state__in=JobApplicationWorkflow.PENDING_STATES,
            to_company__kind__in=CompanyKind.siae_kinds(),
        )
        .select_related("to_company")
        .order_by("created_at")
    ):
        pending_applications.setdefault(job_application.job_seeker_id, job_application)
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
                asked_on = _date(prolongation_request.created_at)
                situation = _due(
                    "Prolongation demandée",
                    _join(
                        f"Le {_fr(asked_on)}",
                        f"par {prolongation_request.declared_by_siae.display_name}"
                        if prolongation_request.declared_by_siae
                        else "",
                    ),
                    "Décision à rendre",
                    min(
                        asked_on + datetime.timedelta(days=PROLONGATION_REQUEST_ANSWER_DAYS),
                        prolongation_request.approval.end_at,
                    ),
                )
            case ActionForJobSeeker.ASK_FOR_REPORT:
                # Seen by the end of journey above, unless the contracts may not be seen.
                end_date = job_seeker.last_contract_end_date
                ended = job_seeker.last_contract_ended_with_valid_approval
                situation = _due(
                    "Sans contrat" if ended else "Fin de contrat",
                    f"{'Depuis le' if ended else 'Le'} {_fr(end_date)}",
                    REPORT,
                    end_date + datetime.timedelta(days=PRO_SUPPORT_REPORT_FILL_DAYS),
                )
            case ActionForJobSeeker.EVALUATE_IAE_ELIGIBILITY:
                if job_application := pending_applications.get(job_seeker.pk):
                    # The SIAE waits for it to answer the job application.
                    applied_on = _date(job_application.created_at)
                    situation = _due(
                        "Candidature en attente",
                        f"Chez {job_application.to_company.display_name}, depuis le {_fr(applied_on)}",
                        "Éligibilité à valider",
                        applied_on + datetime.timedelta(days=JOB_APPLICATION_ANSWER_DAYS),
                    )
                else:
                    situation = _without_eligibility(job_seeker)
            case _:
                ongoing = contract if contract and not contract.has_ended else None
                situation = _state(job_seeker, ongoing)
                if situation.apply and (job_application := pending_applications.get(job_seeker.pk)):
                    # Already applied: the answer is awaited, nothing to send.
                    situation.apply = False
                    situation.next_step = (
                        f"Réponse attendue de {job_application.to_company.display_name}"
                        f" à la candidature du {_fr(_date(job_application.created_at))}"
                    )
        job_seeker.situation = situation
