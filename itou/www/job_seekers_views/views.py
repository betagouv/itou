import logging
import urllib.parse
from functools import cached_property
from textwrap import dedent

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, DateTimeField, Exists, F, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Concat, Lower
from django.db.models.lookups import IsNull
from django.db.models.query import Prefetch
from django.forms import ValidationError
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, TemplateView, View

from itou.approvals.enums import ApprovalStatus, ProlongationRequestStatus
from itou.approvals.models import ProlongationRequest
from itou.approvals.perms import can_view_approval_details, is_ft_prescriber_and_allowed_to_suspend
from itou.approvals.utils import get_contracts
from itou.asp.models import Country
from itou.asp.utils import guess_birth_place_from_nir
from itou.companies.models import Company, CompanyMembership, Contract, ProSupportReport
from itou.eligibility.models.geiq import GEIQEligibilityDiagnosis
from itou.eligibility.models.iae import EligibilityDiagnosis
from itou.emails.utils import redact_email_address
from itou.employee_record.enums import Status
from itou.employee_record.models import EmployeeRecord
from itou.insertion.models import Orientation
from itou.job_applications.models import JobApplication
from itou.job_applications.utils import xp_ref_iae_job_applications
from itou.prescribers.models import PrescriberMembership
from itou.rdv_insertion.models import JobSeekerAppointmentData
from itou.users.enums import ActionKind, AssignmentEndReason, JobSeekerCreationSource, UserKind
from itou.users.models import JobSeekerAssignment, JobSeekerProfile, User
from itou.users.perms import (
    can_fill_pro_support_report,
    can_orient_towards_insertion_service,
    can_view_pro_support_report,
)
from itou.utils.apis import rdv_insertion
from itou.utils.apis.exceptions import AddressLookupError
from itou.utils.auth import check_request
from itou.utils.date import get_human_readable_estimate, get_timedelta
from itou.utils.immersion_facile import immersion_convention_url, immersion_search_url
from itou.utils.pagination import pager
from itou.utils.perms.utils import can_edit_personal_information, can_view_personal_information
from itou.utils.readonly import ReadonlyViewMixin, http_methods, readonly_view
from itou.utils.session import SessionNamespace, SessionNamespaceException
from itou.utils.urls import get_safe_url
from itou.utils.views import with_triggers_context
from itou.www.apply.views.hire_views import HIRE_SESSION_KIND, HireWizardMixin
from itou.www.apply.views.submit_views import APPLY_SESSION_KIND, ApplicationBaseView
from itou.www.job_seekers_views.enums import JobSeekerOrder, JobSeekerSessionKinds
from itou.www.job_seekers_views.forms import (
    CheckJobSeekerInfoForm,
    CheckJobSeekerNirForm,
    CreateJobSeekerForOrientationStep1Form,
    CreateJobSeekerForOrientationStep2Form,
    CreateOrUpdateJobSeekerStep1Form,
    CreateOrUpdateJobSeekerStep2Form,
    CreateOrUpdateJobSeekerStep3Form,
    FilterForm,
    JobSeekerAssignmentForm,
    JobSeekerExistsForm,
    NirModificationRequestForm,
    ProSupportReportForm,
    SwitchStalledStatusForm,
)


logger = logging.getLogger(__name__)


def jobseeker_personal_infos_display_kwargs(jobseeker_profile):
    other_infos_keys = [
        "resourceless",
        "unemployed_since",
        "rqth_employee",
        "oeth_employee",
        "rsa_allocation_since",
        "ass_allocation_since",
        "aah_allocation_since",
        "ase_exit",
        "isolated_parent",
        "housing_issue",
        "refugee",
        "detention_exit_or_ppsmj",
        "low_level_in_french",
        "mobility_issue",
    ]
    return {
        "show_birth_place": jobseeker_profile.birth_country_id == Country.FRANCE_ID,
        "other_infos": [key for key in other_infos_keys if getattr(jobseeker_profile, key)],
    }


def build_services_search_url(request, job_seeker):
    if not can_orient_towards_insertion_service(request):
        return None

    query = {
        "job_seeker_public_id": job_seeker.public_id,
        "back_url": request.get_full_path(),
    }
    # can_view_personal_information is handled in templates, not here.
    if job_seeker.city_slug:
        query["city"] = job_seeker.city_slug
    return reverse("search:services_results", query=query)


def get_last_assignment(request, job_seeker, from_all_coworkers=False, archived=None):
    """Retrieve last assignment of current user or organization with job seeker."""

    return (
        JobSeekerAssignment.objects.assigned_to(
            professional=request.user,
            organization=request.current_organization,
            from_all_coworkers=from_all_coworkers,
            archived=archived,
        )
        .exclude(prescriber_organization=None, company=None)
        .filter(job_seeker=job_seeker)
        .order_by("-last_action_at")
        .first()
    )


class BaseJobSeekerDetailView(UserPassesTestMixin, ReadonlyViewMixin, DetailView):
    model = User
    queryset = User.objects.select_related("jobseeker_profile").filter(kind=UserKind.JOB_SEEKER)
    slug_field = "public_id"
    slug_url_kwarg = "public_id"
    context_object_name = "job_seeker"

    def test_func(self):
        return self.request.from_prescriber or self.request.from_employer

    @cached_property
    def approval(self):
        # This object is only used in 2 tabs so we don't want to make the queries in all tabs
        if self.request.from_iae_actor:
            return self.object.approvals.prefetch_related("suspension_set").order_by("-start_at").first()
        return None

    @property
    def approval_missing_or_expired(self):
        return self.approval is None or self.approval.is_valid is False

    @cached_property
    def can_view_external(self):
        return can_view_external_actions(self.object, self.request)

    @cached_property
    def appointments(self):
        return _get_job_seeker_appointments(self.request, self.object)

    def get_job_applications(self):
        if self.request.from_employer:
            # Retrieve the applications of the job seeker sent by the company or to the company
            applications_qs = JobApplication.objects.for_company(self.request.current_organization).filter(
                job_seeker=self.object
            )
        else:
            # Retrieve the applications of the job seeker sent by the prescriber or their organization
            applications_qs = self.object.job_applications.prescriptions_of(
                self.request.user,
                self.request.current_organization,
            ) | xp_ref_iae_job_applications(self.request).filter(job_seeker=self.object)
        if self.can_view_external:
            applications = self.object.job_applications.annotate(
                user_can_see_details=Exists(applications_qs.filter(pk=OuterRef("pk"))),
            ).all()
        else:
            applications = applications_qs.annotate(user_can_see_details=Value(True)).all()
        return applications.select_related(
            "job_seeker", "to_company", "sender", "sender_company", "sender_prescriber_organization"
        ).prefetch_related("selected_jobs")

    def get_job_applications_context(self):
        job_applications = self.get_job_applications()
        received_job_applications, sent_job_applications = None, job_applications

        if self.request.from_employer:
            received_job_applications, sent_job_applications = [], []
            for job_app in job_applications:
                if job_app.to_company.id == self.request.current_organization.pk:
                    received_job_applications.append(job_app)
                elif job_app.sender_company.id == self.request.current_organization.pk:
                    sent_job_applications.append(job_app)

        has_external_applications = any(not a.user_can_see_details for a in job_applications)

        return {
            "can_view_external_job_applications": self.can_view_external,
            "received_job_applications": received_job_applications,
            "sent_job_applications": sent_job_applications,
            "has_external_applications": has_external_applications,
        }

    def get_contracts(self):
        """
        Return contracts related to the current PASS IAE.
        If the job seeker has an expired PASS or no PASS at all,
        return all of their contracts in the past 2 years.
        """
        if self.approval_missing_or_expired:
            two_years_ago = timezone.localdate() - relativedelta(years=2)
            return (
                self.object.contracts.select_related("company")
                .exclude(end_date__lt=two_years_ago)
                .order_by("-start_date")
            )
        return get_contracts(self.approval)

    def get_contracts_context(self):
        contracts = list(self.get_contracts())
        has_ongoing_contract = self.request.from_employer and any(
            [
                (not contract.has_ended) and contract.company_id == self.request.current_organization.pk
                for contract in contracts
            ]
        )
        return {
            "contracts": contracts,
            "approval_missing_or_expired": self.approval_missing_or_expired,
            "has_ongoing_contract": has_ongoing_contract,
        }

    def get_assignments_context(self):
        assignments = list(
            JobSeekerAssignment.objects.filter(job_seeker=self.object)
            .select_related("professional", "company", "prescriber_organization")
            .order_by(
                "-ended_at",  # ended assignments are sorted by ended_at field,
                "-last_action_at",  # ongoing assignments are sorted by last_action_at
            )
        )

        if employers_data := [
            (assignment.professional_id, assignment.company_id) for assignment in assignments if assignment.company
        ]:
            employers_ids, companies_ids = zip(*employers_data)
            companies_memberships = set(
                (membership.user_id, membership.company_id)
                for membership in CompanyMembership.objects.filter(
                    user__in=employers_ids,
                    company__in=companies_ids,
                )
            )
        else:
            companies_memberships = []

        if prescribers_data := [
            (assignment.professional_id, assignment.prescriber_organization_id)
            for assignment in assignments
            if assignment.prescriber_organization
        ]:
            prescribers_ids, organizations_ids = zip(*prescribers_data)
            prescribers_memberships = set(
                (membership.user_id, membership.organization_id)
                for membership in PrescriberMembership.objects.filter(
                    user__in=prescribers_ids,
                    organization__in=organizations_ids,
                )
            )
        else:
            prescribers_memberships = []

        active_assignments = []
        ended_assignments = []
        for assignment in assignments:
            # Fill is_still_member
            if assignment.company:
                assignment.is_still_member = (
                    assignment.professional_id,
                    assignment.company_id,
                ) in companies_memberships
            elif assignment.prescriber_organization:
                assignment.is_still_member = (
                    assignment.professional_id,
                    assignment.prescriber_organization_id,
                ) in prescribers_memberships
            else:
                assignment.is_still_member = False
            # Split ended and ongoing assignmnts
            if assignment.ended_at:
                ended_assignments.append(assignment)
            else:
                active_assignments.append(assignment)

        return {
            "active_assignments": active_assignments,
            "ended_assignments": ended_assignments,
            "calendar_url": settings.ADVISORS_CALENDAR_URL,
        }

    def get_orientations(self):
        orientation_kwargs = {"beneficiary": self.object} | (
            {"sender_company": self.request.current_organization}
            if self.request.from_employer
            else {"sender_prescriber_organization": self.request.current_organization}
        )
        orientations_qs = Orientation.objects.filter(**orientation_kwargs)
        if self.can_view_external:
            orientations = self.object.orientations.annotate(
                user_can_see_details=Exists(orientations_qs.filter(pk=OuterRef("pk")))
            )
        else:
            orientations = orientations_qs.annotate(user_can_see_details=Value(True))

        return orientations.order_by("-updated_at", "-created_at", "-pk").select_related(
            "beneficiary", "sender", "service", "service__structure"
        )

    def get_orientations_context(self):
        return {
            "can_view_external_orientations": self.can_view_external,
            "orientations": self.get_orientations(),
        }

    def get_context_data(self, **kwargs):
        fallback_back_url = (
            reverse("apply:list_prescriptions") if self.request.from_employer else reverse("job_seekers_views:list")
        )

        return super().get_context_data(**kwargs) | {
            "matomo_custom_title": "Détail candidat",
            "back_url": get_safe_url(self.request, "back_url", fallback_back_url),
            "can_view_personal_information": can_view_personal_information(self.request, self.object),
            "can_edit_personal_information": can_edit_personal_information(self.request, self.object),
            "services_search_url": build_services_search_url(self.request, job_seeker=self.object),
            "show_appointments_tab": bool(self.appointments),
        }


class JobSeekerDetailTabView(BaseJobSeekerDetailView):
    template_name = "job_seekers_views/details.html"

    def get_queryset(self):
        queryset = super().get_queryset()
        if can_fill_pro_support_report(self.request):
            return (
                queryset.with_end_of_journey(siae=self.request.current_organization)
                .with_last_contract_has_pro_support_report(siae=self.request.current_organization)
                .with_last_contract_end_date(siae=self.request.current_organization)
            )
        return queryset.with_end_of_journey()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        geiq_eligibility_diagnosis = None
        if self.request.from_prescriber or not self.request.from_iae_actor:
            geiq_eligibility_diagnosis = (
                GEIQEligibilityDiagnosis.objects.valid_diagnoses_for(
                    self.object,
                    for_geiq=self.request.current_organization if self.request.from_employer else None,
                )
                .prefetch_related("selected_administrative_criteria__administrative_criteria")
                .first()
            )

        iae_eligibility_diagnosis = None
        can_edit_iae_eligibility = False

        if self.request.from_iae_actor:
            iae_eligibility_diagnosis = EligibilityDiagnosis.objects.last_considered_valid(
                self.object,
                for_siae=self.request.current_organization if self.request.from_employer else None,
                prefetch=["selected_administrative_criteria__administrative_criteria"],
            )
            if iae_eligibility_diagnosis:
                # The job_seeker object already contains a lot of information: no need to re-retrieve it
                iae_eligibility_diagnosis.job_seeker = self.object

        if self.request.from_authorized_prescriber and self.approval_missing_or_expired:
            can_edit_iae_eligibility = True

        # Job seeker card banner: the pro support report for the SIAE, a support request for the authorized prescriber.
        contract_end_date = None
        contract_ended = self.object.last_contract_ended_with_valid_approval
        at_end_of_journey = self.object.contract_ending_soon or contract_ended
        create_pro_support_report_url = None
        pro_support_request_mailto = None
        if can_fill_pro_support_report(self.request):
            if at_end_of_journey and not self.object.last_contract_has_pro_support_report:
                contract_end_date = self.object.last_contract_end_date
                create_pro_support_report_url = reverse(
                    "job_seekers_views:create_pro_support_report", kwargs={"public_id": self.object.public_id}
                )
        elif self.request.from_authorized_prescriber and at_end_of_journey:
            if last_contract := self.object.contracts.order_by("-end_date").first():
                contract_end_date = last_contract.end_date
                company_email = last_contract.company.email if last_contract.company else None
                # The job seeker's name is in the mail body: no action when it must stay masked.
                if company_email and context["can_view_personal_information"]:
                    pro_support_request_mailto = _build_pro_support_request_mailto(
                        company_email, self.object.get_full_name(), contract_ended=contract_ended
                    )

        # Unless a report remains to be filled, the latest report the user can view replaces this banner.
        pro_support_report = None
        if not create_pro_support_report_url:
            pro_support_reports = self.object.pro_support_reports.select_related("company").order_by("-created_at")
            if self.request.from_employer:
                pro_support_reports = pro_support_reports.filter(company=self.request.current_organization)
            elif contract_end_date:
                # The job seeker is at the end of their last contract: a report on a previous contract,
                # or on a previous end date of this contract, would hide the request for a new report.
                pro_support_reports = pro_support_reports.filter(contract=last_contract).covering_contract_end_date()
            pro_support_report = pro_support_reports.first()
            if pro_support_report and not can_view_pro_support_report(self.request, pro_support_report):
                pro_support_report = None

        return context | {
            "approval": self.approval,
            "approval_missing_or_expired": self.approval_missing_or_expired,
            "contract_end_date": contract_end_date,
            "contract_ended": contract_ended,
            "create_pro_support_report_url": create_pro_support_report_url,
            "pro_support_request_mailto": pro_support_request_mailto,
            "pro_support_report": pro_support_report,
            "fiche_banner_extra_id": f"fin-de-contrat-fiche-{self.object.public_id}",
            "geiq_eligibility_diagnosis": geiq_eligibility_diagnosis,
            "iae_eligibility_diagnosis": iae_eligibility_diagnosis,
            "can_edit_iae_eligibility": can_edit_iae_eligibility,
            "immersion_convention_url": immersion_convention_url(),
            "immersion_search_url": immersion_search_url(self.object),
            "last_user_assignment": get_last_assignment(self.request, self.object),
        }


class JobApplicationTabView(BaseJobSeekerDetailView):
    template_name = "job_seekers_views/job_applications.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | self.get_job_applications_context()


class ContractsTabView(BaseJobSeekerDetailView):
    template_name = "job_seekers_views/contracts.html"

    def test_func(self):
        return self.request.from_authorized_prescriber or (
            self.request.from_employer and self.request.current_organization.is_subject_to_iae_rules
        )

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | self.get_contracts_context()


class AdvisorsTabView(BaseJobSeekerDetailView):
    queryset = (
        User.objects.select_related("jobseeker_profile")
        .filter(kind=UserKind.JOB_SEEKER)
        .with_advisors_count(active=True)
        .with_advisors_count(active=False)
    )
    template_name = "job_seekers_views/advisors.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | self.get_assignments_context()


class OrientationsTabView(BaseJobSeekerDetailView):
    template_name = "job_seekers_views/orientations.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | self.get_orientations_context()


class AppointmentsTabView(BaseJobSeekerDetailView):
    template_name = "job_seekers_views/appointments.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {"appointments": self.appointments}


class NewJobSeekerDetailView(BaseJobSeekerDetailView):
    queryset = (
        User.objects.select_related("jobseeker_profile")
        .filter(kind=UserKind.JOB_SEEKER)
        .with_advisors_count(active=True)
        .with_advisors_count(active=False)
    )

    @property
    def active_tab(self):
        active_tab = self.request.GET.get("tab")
        if active_tab in ["job", "diagnosis", "assignments", "informations"]:
            return active_tab
        return "job"

    def get_template_names(self):
        htmx_templates = {
            "job": "job_seekers_views/includes/job_tab.html",
            "diagnosis": "job_seekers_views/includes/diagnosis_tab.html",
            "assignments": "job_seekers_views/includes/assignments_tab.html",
            "informations": "job_seekers_views/includes/informations_tab.html",
        }
        return [self.request.htmx and htmx_templates.get(self.active_tab) or "job_seekers_views/new_details.html"]

    def get_job_tab_context(self, context):
        # Approval-related context
        job_tab_context = {
            "can_view_approval_details": bool(
                self.approval and can_view_approval_details(self.request, self.approval)
            ),
        }

        # Contracts-related context
        latest_contract = context["latest_contract"]
        if context["can_view_contracts"] and latest_contract:
            latest_contract.display_details = True
            if latest_contract.has_ended and latest_contract.end_date:
                SIX_MONTHS_AGO = timezone.localdate() - relativedelta(months=6)
                latest_contract.display_details = SIX_MONTHS_AGO < latest_contract.end_date
            if latest_contract.display_details:
                latest_contract.job = getattr(
                    JobApplication.objects.accepted()
                    .select_related("hired_job")
                    .filter(job_seeker=self.object, to_company=latest_contract.company)
                    .order_by("-hiring_start_at")
                    .first(),
                    "hired_job",
                    None,
                )
        job_tab_context |= {
            "latest_contract": latest_contract,
        }

        # Job applications-related context
        job_tab_context |= self.get_job_applications_context()

        return job_tab_context

    def get_diagnosis_tab_context(self, context):
        # Pro support report
        latest_contract = context["latest_contract"]
        pro_support_report = context["pro_support_report"]
        # If no report has been filled yet for the latest contract, retrieve the last report
        if not pro_support_report:
            pro_support_report_qs = ProSupportReport.objects.filter(job_seeker=self.object).order_by(
                "-contract_end_date"
            )
            if self.request.from_employer and self.request.current_organization.is_subject_to_iae_rules:
                pro_support_report_qs = pro_support_report_qs.filter(company=self.request.current_organization)
            pro_support_report = pro_support_report_qs.first()
        # Check if the contract related to the report is finished or not for display purposes.
        if pro_support_report:
            pro_support_report.contract_has_ended = pro_support_report.contract_end_date < timezone.localdate()

        # Retrieve company email if possible for authorized prescriber to ask them to fill a report
        pro_support_request_mailto = ""
        if latest_contract:
            company_email = latest_contract.company.email if latest_contract.company else None
            if company_email:
                pro_support_request_mailto = _build_pro_support_request_mailto(
                    company_email, self.object.get_full_name(), contract_ended=latest_contract.has_ended
                )

        diagnosis_tab_context = {
            "pro_support_request_mailto": pro_support_request_mailto,
            "pro_support_report": pro_support_report,
            "can_view_report": bool(
                pro_support_report and can_view_pro_support_report(self.request, pro_support_report)
            ),
        }

        # GEIQ
        geiq_eligibility_diagnosis = None
        if self.request.from_prescriber or not self.request.from_iae_actor:
            geiq_eligibility_diagnosis = (
                GEIQEligibilityDiagnosis.objects.valid_diagnoses_for(
                    self.object,
                    for_geiq=self.request.current_organization if self.request.from_employer else None,
                )
                .prefetch_related("selected_administrative_criteria__administrative_criteria")
                .first()
            )
        diagnosis_tab_context |= {"geiq_eligibility_diagnosis": geiq_eligibility_diagnosis}

        # Orientations
        diagnosis_tab_context |= {"orientations": self.get_orientations()}

        return diagnosis_tab_context

    def get_assignments_tab_context(self):
        return self.get_assignments_context() | {
            "appointments": self.appointments,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        iae_eligibility_diagnosis = None
        can_edit_iae_eligibility = False
        can_validate_iae_eligibility = False

        if self.request.from_iae_actor:
            iae_eligibility_diagnosis = EligibilityDiagnosis.objects.last_considered_valid(
                self.object,
                for_siae=self.request.current_organization if self.request.from_employer else None,
                prefetch=["selected_administrative_criteria__administrative_criteria"],
            )
            if iae_eligibility_diagnosis:
                # The job_seeker object already contains a lot of information: no need to re-retrieve it
                iae_eligibility_diagnosis.job_seeker = self.object
                can_edit_iae_eligibility = self.request.from_authorized_prescriber and self.approval_missing_or_expired
            else:
                can_validate_iae_eligibility = self.request.from_authorized_prescriber

        # We need the latest contract to decide whether to display some alerts
        # or not in the navbar, so might as well fetch all the contracts now.
        contracts = []
        latest_contract = None
        can_view_contracts = False
        pro_support_report = None
        can_view_report = False
        can_fill_report = False
        can_ask_for_report = False
        if self.request.from_iae_actor and (self.request.from_authorized_prescriber or self.request.from_employer):
            contracts = list(self.get_contracts())
            can_view_contracts = True
            if self.request.from_authorized_prescriber:
                latest_contract = contracts[0] if contracts else None
            elif self.request.from_employer:
                company_contracts = [c for c in contracts if c.company == self.request.current_organization]
                # If the employer doesn't have any ongoing contract with
                # the job seeker, we only keep their company's contracts.
                if all(c.has_ended for c in company_contracts):
                    contracts = company_contracts
                latest_contract = next(
                    filter(lambda c: c.company == self.request.current_organization, contracts), None
                )

            # Check if a pro support report has been filled for the latest contract if need be.
            # If not, a banner will be displayed for authorized prescribers and the employer.
            if latest_contract:
                if (
                    self.approval and self.approval.is_valid and latest_contract.has_ended
                ) or latest_contract.ends_soon:
                    pro_support_report = (
                        ProSupportReport.objects.covering_contract_end_date()
                        .filter(job_seeker=self.object, contract=latest_contract)
                        .order_by("-contract_end_date")
                        .first()
                    )
                    if pro_support_report:
                        can_view_report = can_view_pro_support_report(self.request, pro_support_report)
                    else:
                        can_fill_report = bool(self.request.from_employer and latest_contract.end_date)
                        can_ask_for_report = bool(self.request.from_authorized_prescriber and latest_contract.end_date)

        # If `latest_contract` is None but the job seeker has a valid approval,
        # we need to figure out if the job seeker has been hired elsewhere.
        # We consider the job seeker has no ongoing contract if their last accepted job application
        # is more than 2 months old and no contract has been received from the ASP.
        planned_hiring_date = None
        if self.approval and self.approval.is_valid and not latest_contract:
            two_months_ago = timezone.now() - relativedelta(months=2)
            most_recently_accepted_jobapp = (
                self.object.job_applications.accepted()
                .with_accepted_at()
                .filter(approval=self.approval, accepted_at__gte=two_months_ago)
                .order_by("-accepted_at")
                .first()
            )
            planned_hiring_date = getattr(most_recently_accepted_jobapp, "hiring_start_at", None)
        next_contract_started = planned_hiring_date and planned_hiring_date <= timezone.localdate()

        # Check if the approval should be suspended or prolonged.
        pending_prolongation_request = None
        user_should_suspend_approval = False
        user_should_prolong_approval = False
        approval_contract_gap_display = ""
        if self.approval:
            # Check if there is any pending prolongation request to handle for the authorized prescriber.
            if self.request.from_authorized_prescriber:
                pending_prolongation_request = self.approval.pending_prolongation_request()
                # Reset pending prolongation request to None if the prescriber organization is different.
                if (
                    pending_prolongation_request
                    and pending_prolongation_request.prescriber_organization_id != self.request.current_organization.pk
                ):
                    pending_prolongation_request = None
            if latest_contract:
                # If the latest contract has ended and another contract has not
                # yet began, the approval should be suspended if not already.
                if latest_contract.has_ended and not next_contract_started:
                    user_should_suspend_approval = (
                        self.request.from_employer
                        and self.approval.can_be_suspended_by_siae(self.request.current_organization)
                    ) or (
                        is_ft_prescriber_and_allowed_to_suspend(self.request, self.approval)
                        and self.approval.can_be_suspended
                    )
                # If the approval is set to expire before the contract's end,
                # a prolongation of the approval should be suggested.
                elif (
                    self.approval.expires_soon
                    and latest_contract.end_date
                    and self.approval.end_at < latest_contract.end_date
                ):
                    user_should_prolong_approval = self.request.from_employer and self.approval.can_be_prolonged
                    if user_should_prolong_approval:
                        approval_contract_gap_display = get_human_readable_estimate(
                            get_timedelta(self.approval.end_at, latest_contract.end_date)
                        ).lower()
            # If there is no hiring date in sight or the next contract hasn't
            # started yet, the approval should be suspended if possible.
            elif not next_contract_started:
                user_should_suspend_approval = (
                    self.request.from_employer
                    and self.approval.can_be_suspended_by_siae(self.request.current_organization)
                ) or (
                    is_ft_prescriber_and_allowed_to_suspend(self.request, self.approval)
                    and self.approval.can_be_suspended
                )

        context |= {
            "active_tab": self.active_tab,
            "approval": self.approval,
            "ApprovalStatus": ApprovalStatus,
            "can_view_contracts": can_view_contracts,
            "contracts": contracts,
            "latest_contract": latest_contract,
            "can_edit_iae_eligibility": can_edit_iae_eligibility,
            "can_validate_iae_eligibility": can_validate_iae_eligibility,
            "iae_eligibility_diagnosis": iae_eligibility_diagnosis,
            "planned_hiring_date": planned_hiring_date,
            "pro_support_report": pro_support_report,
            "can_view_report": can_view_report,
            "can_fill_report": can_fill_report,
            "can_ask_for_report": can_ask_for_report,
            "pending_prolongation_request": pending_prolongation_request,
            "user_should_suspend_approval": user_should_suspend_approval,
            "user_should_prolong_approval": user_should_prolong_approval,
            "approval_contract_gap_display": approval_contract_gap_display,
        }

        if self.active_tab == "job":
            context |= self.get_job_tab_context(context)
        elif self.active_tab == "diagnosis":
            context |= self.get_diagnosis_tab_context(context)
        elif self.active_tab == "assignments":
            context |= self.get_assignments_tab_context()

        return context


@readonly_view
@check_request(lambda request: request.from_prescriber or request.from_employer)
def appointment_details(
    request, public_id, rdv_insertion_id, template_name="job_seekers_views/appointment_details.html"
):
    job_seeker = get_object_or_404(User, kind=UserKind.JOB_SEEKER, public_id=public_id)
    appointment = next(
        (a for a in _get_job_seeker_appointments(request, job_seeker) if a.rdv_insertion_id == rdv_insertion_id), None
    )
    if appointment is None:
        raise Http404
    context = {
        "job_seeker": job_seeker,
        "appointment": appointment,
        "back_url": get_safe_url(
            request, "back_url", fallback_url=reverse("job_seekers_views:appointments", args=(public_id,))
        ),
        "matomo_custom_title": "Détail d’un rendez-vous",
    }
    return render(request, template_name, context)


def _get_job_seeker_appointments(request, job_seeker):
    """Appointments the user can see, from rdv-insertion and the invitation experiment, most recent first."""
    if can_view_external_actions(job_seeker, request):
        api_appointments = JobSeekerAppointmentData.list_from_api(rdv_insertion.get_follow_ups(job_seeker))
        stored_participations = job_seeker.rdvi_participations.all()
    elif request.from_employer:
        api_appointments = []
        stored_participations = job_seeker.rdvi_participations.filter(
            appointment__company=request.current_organization
        )
    else:
        return []
    stored_participations = stored_participations.select_related("appointment__company", "appointment__location")
    stored_appointments = [JobSeekerAppointmentData.from_stored_participation(p) for p in stored_participations]
    return sorted(api_appointments + stored_appointments, key=lambda a: a.start_at, reverse=True)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(lambda request: request.from_prescriber or request.from_employer)
def create_or_edit_assignment(
    request, public_id, assignment_pk=None, template_name="job_seekers_views/assignment_edit.html"
):
    job_seeker = get_object_or_404(User, public_id=public_id, kind=UserKind.JOB_SEEKER)
    prescriber_organization = request.current_organization if request.from_prescriber else None
    company = request.current_organization if request.from_employer else None
    back_url = get_safe_url(request, "back_url", fallback_url=reverse("job_seekers_views:details", args=(public_id,)))
    active_assignment = get_last_assignment(request, job_seeker, archived=False)

    if assignment_pk:
        assignment = get_object_or_404(
            JobSeekerAssignment, pk=assignment_pk, job_seeker=job_seeker, professional=request.user
        )
        # Cannot edit an assignment from another organization
        if assignment.organization and assignment.organization != request.current_organization:
            raise PermissionDenied
    else:
        # Cannot create an assignment if the current assignment has not ended
        # Instead, redirect to the active assignment edition view
        if active_assignment:
            return HttpResponseRedirect(
                reverse(
                    "job_seekers_views:edit_assignment",
                    kwargs={"public_id": public_id, "assignment_pk": active_assignment.pk},
                    query={"back_url": back_url},
                )
            )
        assignment = JobSeekerAssignment(
            job_seeker=job_seeker,
            professional=request.user,
            prescriber_organization=prescriber_organization,
            company=company,
            last_action_kind=ActionKind.SELF_ASSIGN,
        )

    active_assignment_exists = active_assignment and active_assignment != assignment
    if request.method == "POST":
        form = JobSeekerAssignmentForm(
            data=request.POST, instance=assignment, active_assignment_exists=active_assignment_exists
        )
        if form.is_valid():
            form.save()
            return HttpResponseRedirect(reverse("job_seekers_views:advisors", args=(public_id,)))
    else:
        form = JobSeekerAssignmentForm(instance=assignment, active_assignment_exists=active_assignment_exists)

    assignment_exists = assignment.pk and not assignment.assigned_to_unknown_advisor
    context = {
        "form": form,
        "job_seeker": job_seeker,
        "assignment": assignment if assignment_exists else None,
        "back_url": back_url,
        "assignment_exists": assignment_exists,
        "can_view_personal_information": can_view_personal_information(request, job_seeker),
        "services_search_url": build_services_search_url(request, job_seeker),
        "matomo_custom_title": f"{'Modification' if assignment_exists else 'Création'} accompagnement",
    }

    return render(request, template_name, context)


def _get_pro_support_report_to_fill(request, public_id):
    job_seeker = get_object_or_404(
        User.objects.at_end_of_journey(siae=request.current_organization),
        public_id=public_id,
        kind=UserKind.JOB_SEEKER,
    )
    last_contract = (
        job_seeker.contracts.filter(company=request.current_organization).order_by("-start_date", "-pk").first()
    )
    if last_contract.pro_support_reports.covering_contract_end_date().exists():
        raise Http404
    return ProSupportReport(
        job_seeker=job_seeker,
        company=request.current_organization,
        author=request.user,
        contract=last_contract,
        contract_end_date=last_contract.end_date,
    )


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(can_fill_pro_support_report)
def create_pro_support_report(request, public_id, template_name="job_seekers_views/pro_support_report_create.html"):
    report = _get_pro_support_report_to_fill(request, public_id)
    back_url = get_safe_url(request, "back_url", fallback_url=reverse("job_seekers_views:details", args=(public_id,)))

    form = ProSupportReportForm(
        request.path,
        data=request.POST or None,
        initial={"has_solution": request.GET.get("has_solution")},
        instance=report,
    )
    if request.method == "POST" and form.is_valid():
        report = form.save()

        # Sync job seeker assignment
        JobSeekerAssignment.objects.upsert_assignment(
            report.job_seeker, request.user, request.current_organization, ActionKind.FILL_REPORT
        )

        if prescriber := form.cleaned_data["prescriber"]:
            organization = form.cleaned_data["organization"]
            report.notify_prescriber(prescriber, organization, form.cleaned_data["source"])
            messages.success(
                request,
                f"Bilan envoyé||Bilan envoyé à {prescriber.get_full_name()}, de {organization.display_name}.",
                extra_tags="toast",
            )
        else:
            messages.success(
                request,
                "Bilan enregistré||Bilan enregistré dans le dossier du salarié et n’a été envoyé à personne.",
                extra_tags="toast",
            )
        return HttpResponseRedirect(back_url)

    context = {
        "form": form,
        "job_seeker": report.job_seeker,
        "last_contract": report.contract,
        "back_url": back_url,
        "can_view_personal_information": can_view_personal_information(request, report.job_seeker),
        "services_search_url": build_services_search_url(request, report.job_seeker),
        "matomo_custom_title": "Bilan d’accompagnement",
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["POST"])
@check_request(can_fill_pro_support_report)
def reload_pro_support_report_recipient(
    request, public_id, template_name="job_seekers_views/includes/pro_support_report_recipient.html"
):
    report = _get_pro_support_report_to_fill(request, public_id)
    form = ProSupportReportForm(
        reverse("job_seekers_views:create_pro_support_report", args=(public_id,)), data=request.POST, instance=report
    )
    form.is_valid()
    # Only the checked email is reported, the employer has not sent the report yet.
    for field_name in ["prescriber_organization", "no_known_prescriber", "displayed_recipient"]:
        form.errors.pop(field_name, None)
    context = {
        "form": form,
        "job_seeker": report.job_seeker,
        "can_view_personal_information": can_view_personal_information(request, report.job_seeker),
    }
    return render(request, template_name, context)


@readonly_view
@check_request(lambda request: request.from_prescriber or request.from_employer)
def pro_support_report(request, public_id, template_name="job_seekers_views/pro_support_report.html"):
    report = get_object_or_404(
        ProSupportReport.objects.select_related(
            "job_seeker", "company", "author", "contract", "notified_prescriber_organization"
        ),
        public_id=public_id,
    )
    if not can_view_pro_support_report(request, report):
        # The notified prescriber may be logged in with another of their organizations.
        if (
            report.notified_prescriber_organization in request.organizations
            and report.notified_prescriber_organization != request.current_organization
        ):
            return render(
                request,
                "job_seekers_views/pro_support_report_switch_organization.html",
                {
                    "organization": report.notified_prescriber_organization,
                    "back_url": get_safe_url(request, "back_url", fallback_url=reverse("dashboard:index")),
                    "matomo_custom_title": "Bilan d’accompagnement",
                },
            )
        raise Http404
    context = {
        "report": report,
        "contract_has_ended": report.contract_end_date < timezone.localdate(),
        "back_url": get_safe_url(
            request,
            "back_url",
            fallback_url=reverse("job_seekers_views:details", args=(report.job_seeker.public_id,)),
        ),
        "matomo_custom_title": "Bilan d’accompagnement",
    }
    return render(request, template_name, context)


@http_methods(db_write=["POST"])
@check_request(lambda request: request.from_prescriber or request.from_employer)
def archive_assignment(request, public_id, assignment_pk):
    next_url = get_safe_url(request, "back_url", fallback_url=reverse("job_seekers_views:advisors", args=(public_id,)))
    job_seeker = get_object_or_404(User.objects.filter(kind=UserKind.JOB_SEEKER), public_id=public_id)
    assignment = get_object_or_404(
        JobSeekerAssignment,
        pk=assignment_pk,
        job_seeker=job_seeker,
        professional=request.user,
    )

    # Cannot archive an assignment from another organization
    if assignment.organization and assignment.organization != request.current_organization:
        raise PermissionDenied

    if assignment.is_active:
        assignment.ended_at = timezone.now()
        assignment.end_reason = AssignmentEndReason.MANUAL
        assignment.save(update_fields=["updated_at", "ended_at", "end_reason"])
        messages.success(request, "Accompagnement archivé", extra_tags="toast")

    return HttpResponseRedirect(next_url)


def can_view_external_actions(job_seeker, request):
    """
    An external action refers to an action made for a job seeker by a professional
    from an organization other than `request.current_organization`, such as a job
    application or an orientation.
    Authorized prescribers who have been involved with the job seeker as an advisor
    or by prolonging their approval can view these actions, but do not gain access
    to their details however.
    """
    if not request.from_authorized_prescriber:
        return False

    org = request.current_organization

    if job_seeker.approvals.valid().filter(eligibility_diagnosis__author_prescriber_organization=org).exists():
        return True

    threshold = timezone.localtime() - settings.JOB_APPLICATIONS_SHOW_EXTERNAL_PERIOD

    return (
        ProlongationRequest.objects.filter(
            prescriber_organization=org,
            approval__user=job_seeker,
            status=ProlongationRequestStatus.GRANTED,
            created_at__gte=threshold,
        ).exists()
        or JobSeekerAssignment.objects.filter(
            job_seeker=job_seeker,
            prescriber_organization=org,
            last_action_at__gte=threshold,
        )
        .exclude(
            # Just creating a job seeker account is not enough to see
            # their job applications.
            last_action_kind=ActionKind.CREATE,
        )
        .exists()
    )


@http_methods(db_write=["POST"])
@check_request(lambda request: request.from_authorized_prescriber)
@with_triggers_context
def switch_stalled_status(request, public_id):
    job_seeker = get_object_or_404(
        User.objects.filter(kind=UserKind.JOB_SEEKER, jobseeker_profile__is_stalled=True).select_related(
            "jobseeker_profile"
        ),
        public_id=public_id,
    )

    form = SwitchStalledStatusForm(data=request.POST, instance=job_seeker.jobseeker_profile)
    if form.is_valid() and form.has_changed():
        form.save()
        messages.success(request, "Modification réussie", extra_tags="toast")
    else:
        messages.error(request, "Modification impossible", extra_tags="toast")
    return HttpResponseRedirect(get_safe_url(request, "back_url", fallback_url=reverse("job_seekers_views:list")))


PRO_SUPPORT_REQUEST_EMAIL_SUBJECT = "Demande de bilan d’accompagnement en fin de contrat de travail d’insertion"
PRO_SUPPORT_REQUEST_CONTRACT_ENDING_SOON = (
    "{job_seeker_full_name} arrive bientôt en fin de contrat de travail d’insertion."
)
PRO_SUPPORT_REQUEST_CONTRACT_ENDED = (
    "Le contrat de travail d’insertion de {job_seeker_full_name} a pris fin et son PASS IAE est encore valide."
)
# Use non-breaking spaces to avoid mail user agent to trim leading spaces.
PRO_SUPPORT_REQUEST_EMAIL_BODY = """\
    Bonjour,

{situation}

Pour préparer la suite de son accompagnement, pouvez-vous me partager les éléments utiles : ce qui a été travaillé, les freins encore présents et votre préconisation pour la suite ?

On peut aussi s’appeler si c’est plus simple.

Merci.
"""  # noqa: E501 # Line too long


def _pro_support_request_company_email():
    # Contracts are the most precise, but they are delayed. Fallback to job applications if needs be.
    return Coalesce(
        Subquery(
            Contract.objects.filter(job_seeker=OuterRef("pk"), company__isnull=False)
            .exclude(company__email="")
            .order_by(F("start_date").desc())
            .values("company__email")[:1]
        ),
        Subquery(
            JobApplication.objects.accepted()
            .filter(job_seeker=OuterRef("pk"))
            .exclude(to_company__email="")
            .order_by(F("hiring_start_at").desc(nulls_last=True))
            .values("to_company__email")[:1]
        ),
    )


def _build_pro_support_request_mailto(to_email, job_seeker_full_name, contract_ended=False):
    # V1 opens a pre-filled mailto to the employing SIAE: no email is
    # sent nor stored server-side.
    situation = PRO_SUPPORT_REQUEST_CONTRACT_ENDED if contract_ended else PRO_SUPPORT_REQUEST_CONTRACT_ENDING_SOON
    query = urllib.parse.urlencode(
        {
            "subject": PRO_SUPPORT_REQUEST_EMAIL_SUBJECT,
            "body": PRO_SUPPORT_REQUEST_EMAIL_BODY.format(
                situation=situation.format(job_seeker_full_name=job_seeker_full_name)
            ),
        },
        quote_via=urllib.parse.quote,
    )
    return f"mailto:{to_email}?{query}"


@readonly_view
@check_request(lambda request: request.from_prescriber or request.from_employer)
def list_job_seekers(request, template_name="job_seekers_views/list.html", list_organization=False):
    if request.from_employer:
        if not list_organization:
            raise PermissionDenied()

        assignments_qs = JobSeekerAssignment.objects.filter(company=request.current_organization)
        user_applications = JobApplication.objects.for_company(request.current_organization).filter(
            job_seeker=OuterRef("pk"),
        )
    else:  # from prescriber
        assignments_qs = JobSeekerAssignment.objects.assigned_to(
            request.user,
            organization=request.current_organization,
            from_all_coworkers=list_organization,
        )
        user_applications = JobApplication.objects.prescriptions_of(request.user, request.current_organization).filter(
            job_seeker=OuterRef("pk")
        )

    job_seekers_ids = assignments_qs.values_list("job_seeker_id", flat=True).distinct()

    subquery_count = Subquery(
        user_applications.values("job_seeker").annotate(count=Count("pk")).values("count"),
        output_field=IntegerField(),
    )
    subquery_last_action_at = Subquery(
        assignments_qs.filter(job_seeker=OuterRef("pk")).order_by("-last_action_at").values("last_action_at")[:1],
        output_field=DateTimeField(),
    )
    subquery_diagnosis = Subquery(
        (
            EligibilityDiagnosis.objects.valid()
            .for_job_seeker_and_siae(job_seeker=OuterRef("pk"), siae=None)
            .values("id")[:1]
        ),
        output_field=IntegerField(),
    )
    subquery_active_assignment = Subquery(
        assignments_qs.filter(job_seeker=OuterRef("pk"), professional=request.user, assigned_to_unknown_advisor=False)
        .exclude(prescriber_organization=None, company=None)
        .values("id")[:1],
        output_field=IntegerField(),
    )
    queryset = User.objects.with_advisors_count().filter(kind=UserKind.JOB_SEEKER, pk__in=job_seekers_ids)

    form = FilterForm(
        queryset,
        request.GET,
        request=request,
        from_all_coworkers=list_organization,
    )

    request_from_siae = request.from_iae_actor and request.from_employer
    filters_counter = 0
    end_of_journey_filter_active = False
    show_pro_support_report_status = False
    if form.is_valid():
        queryset = form.filter(queryset)
        filters_counter = form.get_filters_counter()
        end_of_journey_filter_active = bool(
            form.cleaned_data.get("approval_ending_soon")
            or form.cleaned_data.get("contract_ending_soon")
            or form.cleaned_data.get("end_of_journey")
        )
        # Only in the view behind the dashboard tile and the banners, not with the ending soon filters.
        show_pro_support_report_status = request_from_siae and form.cleaned_data.get("end_of_journey")
        if end_of_journey_filter_active and request.from_authorized_prescriber:
            queryset = queryset.with_end_of_journey().annotate(
                pro_support_request_company_email=_pro_support_request_company_email()
            )

    queryset = (
        queryset.annotate(
            full_name=Concat(Lower("last_name"), Value(" "), Lower("first_name")),
            job_applications_nb=Coalesce(subquery_count, 0),
            last_action_at=subquery_last_action_at,
            valid_eligibility_diagnosis=subquery_diagnosis,
            active_assignment=subquery_active_assignment,
        )
        .select_related("jobseeker_profile")
        .prefetch_related(
            "approvals__suspension_set",
            Prefetch(
                "job_seeker_assignments",
                queryset=JobSeekerAssignment.objects.select_related(
                    "professional", "prescriber_organization", "company"
                ).order_by("-last_action_at"),
            ),
        )
    )

    # Authorized prescribers get the same banners, pointing to the support request instead of the pro support report.
    show_end_of_contracts_banner = request_from_siae or request.from_authorized_prescriber

    # Discovery banner: count over the assigned job seekers (unfiltered), only shown when the
    # end-of-journey filter is not active. A SIAE counts its own contracts, a prescriber those of
    # every company.
    contracts_ending_soon_count = last_contract_ended_count = 0
    if show_end_of_contracts_banner and not end_of_journey_filter_active:
        assigned_job_seekers = User.objects.filter(pk__in=assignments_qs.filter(ended_at=None).values("job_seeker"))
        end_of_journey_counts = assigned_job_seekers.with_end_of_journey(
            siae=request.current_organization if request_from_siae else None
        ).aggregate(
            ends_soon=Count("pk", filter=Q(contract_ending_soon=True)),
            # A job seeker still having a contract ending soon is only counted once.
            ended=Count("pk", filter=Q(last_contract_ended_with_valid_approval=True, contract_ending_soon=False)),
        )
        contracts_ending_soon_count = end_of_journey_counts["ends_soon"]
        last_contract_ended_count = end_of_journey_counts["ended"]

    try:
        order = JobSeekerOrder(request.GET.get("order"))
    except ValueError:
        order = JobSeekerOrder.LAST_ACTION_AT_DESC
    if request_from_siae:
        queryset = queryset.with_end_of_journey(
            siae=request.current_organization
        ).with_last_contract_pro_support_report_public_id(siae=request.current_organization)
    if show_pro_support_report_status:
        # The reports still to fill come first, on every page.
        queryset = queryset.order_by(
            IsNull(F("last_contract_pro_support_report_public_id"), True).desc(), *order.order_by
        )
    else:
        queryset = queryset.order_by(*order.order_by)

    page_obj = pager(queryset, request.GET.get("page"), items_per_page=settings.PAGE_SIZE_LARGE)
    has_job_seekers_with_more_actions = False
    for job_seeker in page_obj:
        job_seeker.user_can_view_personal_information = can_view_personal_information(request, job_seeker)
        job_seeker.pro_support_request_mailto = None
        if (
            end_of_journey_filter_active
            and getattr(job_seeker, "pro_support_request_company_email", None)
            # This last condition avoid the job seeker's name to leak
            # to unauthorized users.
            and job_seeker.user_can_view_personal_information
        ):
            job_seeker.pro_support_request_mailto = _build_pro_support_request_mailto(
                job_seeker.pro_support_request_company_email,
                job_seeker.get_full_name(),
                contract_ended=job_seeker.last_contract_ended_with_valid_approval,
            )
        job_seeker.show_create_pro_support_report = (
            request_from_siae
            and (job_seeker.contract_ending_soon or job_seeker.last_contract_ended_with_valid_approval)
            and job_seeker.last_contract_pro_support_report_public_id is None
        )
        job_seeker.show_pro_support_report = (
            request_from_siae and job_seeker.last_contract_pro_support_report_public_id is not None
        )
        job_seeker.show_more_actions = (
            not job_seeker.has_valid_approval
            or job_seeker.jobseeker_profile.is_stalled
            or can_orient_towards_insertion_service(request)
            or bool(job_seeker.pro_support_request_mailto)
            or job_seeker.show_create_pro_support_report
            or job_seeker.show_pro_support_report
        )
        has_job_seekers_with_more_actions = has_job_seekers_with_more_actions or job_seeker.show_more_actions
        job_seeker.services_search_url = build_services_search_url(request, job_seeker)

    context = {
        "back_url": get_safe_url(request, "back_url"),
        "can_orient_towards_insertion_service": can_orient_towards_insertion_service(request),
        "list_organization": list_organization,
        "filters_form": form,
        "filters_counter": filters_counter,
        "has_job_seekers_with_more_actions": has_job_seekers_with_more_actions,
        "order": order,
        "page_obj": page_obj,
        "show_end_of_contracts_banner": show_end_of_contracts_banner,
        "end_of_journey_filter_active": end_of_journey_filter_active,
        "show_pro_support_report_status": show_pro_support_report_status,
        "contracts_ending_soon_count": contracts_ending_soon_count,
        "last_contract_ended_count": last_contract_ended_count,
        "end_of_journey_count": contracts_ending_soon_count + last_contract_ended_count,
        "num_rejected_employee_records": (
            EmployeeRecord.objects.for_company(request.current_organization).filter(status=Status.REJECTED).count()
            if request.from_employer and request.current_organization.can_use_employee_record
            else 0
        ),
    }

    return render(request, "job_seekers_views/includes/list_results.html" if request.htmx else template_name, context)


class GetOrCreateJobSeekerStartView(View):
    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.tunnel = request.GET.get("tunnel")
        if self.tunnel not in ("sender", "hire", "standalone", "orientation"):
            raise Http404
        self.from_url = get_safe_url(request, "from_url")
        if not self.from_url:
            raise Http404

        data = {
            "config": {
                "tunnel": self.tunnel,
                "from_url": self.from_url,
            }
        }

        # apply or hire data
        if self.tunnel == "sender" or self.tunnel == "hire":
            param_key, session_kind, error_message = {
                "sender": ("apply_session_uuid", APPLY_SESSION_KIND, "Session de candidature invalide"),
                "hire": ("hire_session_uuid", HIRE_SESSION_KIND, "Session de déclaration d’embauche invalide"),
            }[self.tunnel]
            session_uuid = request.GET.get(param_key)
            try:
                SessionNamespace(self.request.session, session_kind, session_uuid)
            except SessionNamespaceException:
                raise Http404(error_message)

            apply_data = {"session_uuid": session_uuid}
            try:
                company = get_object_or_404(Company.objects.with_has_active_members(), pk=request.GET.get("company"))
                apply_data["company_pk"] = company.pk
            except ValueError:  # In case the pk isn't an integer
                raise Http404("Aucune entreprise n'a été trouvée")
            data["apply"] = apply_data
        elif self.tunnel == "orientation":
            service_uid = request.GET.get("service_uid")
            if not service_uid:
                raise Http404
            data["orientation"] = {"service_uid": service_uid}

        self.job_seeker_session = SessionNamespace.create(request.session, JobSeekerSessionKinds.GET_OR_CREATE, data)

    def dispatch(self, request, *args, **kwargs):
        if not (request.from_employer or request.from_prescriber):
            raise PermissionDenied("Vous n'êtes pas autorisé à rechercher ou créer un compte usager.")

        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        if self.tunnel == "orientation":
            view_name = "job_seekers_views:search_by_email_for_sender"
        elif self.tunnel in ("sender", "standalone"):
            view_name = "job_seekers_views:check_nir_for_sender"
        elif self.tunnel == "hire":
            view_name = "job_seekers_views:check_nir_for_hire"

        return HttpResponseRedirect(reverse(view_name, kwargs={"session_uuid": self.job_seeker_session.name}))


class ExpectedJobSeekerSessionMixin:
    EXPECTED_SESSION_KIND = None

    def __init__(self):
        self.job_seeker_session = None

    def setup(self, request, *args, session_uuid, **kwargs):
        try:
            self.job_seeker_session = SessionNamespace(request.session, self.EXPECTED_SESSION_KIND, session_uuid)
        except SessionNamespaceException:
            raise Http404
        super().setup(request, *args, **kwargs)

    def get_reset_url(self):
        return self.job_seeker_session.get("config", {}).get("from_url") or reverse("dashboard:index")

    def get_back_url(self):
        return None

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "reset_url": self.get_reset_url(),
            "back_url": self.get_back_url(),
        }


class JobSeekerBaseView(ExpectedJobSeekerSessionMixin, TemplateView):
    def __init__(self):
        super().__init__()
        self.company = None
        self.hire_process = None
        self.prescription_process = None
        self.auto_prescription_process = None
        self.standalone_creation = None
        self.is_orientation = False

    def setup(self, request, *args, hire_process=False, **kwargs):
        super().setup(request, *args, **kwargs)
        self.is_orientation = self.job_seeker_session.get("config", {}).get("tunnel") == "orientation"
        if company_pk := self.job_seeker_session.get("apply", {}).get("company_pk"):
            self.company = get_object_or_404(Company.objects.with_has_active_members(), pk=company_pk)
        self.standalone_creation = self.company is None and not self.is_orientation
        self.hire_process = hire_process
        self.prescription_process = (
            not self.hire_process
            and not self.standalone_creation
            and (request.from_prescriber or (request.from_employer and self.company != request.current_organization))
        )
        self.auto_prescription_process = (
            not self.hire_process
            and not self.standalone_creation
            and request.from_employer
            and self.company == request.current_organization
        )

    def get_apply_url(self, view_name, job_seeker):
        return reverse(
            view_name,
            kwargs={"session_uuid": self.job_seeker_session.get("apply")["session_uuid"]},
            query={"job_seeker_public_id": job_seeker.public_id},
        )

    def get_exit_url(self, job_seeker, created=False, active_assignment=None):
        if self.is_orientation:
            service_uid = self.job_seeker_session.get("orientation", {}).get("service_uid")
            return reverse(
                "insertion_views:start_orientation",
                kwargs={"service_uid": service_uid},
                query={"job_seeker_public_id": job_seeker.public_id},
            )
        if self.standalone_creation:
            if created:
                return reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id})
            elif active_assignment and active_assignment.advisor == self.request.user:
                return reverse(
                    "job_seekers_views:edit_assignment",
                    kwargs={"public_id": job_seeker.public_id, "assignment_pk": active_assignment.pk},
                )
            else:
                return reverse("job_seekers_views:create_assignment", kwargs={"public_id": job_seeker.public_id})

        if created and self.hire_process:
            # The job seeker was just created, we don't need to check info if we are hiring
            view_name = "apply:hire_fill_job_seeker_infos"
        elif self.hire_process:
            # Hiring a job seeker that was found but not created: we check info
            view_name = "job_seekers_views:check_job_seeker_info_for_hire"
        elif created:
            # We created a job seeker, and we apply for them
            view_name = "apply:application_jobs"
        else:
            # We found a job seeker to apply for, so we check their info
            view_name = "job_seekers_views:check_job_seeker_info"
        return self.get_apply_url(view_name, job_seeker)

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "company": self.company,
            "hire_process": self.hire_process,
            "prescription_process": self.prescription_process,
            "auto_prescription_process": self.auto_prescription_process,
            "standalone_creation": self.standalone_creation,
        }

    def get_active_assignment(self, job_seeker):
        # Retrieve the previous url: if the user was last on the list view, we only want their own assignments
        from_all_coworkers = self.get_reset_url() == reverse("job_seekers_views:list_organization")
        return get_last_assignment(self.request, job_seeker, from_all_coworkers=from_all_coworkers, archived=False)


class JobSeekerForSenderBaseView(JobSeekerBaseView):
    def __init__(self):
        super().__init__()
        self.sender = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.sender = request.user

    def dispatch(self, request, *args, **kwargs):
        if not (request.from_employer or request.from_prescriber):
            raise PermissionDenied()
        return super().dispatch(request, *args, **kwargs)


@method_decorator(with_triggers_context, name="dispatch")
class CheckNIRForJobSeekerView(JobSeekerBaseView):
    template_name = "job_seekers_views/step_check_job_seeker_nir.html"
    EXPECTED_SESSION_KIND = JobSeekerSessionKinds.CHECK_NIR_JOB_SEEKER

    def __init__(self):
        super().__init__()
        self.job_seeker = None
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.job_seeker = request.user
        self.form = (
            CheckJobSeekerNirForm(job_seeker=self.job_seeker, data=request.POST or None)
            if self.job_seeker.is_job_seeker and not self.job_seeker.jobseeker_profile.nir
            else None
        )

    def dispatch(self, request, *args, **kwargs):
        if not self.job_seeker.is_job_seeker:
            raise PermissionDenied()
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        # The NIR already exists, go to next step
        if self.form is None:
            # get_apply_kwargs requires the job_seeker_session
            next_url = self.get_apply_url("job_seekers_views:check_job_seeker_info", self.job_seeker)
            # TODO(ewen): check_job_seeker_info doesn't use the session yet,
            # so we delete the session here.
            self.job_seeker_session.delete()
            return HttpResponseRedirect(next_url)

        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if self.form is None:
            raise PermissionDenied()
        next_url = self.get_apply_url("job_seekers_views:check_job_seeker_info", self.job_seeker)
        if self.form.is_valid():
            self.job_seeker.jobseeker_profile.nir = self.form.cleaned_data["nir"]
            self.job_seeker.jobseeker_profile.lack_of_nir_reason = ""
            self.job_seeker.jobseeker_profile.save(update_fields=("nir", "lack_of_nir_reason"))
            # TODO(ewen): check_job_seeker_info doesn't use the session yet,
            # so we delete the session here.
            self.job_seeker_session.delete()
            return HttpResponseRedirect(next_url)
        else:
            kwargs["invalid_nir_url"] = next_url

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "preview_mode": False,
        }


class CheckNIRForSenderView(JobSeekerForSenderBaseView):
    template_name = "job_seekers_views/step_check_job_seeker_nir.html"
    EXPECTED_SESSION_KIND = JobSeekerSessionKinds.GET_OR_CREATE

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.form = CheckJobSeekerNirForm(job_seeker=None, data=request.POST or None)

    def search_by_email_url(self, session_uuid):
        view_name = (
            "job_seekers_views:search_by_email_for_hire"
            if self.hire_process
            else "job_seekers_views:search_by_email_for_sender"
        )
        return reverse(view_name, kwargs={"session_uuid": session_uuid})

    def post(self, request, *args, **kwargs):
        context = {}

        if self.form.is_valid():
            job_seeker = self.form.get_job_seeker()

            # No user found with that NIR, save the NIR in the session and redirect to search by e-mail address.
            if not job_seeker:
                self.job_seeker_session.set("profile", {"nir": self.form.cleaned_data["nir"]})
                return HttpResponseRedirect(self.search_by_email_url(self.job_seeker_session.name))

            active_assignment = self.get_active_assignment(job_seeker)

            # The NIR we found is correct
            if self.form.data.get("confirm"):
                return HttpResponseRedirect(self.get_exit_url(job_seeker, active_assignment=active_assignment))

            context = {
                # Ask the sender to confirm the NIR we found is associated to the correct user
                "preview_mode": bool(self.form.data.get("preview")),
                "job_seeker": job_seeker,
                "can_view_personal_information": can_view_personal_information(self.request, job_seeker),
                "active_assignment": active_assignment,
            }
        else:
            # Require at least one attempt with an invalid NIR to access the search by email feature.
            # The goal is to prevent users from skipping the search by NIR and creating duplicates.
            context["invalid_nir_url"] = self.search_by_email_url(self.job_seeker_session.name)

        return self.render_to_response(self.get_context_data(**kwargs) | context)

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "job_seeker": None,
            "preview_mode": False,
        }


@method_decorator(with_triggers_context, name="dispatch")
class SearchByEmailForSenderView(JobSeekerForSenderBaseView):
    template_name = "job_seekers_views/step_search_job_seeker_by_email.html"
    EXPECTED_SESSION_KIND = JobSeekerSessionKinds.GET_OR_CREATE

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.form = JobSeekerExistsForm(initial=self.job_seeker_session.get("user", {}), data=request.POST or None)

    def _can_add_nir(self, job_seeker):
        return (self.request.from_authorized_prescriber or self.request.from_employer) and (
            job_seeker and not job_seeker.jobseeker_profile.nir
        )

    def post(self, request, *args, **kwargs):
        can_add_nir = False
        preview_mode = False
        job_seeker = None
        active_assignment = None

        if self.form.is_valid():
            job_seeker = self.form.get_user()
            nir = self.job_seeker_session.get("profile", {}).get("nir")
            can_add_nir = nir and self._can_add_nir(job_seeker)

            # No user found with that email, redirect to create a new account.
            if not job_seeker:
                self.job_seeker_session.set(
                    "user", self.job_seeker_session.get("user", {}) | {"email": self.form.cleaned_data["email"]}
                )
                if self.hire_process:
                    view_name = "job_seekers_views:create_job_seeker_step_1_for_hire"
                elif self.is_orientation:
                    view_name = "job_seekers_views:create_job_seeker_step_1_for_orientation"
                else:
                    view_name = "job_seekers_views:create_job_seeker_step_1_for_sender"

                return HttpResponseRedirect(reverse(view_name, kwargs={"session_uuid": self.job_seeker_session.name}))

            active_assignment = self.get_active_assignment(job_seeker)

            # Ask the sender to confirm the email we found is associated to the correct user
            if self.form.data.get("preview"):
                preview_mode = True

            # The email we found is correct
            if self.form.data.get("confirm"):
                if not can_add_nir:
                    return HttpResponseRedirect(self.get_exit_url(job_seeker, active_assignment=active_assignment))

                if JobSeekerProfile.objects.filter(nir=nir).exclude(pk=job_seeker.jobseeker_profile.pk).exists():
                    msg = format_html(
                        "Le<b> numéro de sécurité sociale</b> renseigné ({}) est "
                        "déjà utilisé par un autre usager sur la Plateforme.<br>"
                        "Merci de renseigner <b>le numéro personnel et unique</b> "
                        "de l’usager pour lequel vous souhaitez postuler.",
                        nir,
                    )
                    messages.warning(request, msg)
                    logger.exception("step_job_seeker: error when saving job_seeker=%s", job_seeker)
                else:
                    job_seeker.jobseeker_profile.nir = nir
                    job_seeker.jobseeker_profile.lack_of_nir_reason = ""
                    job_seeker.jobseeker_profile.save(update_fields=["nir", "lack_of_nir_reason"])
                    return HttpResponseRedirect(self.get_exit_url(job_seeker, active_assignment=active_assignment))

        return self.render_to_response(
            self.get_context_data(**kwargs)
            | {
                "can_add_nir": can_add_nir,
                "preview_mode": preview_mode,
                "job_seeker": job_seeker,
                "can_view_personal_information": job_seeker and can_view_personal_information(request, job_seeker),
                "active_assignment": active_assignment,
            }
        )

    def get_template_names(self):
        if self.is_orientation:
            return ["job_seekers_views/create_job_seeker_for_orientation/search_by_email.html"]
        return super().get_template_names()

    def get_back_url(self):
        if self.is_orientation:
            service_uid = self.job_seeker_session.get("orientation", {}).get("service_uid")
            return reverse(
                "insertion_views:orientation_select_job_seeker",
                kwargs={"service_uid": service_uid},
            )
        view_name = (
            "job_seekers_views:check_nir_for_hire" if self.hire_process else "job_seekers_views:check_nir_for_sender"
        )
        return reverse(view_name, kwargs={"session_uuid": self.job_seeker_session.name})

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "nir": self.job_seeker_session.get("profile", {}).get("nir"),
            "preview_mode": False,
        }


class CreateJobSeekerForSenderBaseView(JobSeekerForSenderBaseView):
    EXPECTED_SESSION_KIND = JobSeekerSessionKinds.GET_OR_CREATE

    def __init__(self):
        super().__init__()
        self.job_seeker_session = None

    def get_back_url(self):
        view_name = self.previous_hire_url if self.hire_process else self.previous_apply_url
        return reverse(
            view_name,
            kwargs={"session_uuid": self.job_seeker_session.name},
        )

    def get_next_url(self):
        view_name = self.next_hire_url if self.hire_process else self.next_apply_url
        return reverse(
            view_name,
            kwargs={"session_uuid": self.job_seeker_session.name},
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["update_job_seeker"] = False
        context["readonly_form"] = False
        return context


class CreateJobSeekerStep1ForSenderView(CreateJobSeekerForSenderBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_1.html"
    form_class = CreateOrUpdateJobSeekerStep1Form

    previous_apply_url = "job_seekers_views:search_by_email_for_sender"
    previous_hire_url = "job_seekers_views:search_by_email_for_hire"
    next_apply_url = "job_seekers_views:create_job_seeker_step_2_for_sender"
    next_hire_url = "job_seekers_views:create_job_seeker_step_2_for_hire"

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        session_birthdate = self.job_seeker_session.get("profile", {}).get("birthdate")
        session_nir = self.job_seeker_session.get("profile", {}).get("nir")
        session_lack_of_nir_reason = self.job_seeker_session.get("profile", {}).get("lack_of_nir_reason")
        prefilled_birth_place = self.job_seeker_session.get("profile", {}).get("birth_place")
        prefilled_birth_country = self.job_seeker_session.get("profile", {}).get("birth_country")

        if session_nir:
            birth_city_from_nir, birth_country_from_nir = guess_birth_place_from_nir(session_nir)
            prefilled_birth_place = prefilled_birth_place or birth_city_from_nir
            prefilled_birth_country = prefilled_birth_country or birth_country_from_nir

        self.form = self.form_class(
            data=request.POST or None,
            initial=self.job_seeker_session.get("user", {})
            | {
                "birthdate": session_birthdate,
                "nir": session_nir,
                "lack_of_nir_reason": session_lack_of_nir_reason,
                "birth_place": prefilled_birth_place,
                "birth_country": prefilled_birth_country,
            },
        )

    def post(self, request, *args, **kwargs):
        context = self.get_context_data(**kwargs)
        if self.form.is_valid():
            existing_job_seeker = User.objects.filter(
                kind=UserKind.JOB_SEEKER,
                jobseeker_profile__birthdate=self.form.cleaned_data["birthdate"],
                first_name__unaccent__iexact=self.form.cleaned_data["first_name"],
                last_name__unaccent__iexact=self.form.cleaned_data["last_name"],
            ).first()
            if existing_job_seeker:
                # If an existing job seeker matches the info, block its creation
                redacted_existing_email = redact_email_address(existing_job_seeker.email)
                context["job_seeker_already_exists"] = True
                context["redacted_existing_email"] = redacted_existing_email
                context["support_subject"] = "Utilisateur existant"
                context["support_description"] = dedent(f"""
                Bonjour,

                J’essaye de créer un compte pour un usager qui semble
                déjà exister en base de donnée avec l’identifiant
                **{existing_job_seeker.pk}**.

                Cependant l’usager face à moi ne connaît pas l’adresse
                email liée à ce compte.
                """)
            else:
                self.job_seeker_session.set(
                    "user",
                    self.job_seeker_session.get("user", {}) | self.form.cleaned_data_without_profile_fields,
                )
                self.job_seeker_session.set(
                    "profile",
                    self.job_seeker_session.get("profile", {}) | self.form.cleaned_data_from_profile_fields,
                )
                return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "job_seeker_already_exists": False,
            "form": self.form,
            "matomo_form_name": "apply-create-job-seeker-identity",
            "progress": "20",
        }


class CreateJobSeekerStep2ForSenderView(CreateJobSeekerForSenderBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_2.html"

    previous_apply_url = "job_seekers_views:create_job_seeker_step_1_for_sender"
    previous_hire_url = "job_seekers_views:create_job_seeker_step_1_for_hire"
    next_apply_url = "job_seekers_views:create_job_seeker_step_3_for_sender"
    next_hire_url = "job_seekers_views:create_job_seeker_step_3_for_hire"

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.form = CreateOrUpdateJobSeekerStep2Form(
            data=request.POST or None, initial=self.job_seeker_session.get("user", {})
        )

    def post(self, request, *args, **kwargs):
        if self.form.is_valid():
            self.job_seeker_session.set("user", self.job_seeker_session.get("user") | self.form.cleaned_data)
            return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "progress": "40",
        }


class CreateJobSeekerStep3ForSenderView(CreateJobSeekerForSenderBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_3.html"

    previous_apply_url = "job_seekers_views:create_job_seeker_step_2_for_sender"
    previous_hire_url = "job_seekers_views:create_job_seeker_step_2_for_hire"
    next_apply_url = "job_seekers_views:create_job_seeker_step_end_for_sender"
    next_hire_url = "job_seekers_views:create_job_seeker_step_end_for_hire"

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.form = CreateOrUpdateJobSeekerStep3Form(
            data=request.POST or None,
            initial=self.job_seeker_session.get("profile", {}),
        )

    def post(self, request, *args, **kwargs):
        if self.form.is_valid():
            self.job_seeker_session.set("profile", self.job_seeker_session.get("profile", {}) | self.form.cleaned_data)
            return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "progress": "60",
        }


@method_decorator(with_triggers_context, name="dispatch")
class CreateJobSeekerStepEndForSenderView(CreateJobSeekerForSenderBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_end.html"

    previous_apply_url = "job_seekers_views:create_job_seeker_step_3_for_sender"
    previous_hire_url = "job_seekers_views:create_job_seeker_step_3_for_hire"
    next_apply_url = "apply:application_jobs"
    next_hire_url = None  # Depends on GEIQ/non-GEIQ

    def __init__(self):
        super().__init__()
        self.profile = None

    def _get_user_data_from_session(self):
        return {
            k: v
            for k, v in self.job_seeker_session.get("user").items()
            if k
            not in [
                "lack_of_nir",
                # Address autocomplete fields
                "fill_mode",
                "address_for_autocomplete",
                "insee_code",
            ]
        }

    def _get_profile_data_from_session(self):
        fields_to_exclude = [
            # Dummy fields used by CreateOrUpdateJobSeekerStep3Form()
            "pole_emploi",
            "pole_emploi_id_forgotten",
            "rsa_allocation",
            "unemployed",
            "ass_allocation",
            "aah_allocation",
            "lack_of_nir",
            # ForeignKeys - the session value will be the ID serialization and not the instance
            "birth_place",
            "birth_country",
        ]

        return {
            "birth_place_id": self.job_seeker_session.get("profile", {}).get("birth_place"),
            "birth_country_id": self.job_seeker_session.get("profile", {}).get("birth_country"),
        } | {k: v for k, v in self.job_seeker_session.get("profile").items() if k not in fields_to_exclude}

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.profile = JobSeekerProfile(
            user=User(**self._get_user_data_from_session()),
            **self._get_profile_data_from_session(),
        )

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                user = User.create_job_seeker_by_proxy(
                    self.sender,
                    **self._get_user_data_from_session(),
                    acting_organization=request.current_organization,
                )
                self.profile = user.jobseeker_profile
                for k, v in self._get_profile_data_from_session().items():
                    setattr(self.profile, k, v)
                self.profile.creation_source = JobSeekerCreationSource(self.job_seeker_session.get("config")["tunnel"])
                if self.standalone_creation:
                    message = format_html(
                        "Usager ajouté||Le compte de {} a été créé et ajouté à votre liste d'accompagnements.<br>"
                        "Vous êtes désigné comme son dernier accompagnateur connu.",
                        self.profile.user.get_inverted_full_name(),
                    )
                    messages.success(request, message, extra_tags="toast")
                self.profile.validate_constraints()  # Detect inconsistencies (like duplicate NIR)
                self.profile.save()
                logger.info(
                    "user=%s created job_seeker=%s source=%s", self.sender.pk, user.pk, self.profile.creation_source
                )
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
            url = reverse("dashboard:index")
        else:
            try:
                user.geocode_address()
            except AddressLookupError:
                # Nothing to do: re-raised and already logged as error
                pass
            else:
                user.save()

            url = self.get_exit_url(self.profile.user, created=True)
            self.job_seeker_session.delete()

            # Sync job seeker assignment to a professional
            JobSeekerAssignment.objects.upsert_assignment(
                user, request.user, request.current_organization, ActionKind.CREATE
            )

        return HttpResponseRedirect(url)

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "profile": self.profile,
            "progress": "80",
            **jobseeker_personal_infos_display_kwargs(self.profile),
        }


class CreateJobSeekerStep1ForOrientationView(CreateJobSeekerStep1ForSenderView):
    template_name = "job_seekers_views/create_job_seeker_for_orientation/step_1.html"
    form_class = CreateJobSeekerForOrientationStep1Form

    previous_apply_url = "job_seekers_views:search_by_email_for_sender"
    next_apply_url = "job_seekers_views:create_job_seeker_step_2_for_orientation"


class CreateJobSeekerStep2ForOrientationView(CreateJobSeekerStepEndForSenderView):
    template_name = "job_seekers_views/create_job_seeker_for_orientation/step_2.html"

    previous_apply_url = "job_seekers_views:create_job_seeker_step_1_for_orientation"

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.form = CreateJobSeekerForOrientationStep2Form(
            self.job_seeker_session.get("profile")["birthdate"],
            data=request.POST or None,
            initial=self.job_seeker_session.get("user") | self.job_seeker_session.get("profile"),
        )

    def post(self, request, *args, **kwargs):
        if not self.form.is_valid():
            return self.render_to_response(self.get_context_data(**kwargs))
        self.job_seeker_session.set(
            "user", self.job_seeker_session.get("user") | self.form.cleaned_data_without_profile_fields
        )
        # Why: the session is only JSON-serialized at the end of the request, and the creation expects primary keys.
        self.job_seeker_session.set(
            "profile",
            self.job_seeker_session.get("profile")
            | {k: getattr(v, "pk", v) for k, v in self.form.cleaned_data_from_profile_fields.items()},
        )
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {"form": self.form}


class UpdateJobSeekerStartView(View):
    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        try:
            job_seeker = get_object_or_404(
                User.objects.filter(kind=UserKind.JOB_SEEKER), public_id=request.GET.get("job_seeker_public_id")
            )
        except ValidationError:
            raise Http404("Aucun usager n'a été trouvé")

        from_url = get_safe_url(request, "from_url")
        if not from_url:
            raise Http404

        if request.user.is_job_seeker or not can_view_personal_information(request, job_seeker):
            raise PermissionDenied("Votre utilisateur n'est pas autorisé à vérifier les informations de cet usager")

        self.job_seeker_session = SessionNamespace.create(
            request.session,
            JobSeekerSessionKinds.UPDATE,
            data={
                "config": {"from_url": from_url},
                "job_seeker_pk": job_seeker.pk,
            },
        )

    def get(self, request, *args, **kwargs):
        return HttpResponseRedirect(
            reverse(
                "job_seekers_views:update_job_seeker_step_1", kwargs={"session_uuid": self.job_seeker_session.name}
            )
        )


class UpdateJobSeekerBaseView(ExpectedJobSeekerSessionMixin, TemplateView):
    EXPECTED_SESSION_KIND = JobSeekerSessionKinds.UPDATE

    def __init__(self):
        super().__init__()
        self.job_seeker_session = None

    def get_job_seeker_queryset(self):
        return User.objects.filter(kind=UserKind.JOB_SEEKER)

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.job_seeker = get_object_or_404(
            self.get_job_seeker_queryset(), pk=self.job_seeker_session.get("job_seeker_pk")
        )
        if request.user.is_job_seeker or not can_view_personal_information(request, self.job_seeker):
            # Since the link leading to this process isn't visible to those users, this should never happen
            raise PermissionDenied("Votre utilisateur n'est pas autorisé à vérifier les informations de cet usager")

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "update_job_seeker": True,
            "job_seeker": self.job_seeker,
            "step_3_url": reverse(
                "job_seekers_views:update_job_seeker_step_3",
                kwargs={"session_uuid": self.job_seeker_session.name},
            ),
            "reset_url": self.get_reset_url(),
            "readonly_form": False,
        }

    def _disable_form(self):
        for field in self.form:
            field.field.disabled = True

    def get_reset_url(self):
        return self.job_seeker_session.get("config").get("from_url")

    def get_back_url(self):
        return reverse(
            self.previous_url,
            kwargs={"session_uuid": self.job_seeker_session.name},
        )

    def get_next_url(self):
        return reverse(
            self.next_url,
            kwargs={"session_uuid": self.job_seeker_session.name},
        )


class UpdateJobSeekerStep1View(UpdateJobSeekerBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_1.html"

    next_url = "job_seekers_views:update_job_seeker_step_2"

    def __init__(self):
        super().__init__()
        self.form = None

    def get_job_seeker_queryset(self):
        return super().get_job_seeker_queryset().select_related("jobseeker_profile")

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        if not self.job_seeker_session.get("user"):
            self.job_seeker_session.set("user", {})
        session_nir = self.job_seeker_session.get("profile", {}).get("nir")
        session_lack_of_nir_reason = self.job_seeker_session.get("profile", {}).get("lack_of_nir_reason")

        self.form = CreateOrUpdateJobSeekerStep1Form(
            instance=self.job_seeker,
            initial=self.job_seeker_session.get("user", {})
            | {
                "nir": session_nir if session_nir is not None else self.job_seeker.jobseeker_profile.nir,
                "lack_of_nir_reason": (
                    session_lack_of_nir_reason
                    if session_lack_of_nir_reason is not None
                    else self.job_seeker.jobseeker_profile.lack_of_nir_reason
                ),
            },
            data=request.POST or None,
            back_url=request.get_full_path(),
        )
        if not can_edit_personal_information(self.request, self.job_seeker):
            self._disable_form()

    def post(self, request, *args, **kwargs):
        if not can_edit_personal_information(self.request, self.job_seeker):
            return HttpResponseRedirect(self.get_next_url())
        if self.form.is_valid():
            self.job_seeker_session.set(
                "user",
                self.job_seeker_session.get("user", {}) | self.form.cleaned_data_without_profile_fields,
            )
            self.job_seeker_session.set(
                "profile",
                self.job_seeker_session.get("profile", {}) | self.form.cleaned_data_from_profile_fields,
            )
            return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_back_url(self):
        return self.get_reset_url()

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "job_seeker_already_exists": False,
            "form": self.form,
            "matomo_form_name": "apply-update-job-seeker-identity",
            "readonly_form": not can_edit_personal_information(self.request, self.job_seeker),
            "progress": "20",
        }


class UpdateJobSeekerStep2View(UpdateJobSeekerBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_2.html"

    previous_url = "job_seekers_views:update_job_seeker_step_1"
    next_url = "job_seekers_views:update_job_seeker_step_3"

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.form = CreateOrUpdateJobSeekerStep2Form(
            instance=self.job_seeker,
            initial=self.job_seeker_session.get("user", {}),
            data=request.POST or None,
        )
        if not can_edit_personal_information(self.request, self.job_seeker):
            self._disable_form()

    def post(self, request, *args, **kwargs):
        if not can_edit_personal_information(self.request, self.job_seeker):
            return HttpResponseRedirect(self.get_next_url())
        if self.form.is_valid():
            self.job_seeker_session.set("user", self.job_seeker_session.get("user") | self.form.cleaned_data)
            return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "readonly_form": not can_edit_personal_information(self.request, self.job_seeker),
            "progress": "40",
        }


class UpdateJobSeekerStep3View(UpdateJobSeekerBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_3.html"

    previous_url = "job_seekers_views:update_job_seeker_step_2"
    next_url = "job_seekers_views:update_job_seeker_step_end"

    def __init__(self):
        super().__init__()
        self.form = None

    def get_job_seeker_queryset(self):
        return super().get_job_seeker_queryset().select_related("jobseeker_profile")

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.form = CreateOrUpdateJobSeekerStep3Form(
            instance=self.job_seeker.jobseeker_profile if self.job_seeker.has_jobseeker_profile else None,
            initial=self.job_seeker_session.get("profile", {}),
            data=request.POST or None,
        )

    def post(self, request, *args, **kwargs):
        if self.form.is_valid():
            self.job_seeker_session.set("profile", self.job_seeker_session.get("profile", {}) | self.form.cleaned_data)
            return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "progress": "60",
        }


@method_decorator(with_triggers_context, name="dispatch")
class UpdateJobSeekerStepEndView(UpdateJobSeekerBaseView):
    template_name = "job_seekers_views/create_or_update_job_seeker/step_end.html"

    previous_url = "job_seekers_views:update_job_seeker_step_3"

    def __init__(self):
        super().__init__()
        self.profile = None
        self.updated_user_fields = []

    def _get_profile_data_from_session(self):
        fields_to_exclude = [
            # Dummy fields used by CreateOrUpdateJobSeekerStep3Form()
            "pole_emploi",
            "pole_emploi_id_forgotten",
            "rsa_allocation",
            "unemployed",
            "ass_allocation",
            "aah_allocation",
            "lack_of_nir",
        ]

        profile_data = {
            k: v for k, v in self.job_seeker_session.get("profile", {}).items() if k not in fields_to_exclude
        }
        # ForeignKeys - the session value will be the ID serialization and not the instance
        if "birth_place" in profile_data:
            profile_data["birth_place_id"] = profile_data.pop("birth_place")
        if "birth_country" in profile_data:
            profile_data["birth_country_id"] = profile_data.pop("birth_country")

        return profile_data

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        allowed_user_fields_to_update = []
        if can_edit_personal_information(self.request, self.job_seeker):
            allowed_user_fields_to_update.extend(CreateOrUpdateJobSeekerStep1Form.Meta.fields)
            allowed_user_fields_to_update.extend(CreateOrUpdateJobSeekerStep2Form.Meta.fields)

        for field in allowed_user_fields_to_update:
            if field in self.job_seeker_session.get("user", {}):
                session_value = self.job_seeker_session.get("user")[field]
                if session_value != getattr(self.job_seeker, field):
                    setattr(self.job_seeker, field, session_value)
                    self.updated_user_fields.append(field)

        if not self.job_seeker.has_jobseeker_profile:
            self.profile = JobSeekerProfile(
                user=self.job_seeker,
                **self._get_profile_data_from_session(),
            )
        else:
            self.profile = self.job_seeker.jobseeker_profile
            for k, v in self._get_profile_data_from_session().items():
                setattr(self.profile, k, v)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        self.updated_user_fields.append("last_checked_at")
        try:
            if "address_line_1" in self.updated_user_fields or "post_code" in self.updated_user_fields:
                try:
                    self.job_seeker.geocode_address()
                except AddressLookupError:
                    # Nothing to do: re-raised and already logged as error
                    pass
                else:
                    self.updated_user_fields.extend(["coords", "geocoding_score"])
            self.job_seeker.last_checked_at = timezone.now()
            self.job_seeker.save(update_fields=self.updated_user_fields)
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
            url = reverse(
                "job_seekers_views:update_job_seeker_step_1",
                kwargs={"session_uuid": self.job_seeker_session.name},
            )
        else:
            self.profile.save()
            url = self.get_exit_url()
            self.job_seeker_session.delete()
            logger.info("user=%s updated job_seeker=%s", request.user.pk, self.job_seeker.pk)
        return HttpResponseRedirect(url)

    def get_exit_url(self):
        return self.job_seeker_session.get("config").get("from_url")

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "profile": self.profile,
            "progress": "80",
            **jobseeker_personal_infos_display_kwargs(self.profile),
        }


@method_decorator(with_triggers_context, name="dispatch")
class CheckJobSeekerInformations(ApplicationBaseView):
    """
    Ensure the job seeker has all required info.
    """

    template_name = "job_seekers_views/check_job_seeker_info.html"
    SKIP_PREV_APPLICATIONS_CHECK = True

    def __init__(self):
        super().__init__()

        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.form = (
            CheckJobSeekerInfoForm(
                instance=self.job_seeker,
                data=request.POST or None,
            )
            if (
                request.from_employer
                or request.from_authorized_prescriber
                or can_edit_personal_information(request, self.job_seeker)
            )
            else None
        )

    def get_redirect_url(self):
        return reverse("apply:step_check_prev_applications", kwargs={"session_uuid": self.apply_session.name})

    def get(self, request, *args, **kwargs):
        # Check required info that will allow us to find a pre-existing approval.
        has_required_info = self.job_seeker.jobseeker_profile.birthdate and (
            self.job_seeker.jobseeker_profile.pole_emploi_id
            or self.job_seeker.jobseeker_profile.lack_of_pole_emploi_id_reason
        )
        if has_required_info or self.form is None:
            return HttpResponseRedirect(self.get_redirect_url())

        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if self.form is None:
            raise PermissionDenied("Votre utilisateur n'est pas autorisé à modifier les informations de cet usager")
        if self.form.is_valid():
            self.form.save()
            return HttpResponseRedirect(self.get_redirect_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_missing_fields_text(self):
        missing_fields = []
        plural = False
        if "birthdate" in self.form.fields:
            missing_fields.append("la date de naissance")
        if "pole_emploi_id" in self.form.fields:
            missing_fields.append("les informations France Travail")
            plural = True
        plural |= len(missing_fields) > 1
        missing_fields_text = " et ".join(missing_fields)
        missing_fields_text = missing_fields_text[0].upper() + missing_fields_text[1:]
        if plural:
            missing_fields_text += " sont obligatoires pour continuer."
        else:
            missing_fields_text += " est obligatoire pour continuer."
        return missing_fields_text

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "form": self.form,
            "missing_fields_text": self.get_missing_fields_text(),
        }


class CheckJobSeekerInformationsForHire(HireWizardMixin, TemplateView):
    """
    Ensure the job seeker has all required info.
    """

    template_name = "job_seekers_views/check_job_seeker_info_for_hire.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "profile": self.job_seeker.jobseeker_profile,
            "back_url": reverse("apply:start_hire", kwargs={"company_pk": self.company.pk}),
            "next_url": reverse(
                "apply:check_prev_applications_for_hire", kwargs={"session_uuid": self.hire_session.name}
            ),
            **jobseeker_personal_infos_display_kwargs(self.job_seeker.jobseeker_profile),
            "allow_modify_job_seeker": True,
        }


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(lambda request: request.user.is_job_seeker or request.from_employer or request.from_prescriber)
def nir_modification_request(request, public_id, *, template_name="job_seekers_views/nir_modification_request.html"):
    job_seeker = get_object_or_404(User, public_id=public_id, kind=UserKind.JOB_SEEKER)
    if not can_view_personal_information(request, job_seeker):
        raise Http404
    dashboard_url = reverse("dashboard:index")
    back_url = get_safe_url(request, "back_url", dashboard_url)
    form = NirModificationRequestForm(job_seeker=job_seeker, requested_by=request.user, data=request.POST or None)
    if request.method == "POST" and form.is_valid():  # POST requests should be htmx, except in the tests
        nir_modification_request = form.save()
        nir_modification_request.email_nir_modification_request_notification().send()
        return render(request, "job_seekers_views/nir_modification_success.html")
    is_proxy = request.user != job_seeker
    context = {
        "job_seeker_public_id": job_seeker.public_id,
        "job_seeker_name": f" pour {job_seeker.get_inverted_full_name()}" if is_proxy else "",
        "back_url": back_url,
        "matomo_custom_title": "Demande de régularisation NIR",
        "form": form,
    }
    if request.htmx:
        template_name += "#nir-modification-request"
    return render(request, template_name, context)


@require_POST
@check_request(lambda request: request.user.is_job_seeker or request.user.is_professional)
def display_advisor_contact_info(
    request, assignment_id, mode, template_name="job_seekers_views/includes/display_contact_info.html"
):
    # FIXME(advisors) Check it's allowed to display this mode for this assignment.
    getter = {
        "email": lambda assignment: assignment.advisor.email,
        "phone": lambda assignment: assignment.advisor.phone,
        "org_email": lambda assignment: assignment.organization.email,
        "org_phone": lambda assignment: assignment.organization.phone,
    }.get(mode)
    if not getter:
        raise ValueError(f"Invalid mode: {mode}")
    assignment_qs = JobSeekerAssignment.objects
    if request.user.is_job_seeker:
        assignment_qs = assignment_qs.filter(job_seeker=request.user)
    # XXX: No filter for professional users for now: it is known and under consideration.
    assignment = get_object_or_404(
        assignment_qs.select_related("company", "professional", "prescriber_organization"),
        pk=assignment_id,
    )
    try:
        info = getter(assignment)
    except AttributeError:
        logger.error("Invalid advisor info request assignment=%s mode=%s", assignment.pk, mode)
        return '<i class="text-disabled">Non renseigné</i>'

    with_button = request.GET.get("with_button", False)
    return render(request, template_name, {"info": info, "with_button": with_button})
