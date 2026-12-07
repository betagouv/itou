import logging
from datetime import timedelta

from dateutil.relativedelta import relativedelta
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe
from django.views.generic import TemplateView

from itou.companies.enums import CompanyKind
from itou.companies.models import Company
from itou.eligibility.enums import AuthorKind
from itou.eligibility.models import EligibilityDiagnosis
from itou.eligibility.models.geiq import GEIQEligibilityDiagnosis
from itou.job_applications.enums import JobApplicationState
from itou.users.enums import UserKind
from itou.users.models import User
from itou.utils.auth import check_request
from itou.utils.perms.utils import can_edit_personal_information, can_view_personal_information
from itou.utils.session import SessionNamespace, SessionNamespaceException
from itou.utils.urls import get_safe_url
from itou.www.apply.views import common as common_views
from itou.www.apply.views.submit_views import _check_job_seeker_approval
from itou.www.eligibility_views.views import BaseBarriersView, BaseIAEEligibilityViewForEmployer


logger = logging.getLogger(__name__)

HIRE_SESSION_KIND = "hire_session"


def initialize_hire_session(request, data):
    return SessionNamespace.create(request.session, HIRE_SESSION_KIND, data)


@require_safe
@check_request(lambda request: request.from_employer)
def start_hire_wizard(request, company_pk):
    company = get_object_or_404(Company.objects.with_has_active_members(), pk=company_pk)
    if company != request.current_organization:
        raise PermissionDenied("Vous ne pouvez déclarer une embauche que dans la structure active.")
    reset_url = get_safe_url(request, "back_url", reverse("dashboard:index"))
    hire_session = initialize_hire_session(request, {"reset_url": reset_url, "company_pk": company.pk})

    return HttpResponseRedirect(
        reverse(
            "job_seekers_views:get_or_create_start",
            query={
                "tunnel": "hire",
                "hire_session_uuid": hire_session.name,
                "company": company.pk,
                "from_url": reset_url,
            },
        )
    )


class HireWizardMixin(common_views.IsIAEEligibilityDiagnosisNeededMixin):
    def __init__(self):
        super().__init__()
        self.hire_session = None
        self.company = None
        self.job_seeker = None
        self.eligibility_diagnosis = None
        self.geiq_eligibility_diagnosis = None
        self.geiq_eligibility_missing = False

    def setup(self, request, *args, session_uuid, **kwargs):
        if not request.from_employer:
            raise PermissionDenied("Seuls les employeurs sont autorisés à déclarer des embauches.")
        super().setup(request, *args, **kwargs)
        try:
            self.hire_session = SessionNamespace(request.session, HIRE_SESSION_KIND, session_uuid)
        except SessionNamespaceException:
            raise Http404
        self.company = get_object_or_404(
            Company.objects.with_has_active_members(), pk=self.hire_session.get("company_pk")
        )
        if self.company != request.current_organization:
            raise PermissionDenied("Vous ne pouvez déclarer une embauche que dans la structure active.")

        job_seeker_public_id = self.hire_session.get("job_seeker_public_id") or request.GET.get("job_seeker_public_id")
        self.job_seeker = get_object_or_404(
            User.objects.filter(kind=UserKind.JOB_SEEKER), public_id=job_seeker_public_id
        )
        if "job_seeker_public_id" not in self.hire_session:
            self.hire_session.set("job_seeker_public_id", job_seeker_public_id)
        _check_job_seeker_approval(request, self.job_seeker, self.company)
        if self.company.kind == CompanyKind.GEIQ:
            self.geiq_eligibility_diagnosis = GEIQEligibilityDiagnosis.objects.valid_diagnoses_for(
                self.job_seeker, self.company
            ).first()
            self.geiq_eligibility_missing = self.geiq_eligibility_diagnosis is None
        elif self.company.is_subject_to_iae_rules:
            self.eligibility_diagnosis = EligibilityDiagnosis.objects.last_considered_valid(
                self.job_seeker, self.company
            )

    def dispatch(self, request, *args, **kwargs):
        # If an IAE diagnosis is needed today, it will also be needed for a future hiring_start_at
        if (
            self.is_iae_eligibility_diagnosis_needed(timezone.localdate())
            # For employer diagnosis, the sanction presence must be checked
            or (self.eligibility_diagnosis and self.eligibility_diagnosis.author_kind == AuthorKind.EMPLOYER)
        ) and (suspension_explanation := self.company.get_active_suspension_text_with_dates()):
            raise PermissionDenied(
                "Cet usager ne dispose ni d’un PASS IAE ni du diagnostic d’un prescripteur habilité et vous ne "
                "pouvez pas effectuer d’auto-prescription suite aux mesures prises dans le cadre du contrôle "
                "a posteriori. " + suspension_explanation
            )
        return super().dispatch(request, *args, **kwargs)

    def get_session(self):
        # Used by BaseFillJobSeekerInfosView, BaseContractInfosView & BaseConfirmationView
        return self.hire_session

    def get_back_url(self):
        return None

    def get_reset_url(self):
        return self.hire_session.get("reset_url")

    def get_contract_infos_url(self):
        return reverse("apply:hire_contract_infos", kwargs={"session_uuid": self.hire_session.name})

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "company": self.company,
            "back_url": self.get_back_url(),
            "reset_url": self.get_reset_url(),
            "hire_process": True,
            "prescription_process": False,
            "auto_prescription_process": False,
            "job_seeker": self.job_seeker,
            "eligibility_diagnosis": self.eligibility_diagnosis,
            "is_subject_to_iae_rules": self.company.is_subject_to_iae_rules,
            "geiq_eligibility_diagnosis": self.geiq_eligibility_diagnosis,
            "is_subject_to_geiq_rules": self.company.kind == CompanyKind.GEIQ,
            "can_edit_personal_information": can_edit_personal_information(self.request, self.job_seeker),
            "can_view_personal_information": can_view_personal_information(self.request, self.job_seeker),
        }


class CheckPreviousApplicationsForHireView(HireWizardMixin, TemplateView):
    template_name = "apply/hire_step_check_prev_applications.html"

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.prev_applications = list(
            common_views.previous_applications_queryset(self.job_seeker, self.company)
            .filter(created_at__gte=timezone.now() - relativedelta(months=12))
            .select_related("sender", "sender_prescriber_organization", "sender_company")
            .exclude(state=JobApplicationState.ACCEPTED)
            .order_by("created_at")
        )

    def get_next_url(self):
        return reverse("apply:hire_fill_job_seeker_infos", kwargs={"session_uuid": self.hire_session.name})

    def get(self, request, *args, **kwargs):
        if not self.prev_applications:
            return HttpResponseRedirect(self.get_next_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        # At this point we know that the candidate is applying to an SIAE where he or she has already applied.
        # Allow a new job application if the user confirm it despite the duplication warning.
        if request.POST.get("force_new_application") == "force":
            return HttpResponseRedirect(self.get_next_url())

        return self.render_to_response(self.get_context_data(**kwargs))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["block_apply"] = self.prev_applications and self.prev_applications[
            -1
        ].created_at > timezone.now() - timedelta(hours=24)
        context["iae_eligibility_url"] = None
        context["prev_applications"] = self.prev_applications
        return context


class IAEEligibilityForHireView(
    common_views.JobSeekerAndContractInfosNeededMixin, HireWizardMixin, BaseIAEEligibilityViewForEmployer
):
    template_name = "apply/submit/eligibility_for_hire.html"

    def steps_redirect(self):
        redirect = super().steps_redirect()
        if redirect is None and (
            # If someone tries to access this page for a non-IAE company, let the base class serve a 404
            self.company.is_subject_to_iae_rules
            and not self.is_iae_eligibility_diagnosis_needed(self.forms["accept"].cleaned_data["hiring_start_at"])
        ):
            return HttpResponseRedirect(self.get_success_url())
        return redirect

    def get_success_url(self):
        return reverse("apply:hire_confirmation", kwargs={"session_uuid": self.hire_session.name})

    def get_barriers_url(self):
        return reverse("apply:barriers_for_hire", kwargs={"session_uuid": self.hire_session.name})

    def get_cancel_url(self):
        return reverse(
            "job_seekers_views:check_job_seeker_info_for_hire", kwargs={"session_uuid": self.hire_session.name}
        )

    def get_back_url(self):
        return self.get_contract_infos_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hire_process"] = True
        return context


class BarriersForHireView(common_views.JobSeekerAndContractInfosNeededMixin, HireWizardMixin, BaseBarriersView):
    """Reached from the IAE eligibility step, once the employer submitted the criteria."""

    template_name = "apply/submit/barriers_for_hire.html"

    def dispatch(self, request, *args, **kwargs):
        if not self.company.is_subject_to_iae_rules:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse("apply:hire_confirmation", kwargs={"session_uuid": self.hire_session.name})

    def get_back_url(self):
        # The eligibility step is skipped once a diagnosis exists: go back to the step before it.
        return self.get_contract_infos_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = reverse(
            "job_seekers_views:check_job_seeker_info_for_hire", kwargs={"session_uuid": self.hire_session.name}
        )
        return context


class GEIQEligibilityForHireView(
    common_views.JobSeekerAndContractInfosNeededMixin, HireWizardMixin, common_views.BaseGEIQEligibilityView
):
    template_name = "apply/submit/geiq_eligibility_for_hire.html"

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.geiq_eligibility_criteria_url = reverse(
            "apply:geiq_eligibility_criteria_for_hire", kwargs={"session_uuid": self.hire_session.name}
        )

    def dispatch(self, request, *args, **kwargs):
        # If someone tries to access this page for a non-GEIQ company, let the base class serve a 404
        if self.company.kind == CompanyKind.GEIQ and not self.geiq_eligibility_missing:
            return HttpResponseRedirect(self.get_next_url())
        return super().dispatch(request, *args, **kwargs)

    def get_next_url(self):
        return reverse("apply:hire_confirmation", kwargs={"session_uuid": self.hire_session.name})

    def get_back_url(self):
        return reverse(
            "job_seekers_views:check_job_seeker_info_for_hire", kwargs={"session_uuid": self.hire_session.name}
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hire_process"] = True
        context["is_subject_to_iae_rules"] = False
        return context


class GEIQEligiblityCriteriaForHireView(HireWizardMixin, common_views.BaseGEIQEligibilityCriteriaHtmxView):
    pass


class FillJobSeekerInfosForHireView(HireWizardMixin, common_views.BaseFillJobSeekerInfosView):
    template_name = "apply/submit/hire_fill_job_seeker_infos_step.html"

    def setup(self, request, *args, **kwargs):
        self.job_application = None
        return super().setup(request, *args, **kwargs)

    def get_back_url(self):
        return reverse(
            "job_seekers_views:check_job_seeker_info_for_hire", kwargs={"session_uuid": self.hire_session.name}
        )

    def get_success_url(self):
        return self.get_contract_infos_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if self.eligibility_diagnosis:
            # The job_seeker object already contains a lot of information: no need to re-retrieve it
            self.eligibility_diagnosis.job_seeker = self.job_seeker

        context["expired_eligibility_diagnosis"] = None
        return context


class ContractInfosForHireView(HireWizardMixin, common_views.BaseContractInfosView):
    template_name = "apply/submit/hire_contract_infos_step.html"

    def setup(self, request, *args, **kwargs):
        self.job_application = None
        return super().setup(request, *args, **kwargs)

    def get_session(self):
        return self.hire_session

    def clean_session(self):
        self.hire_session.delete()

    def get_back_url(self):
        other_forms = {k: v for k, v in self.forms.items() if k != "accept"}
        if other_forms:
            return reverse("apply:hire_fill_job_seeker_infos", kwargs={"session_uuid": self.hire_session.name})
        return reverse(
            "job_seekers_views:check_job_seeker_info_for_hire", kwargs={"session_uuid": self.hire_session.name}
        )

    def get_success_url(self):
        if self.is_iae_eligibility_diagnosis_needed(self.forms["accept"].cleaned_data["hiring_start_at"]):
            return reverse("apply:iae_eligibility_for_hire", kwargs={"session_uuid": self.hire_session.name})
        if self.geiq_eligibility_missing:
            return reverse("apply:geiq_eligibility_for_hire", kwargs={"session_uuid": self.hire_session.name})
        return reverse("apply:hire_confirmation", kwargs={"session_uuid": self.hire_session.name})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if self.eligibility_diagnosis:
            # The job_seeker object already contains a lot of information: no need to re-retrieve it
            self.eligibility_diagnosis.job_seeker = self.job_seeker

        context["expired_eligibility_diagnosis"] = None
        return context


class ConfirmationForHireView(HireWizardMixin, common_views.BaseConfirmationView):
    template_name = "apply/submit/hire_confirmation_step.html"

    def setup(self, request, *args, **kwargs):
        self.job_application = None
        return super().setup(request, *args, **kwargs)

    def get_session(self):
        return self.hire_session

    def clean_session(self):
        self.hire_session.delete()

    def get_back_url(self):
        return self.get_contract_infos_url()

    def get_error_url(self):
        return self.request.get_full_path()

    def get_success_url(self):
        if self.company.is_subject_to_iae_rules and self.job_application.approval:
            return reverse("job_seekers_views:details", kwargs={"public_id": self.job_seeker.public_id})
        return reverse("apply:details_for_company", kwargs={"job_application_id": self.job_application.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if self.eligibility_diagnosis:
            # The job_seeker object already contains a lot of information: no need to re-retrieve it
            self.eligibility_diagnosis.job_seeker = self.job_seeker

        context["expired_eligibility_diagnosis"] = None
        context["matomo_custom_title"] = "Confirmation d'embauche"
        return context

    def steps_redirect(self):
        redirect = super().steps_redirect()
        if redirect is None and self.is_iae_eligibility_diagnosis_needed(
            self.forms["accept"].cleaned_data["hiring_start_at"]
        ):  # GEIQ eligibility might be skipped
            # This should not happen
            messages.error(
                self.request,
                "Un diagnostic d'éligibilité est nécessaire pour déclarer cette embauche.",
                extra_tags="toast",
            )
            redirect = HttpResponseRedirect(
                reverse("apply:iae_eligibility_for_hire", kwargs={"session_uuid": self.hire_session.name})
            )
        return redirect
