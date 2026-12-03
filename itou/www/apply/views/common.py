from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.safestring import mark_safe
from django.views.generic import FormView, TemplateView
from django_xworkflows import models as xwf_models
from itoutils.urls import add_url_params

from itou.asp.forms import BirthPlaceWithBirthdateModelForm, BirthPlaceWithoutBirthdateModelForm
from itou.asp.models import Country
from itou.common_apps.address.forms import JobSeekerAddressForm
from itou.companies.enums import CompanyKind, ContractType
from itou.eligibility.enums import AuthorKind
from itou.eligibility.models.geiq import GEIQEligibilityDiagnosis
from itou.eligibility.utils import geiq_allowance_amount
from itou.job_applications.enums import SenderKind
from itou.users.enums import ActionKind
from itou.utils import constants as global_constants
from itou.utils.urls import get_external_link_markup, get_safe_url
from itou.utils.views import with_triggers_context
from itou.www.apply.forms import (
    AcceptForm,
    BirthDateForm,
    CheckJobSeekerGEIQEligibilityForm,
    JobSeekerPersonalDataForm,
)
from itou.www.geiq_eligibility_views.forms import GEIQAdministrativeCriteriaForGEIQForm


def previous_applications_queryset(job_seeker, company):
    return job_seeker.job_applications.filter(to_company=company)


class IsIAEEligibilityDiagnosisNeededMixin:
    def is_iae_eligibility_diagnosis_needed(self, hiring_start_at):
        if not self.company.is_subject_to_iae_rules or self.job_seeker.has_valid_approval:
            return False
        if self.eligibility_diagnosis is None:
            return True
        if self.eligibility_diagnosis.author_kind == AuthorKind.PRESCRIBER:
            # TODO: check diagnosis dates vs hiring_start_at
            return False
        if self.eligibility_diagnosis.author_kind == AuthorKind.EMPLOYER:
            if self.eligibility_diagnosis.expires_at > hiring_start_at:
                return False
        return True


class CommonUserInfoFormsMixin:
    def get_forms(self):
        forms = {}
        session = self.get_session()
        if session is None:
            session_forms_data = {}
        else:
            session_forms_data = session.get("job_seeker_info_forms_data", {})

        # Info that will be used to search for an existing Pôle emploi approval.
        personal_data_form = JobSeekerPersonalDataForm(
            instance=self.job_seeker,
            initial=session_forms_data.get("personal_data", {}),
            data=self.request.POST or None,
            back_url=self.request.get_full_path(),
        )
        if personal_data_form.fields:
            forms["personal_data"] = personal_data_form
        birth_data_form_class = None
        birth_data_form_kwargs = {
            "instance": self.job_seeker.jobseeker_profile,
            "initial": session_forms_data.get("birth_data", {}),
            "data": self.request.POST or None,
        }
        if self.job_seeker.jobseeker_profile.birthdate:
            if not self.job_seeker.jobseeker_profile.birth_country:
                birth_data_form_class = BirthPlaceWithoutBirthdateModelForm
                birth_data_form_kwargs["birthdate"] = self.job_seeker.jobseeker_profile.birthdate
        else:
            # If birth country is not France, the birthdate won't impact the birth place selection
            # Otherwise, if the birthdate is missing and the country is France, the birthdate
            # can influence the birth_place: allow to modify both and keep the fields
            if (
                self.job_seeker.jobseeker_profile.birth_country_id
                and self.job_seeker.jobseeker_profile.birth_country_id != Country.FRANCE_ID
            ):
                birth_data_form_class = BirthDateForm
            else:
                birth_data_form_class = BirthPlaceWithBirthdateModelForm
        if birth_data_form_class:
            forms["birth_data"] = birth_data_form_class(**birth_data_form_kwargs)

        if not self.job_seeker.address_on_one_line:
            forms["user_address"] = JobSeekerAddressForm(
                instance=self.job_seeker,
                initial=session_forms_data.get("user_address", {}),
                data=self.request.POST or None,
            )

        return forms


class BaseFillJobSeekerInfosView(CommonUserInfoFormsMixin, TemplateView):
    template_name = None

    def get_back_url(self):
        raise NotImplementedError

    def get_reset_url(self):
        raise NotImplementedError

    def get_success_url(self):
        raise NotImplementedError

    def get_context_data(self, *, forms, **kwargs):
        context = super().get_context_data(**kwargs)

        form_user_address = forms.get("user_address")
        form_personal_data = forms.get("personal_data")
        form_birth_data = forms.get("birth_data")

        context["form_user_address"] = form_user_address
        context["form_personal_data"] = form_personal_data
        context["form_birth_data"] = form_birth_data
        context["has_form_error"] = any(
            form.errors for form in [form_user_address, form_birth_data, form_personal_data] if form is not None
        )

        context["can_view_personal_information"] = True  # SIAE members have access to personal info
        context["matomo_custom_title"] = "Acceptation de la candidature - Informations du candidat"
        context["job_application"] = self.job_application
        context["job_seeker"] = self.job_seeker
        context["company"] = self.company
        context["back_url"] = self.get_back_url()
        context["reset_url"] = self.get_reset_url()
        context["hire_process"] = self.job_application is None
        return context

    def get(self, request, *args, **kwargs):
        forms = self.get_forms()
        if not forms:
            return HttpResponseRedirect(self.get_success_url())
        return super().get(request, *args, forms=forms, **kwargs)

    def post(self, request, *args, **kwargs):
        forms = self.get_forms()
        if not all([form.is_valid() for form in forms.values()]):
            context = self.get_context_data(forms=forms, **kwargs)
            return self.render_to_response(context)

        session = self.get_session()
        form_data = {form_name: form.cleaned_data for form_name, form in forms.items()}
        session.set("job_seeker_info_forms_data", form_data)

        return HttpResponseRedirect(self.get_success_url())


class BaseContractInfosView(CommonUserInfoFormsMixin, TemplateView):
    template_name = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.eligibility_diagnosis = None
        self.geiq_eligibility_diagnosis = None
        self.forms = None

    def get_forms(self):
        forms = super().get_forms()

        # Make the other forms appear as bound with initial data to trigger validation
        for form in forms.values():
            form.is_bound = True
            form.data = form.initial

        session = self.get_session()
        if session is None:
            contract_form_data = {}
        else:
            contract_form_data = session.get("contract_form_data", {})
        forms["accept"] = AcceptForm(
            instance=self.job_application,
            company=self.company,
            job_seeker=self.job_seeker,
            iae_eligibility_diagnosis=self.eligibility_diagnosis,
            current_user=self.request.user,
            data=self.request.POST or None,
            initial=contract_form_data,
        )

        return forms

    def get_back_url(self):
        raise NotImplementedError

    def get_reset_url(self):
        raise NotImplementedError

    def get_context_data(self, **kwargs):
        form_accept = self.forms["accept"]
        context = super().get_context_data(**kwargs)
        context["form_accept"] = form_accept
        context["has_form_error"] = bool(form_accept.errors)
        context["can_view_personal_information"] = True  # SIAE members have access to personal info
        context["hide_value"] = ContractType.OTHER.value
        context["matomo_custom_title"] = "Candidature acceptée"
        context["job_application"] = self.job_application
        context["job_seeker"] = self.job_seeker
        context["company"] = self.company
        context["back_url"] = self.get_back_url()
        context["reset_url"] = self.get_reset_url()
        context["hire_process"] = self.job_application is None
        return context

    def missing_or_invalid_job_seeker_infos(self):
        other_forms = {k: v for k, v in self.forms.items() if k != "accept"}
        return bool(other_forms and not all([form.is_valid() for form in other_forms.values()]))

    def get(self, request, *args, **kwargs):
        self.forms = self.get_forms()
        if self.missing_or_invalid_job_seeker_infos():
            messages.error(request, "Certaines informations sont manquantes ou invalides")
            return HttpResponseRedirect(self.get_back_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.forms = self.get_forms()
        if self.missing_or_invalid_job_seeker_infos():
            messages.error(request, "Certaines informations sont manquantes ou invalides")
            return HttpResponseRedirect(self.get_back_url())

        if not all([form.is_valid() for form in self.forms.values()]):
            context = self.get_context_data(**kwargs)
            return self.render_to_response(context)

        # Store accept form data in session
        session = self.get_session()
        session.set("contract_form_data", self.forms["accept"].cleaned_data)
        return HttpResponseRedirect(self.get_success_url())


class JobSeekerAndContractInfosNeededMixin(CommonUserInfoFormsMixin):
    def get_forms(self):
        forms = super().get_forms()

        # Make the other forms appear as bound with initial data to trigger validation
        for form in forms.values():
            form.is_bound = True
            form.data = form.initial

        session = self.get_session()
        if session is None:
            contract_form_data = {}
        else:
            contract_form_data = session.get("contract_form_data", {})

        forms["accept"] = AcceptForm(
            instance=getattr(self, "job_application", None),
            company=self.company,
            job_seeker=self.job_seeker,
            iae_eligibility_diagnosis=self.eligibility_diagnosis,
            data=contract_form_data,
        )

        return forms

    def steps_redirect(self):
        self.forms = self.get_forms()
        if not all([form.is_valid() for form in self.forms.values()]):
            messages.error(self.request, "Certaines informations sont manquantes ou invalides")
            return HttpResponseRedirect(self.get_back_url())
        return None

    def dispatch(self, request, *args, **kwargs):
        if redirect := self.steps_redirect():
            return redirect
        return super().dispatch(request, *args, **kwargs)


@method_decorator(with_triggers_context, name="dispatch")
class BaseConfirmationView(JobSeekerAndContractInfosNeededMixin, TemplateView):
    template_name = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.eligibility_diagnosis = None
        self.geiq_eligibility_diagnosis = None
        self.forms = None

    def get_back_url(self):
        raise NotImplementedError

    def get_reset_url(self):
        raise NotImplementedError

    def get_error_url(self):
        raise NotImplementedError

    def get_success_url(self):
        raise NotImplementedError

    def clean_session(self):
        pass

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form_accept"] = self.forms["accept"]
        context["back_url"] = self.get_back_url()
        context["reset_url"] = self.get_reset_url()
        return context

    def post(self, request, *args, **kwargs):

        return self.confirm_acceptance(creating=self.job_application is None, request=request)

    def confirm_acceptance(self, creating, request):
        try:
            with transaction.atomic():
                if form_personal_data := self.forms.get("personal_data"):
                    form_personal_data.save()
                if form_user_address := self.forms.get("user_address"):
                    form_user_address.save()
                if form_birth_data := self.forms.get("birth_data"):
                    form_birth_data.save()
                # Instance will be committed by the transition, performed by django-xworkflows.
                job_application = self.forms["accept"].save(commit=False)
                if creating:
                    job_application.job_seeker = self.job_seeker
                    job_application.to_company = self.company
                    job_application.sender = request.user
                    job_application.sender_kind = SenderKind.EMPLOYER
                    job_application.sender_company = self.company
                    job_application.process(user=request.user)
                    self.job_application = job_application  # store in class to have access later
                professional = job_application.advisor or request.user
                assigned_to_unknown_advisor = job_application.advisor is None
                action_kind = ActionKind.HIRE if creating else ActionKind.ACCEPT
                job_application.accept(
                    user=professional, action_kind=action_kind, assigned_to_unknown_advisor=assigned_to_unknown_advisor
                )

                # Mark job seeker's infos as up-to-date
                job_application.job_seeker.last_checked_at = timezone.now()
                job_application.job_seeker.save(update_fields=["last_checked_at"])

        except xwf_models.InvalidTransitionError, IntegrityError:
            messages.error(request, "Action déjà effectuée.", extra_tags="toast")
            return HttpResponseRedirect(self.get_error_url())

        if job_application.to_company.is_subject_to_iae_rules:
            # Automatic approval delivery mode.
            if job_application.approval:
                messages.success(request, "Candidature acceptée !", extra_tags="toast")
            # Manual approval delivery mode.
            else:
                external_link = get_external_link_markup(
                    url=(
                        f"{global_constants.ITOU_HELP_CENTER_URL}/articles/"
                        "14733528375185--PASS-IAE-Comment-ça-marche-/#verification-des-demandes-de-pass-iae"
                    ),
                    text="consulter notre espace documentation",
                )
                messages.success(
                    request,
                    mark_safe(
                        "Votre demande de PASS IAE est en cours de vérification auprès de nos équipes.<br>"
                        "Si vous souhaitez en savoir plus sur le processus de vérification, n’hésitez pas à "
                        f"{external_link}."
                    ),
                )
        self.clean_session()
        return HttpResponseRedirect(self.get_success_url())


class BaseGEIQEligibilityView(UserPassesTestMixin, FormView):
    template_name = None
    form_class = CheckJobSeekerGEIQEligibilityForm

    def test_func(self):
        return self.request.from_employer

    def dispatch(self, request, *args, **kwargs):
        if self.company.kind != CompanyKind.GEIQ:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["hx_post_url"] = self.request.get_full_path()
        return kwargs

    def get_next_url(self):
        raise NotImplementedError

    def get_back_url(self):
        raise NotImplementedError

    def get_success_url(self):
        return add_url_params(
            self.geiq_eligibility_criteria_url, {"back_url": self.get_back_url(), "next_url": self.get_next_url()}
        )

    def form_valid(self, form):
        if form.cleaned_data["choice"]:
            return super().form_valid(form)
        else:
            return render(
                self.request,
                "apply/includes/geiq/continue_without_geiq_diagnosis_form.html",
                context={
                    "next_url": self.get_next_url(),
                    "back_url": self.get_back_url(),
                    "progress": 66,
                },
            )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["progress"] = 33
        context["can_view_personal_information"] = True
        context["job_seeker"] = self.job_seeker
        context["company"] = self.company
        context["back_url"] = self.get_back_url()
        context["next_url"] = self.get_next_url()
        context["geiq_criteria_form_url"] = self.get_success_url()
        return context


class BaseGEIQEligibilityCriteriaHtmxView(UserPassesTestMixin, FormView):
    """Dynamic GEIQ eligibility criteria form (HTMX)"""

    template_name = "apply/includes/geiq/check_geiq_eligibility_form.html"
    form_class = GEIQAdministrativeCriteriaForGEIQForm

    def test_func(self):
        return self.request.from_employer

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.diagnosis = GEIQEligibilityDiagnosis.objects.valid_diagnoses_for(self.job_seeker, self.company).first()
        self.next_url = get_safe_url(request, "next_url")
        self.back_url = get_safe_url(request, "back_url")
        self.allowance_amount = None

    def dispatch(self, request, *args, **kwargs):
        if self.company.kind != CompanyKind.GEIQ:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["company"] = self.company
        form_kwargs["administrative_criteria"] = self.diagnosis.administrative_criteria.all() if self.diagnosis else []
        form_kwargs["form_url"] = self.request.path
        return form_kwargs

    def form_valid(self, form):
        criteria = form.cleaned_data
        if self.request.htmx:
            self.allowance_amount = geiq_allowance_amount(self.request.from_authorized_prescriber, criteria)
            return self.render_to_response(self.get_context_data(form=form))

        if self.diagnosis:
            GEIQEligibilityDiagnosis.update_eligibility_diagnosis(
                self.diagnosis, self.request.user, self.company, criteria
            )
        else:
            GEIQEligibilityDiagnosis.create_eligibility_diagnosis(
                self.job_seeker, self.request.user, self.company, criteria
            )
        return HttpResponseRedirect(self.next_url)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["allowance_amount"] = self.allowance_amount
        context["progress"] = 66
        context["back_url"] = self.back_url

        geo_criteria_detected = self.job_seeker.address_in_qpv or self.job_seeker.zrr_city_name
        context["geo_criteria_detected"] = geo_criteria_detected
        if geo_criteria_detected:
            context["job_seeker"] = self.job_seeker
        return context
