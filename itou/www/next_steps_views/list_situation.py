"""The « Situation » column of the job seekers' list, within the "Prochaines étapes" experiment.

One badge per job seeker that says why to act and by when, beside the button that says what to do
(ActionForJobSeeker, as in gip-inclusion/les-emplois#9357). The due dates and their wording are the queue's
(actions.py), so the list, the queue and the job seeker's page say the same. An action expected from the user is
orange, red once late: the button beside it asks for it, whatever its due date. Without any action expected, the
badge says where the person stands, in the platform's usual colours: green when all is well, blue when on hold, grey
otherwise.
"""

import dataclasses
import datetime

from django.db.models import Min, Q
from django.utils import timezone

from itou.approvals.enums import ApprovalStatus
from itou.approvals.models import ProlongationRequest
from itou.companies.enums import CompanyKind
from itou.companies.models import Contract
from itou.job_applications.models import JobApplication, JobApplicationWorkflow
from itou.www.job_seekers_views.enums import ActionForJobSeeker
from itou.www.next_steps_views.actions import (
    JOB_APPLICATION_ANSWER_DAYS,
    PRO_SUPPORT_REPORT_FILL_DAYS,
    PROLONGATION_REQUEST_ANSWER_DAYS,
    Action,
    Group,
    Kind,
)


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


def _due(label, kind, since, due):
    """An action expected, as the queue words its due date and sets its group."""
    action = Action(kind=kind, job_seeker=None, title=label, reason="", since=since, due=due)
    return Situation(label, action.due_display, "danger" if action.group == Group.LATE else "warning")


def _can_view_contracts(request):
    # Same rule as job_seekers_views.ContractsTabView.
    return request.from_authorized_prescriber or (request.from_employer and request.from_iae_actor)


def _ongoing_contracts(request, job_seeker_ids):
    if not _can_view_contracts(request):
        return {}
    today = timezone.localdate()
    contracts = (
        Contract.objects.filter(job_seeker__in=job_seeker_ids, start_date__lte=today)
        .filter(Q(end_date=None) | Q(end_date__gte=today))
        .select_related("company")
        .order_by("start_date")
    )
    return {contract.job_seeker_id: contract for contract in contracts if not contract.has_ended}


def _state(job_seeker, contract):
    """Where the person stands, without any action expected."""
    approval = job_seeker.latest_approval
    if approval is None:
        if job_seeker.valid_eligibility_diagnosis:
            return Situation("Éligible à l’IAE", "Sans PASS IAE", "success")
        return Situation("Sans PASS IAE")
    match approval.state:
        case ApprovalStatus.SUSPENDED:
            suspension = approval.ongoing_suspension
            return Situation("PASS IAE suspendu", f"Jusqu’au {_fr(suspension.end_at)}" if suspension else "", "info")
        case ApprovalStatus.FUTURE:
            return Situation("PASS IAE à venir", f"À partir du {_fr(approval.start_at)}", "success")
        case ApprovalStatus.VALID:
            if contract:
                where = contract.company.display_name if contract.company else "en structure d’insertion"
                until = f", jusqu’au {_fr(contract.end_date)}" if contract.end_date else ""
                return Situation("En contrat", f"Chez {where}{until}", "success")
            return Situation("PASS IAE valide", f"Jusqu’au {_fr(approval.end_at)}", "success")
    if approval.is_in_waiting_period:
        return Situation("PASS IAE expiré", f"Carence jusqu’au {_fr(approval.waiting_period_end)}")
    return Situation("PASS IAE expiré", f"Le {_fr(approval.end_at)}")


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
    contracts = _ongoing_contracts(request, ids)

    for job_seeker in job_seekers:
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
                situation = _state(job_seeker, contracts.get(job_seeker.pk))
        job_seeker.situation = situation
