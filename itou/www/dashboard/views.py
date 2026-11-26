import enum
import logging

from allauth.account.internal.flows.email_verification import send_verification_email_to_address
from allauth.account.models import EmailAddress
from allauth.account.views import PasswordChangeView
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.db.models import F, Value
from django.db.models.base import Coalesce
from django.db.models.functions import NullIf
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView
from rest_framework.authtoken.models import Token

from itou.api.token_auth.views import TOKEN_ID_STR
from itou.approvals.enums import ProlongationRequestStatus
from itou.approvals.models import ProlongationRequest
from itou.companies.models import Company
from itou.eligibility.models.geiq import GEIQEligibilityDiagnosis
from itou.eligibility.models.iae import EligibilityDiagnosis
from itou.employee_record.enums import Status
from itou.employee_record.models import EmployeeRecord
from itou.institutions.enums import InstitutionKind
from itou.job_applications.enums import JobApplicationState
from itou.metabase.models import DatumKey
from itou.openid_connect.utils import IdentityProviderToOIDCUserData
from itou.otp.utils import JUST_ENROLLED_DEVICE_NAME_SESSION_KEY
from itou.prescribers.models import PrescriberOrganization
from itou.search.models import SavedSearch
from itou.siae_evaluations.models import EvaluatedSiae, EvaluationCampaign
from itou.users.enums import UserKind
from itou.users.models import JobSeekerAssignment, User
from itou.users.notifications import (
    EditJobSeekerEmailNotification,
    EditJobSeekerInfoNotification,
    NewAPITokenNotification,
)
from itou.utils import constants as global_constants
from itou.utils.auth import check_request, get_client_ip, skip_compliance_checks
from itou.utils.perms.company import get_current_company_or_404
from itou.utils.perms.institution import get_current_institution_or_404
from itou.utils.perms.utils import can_edit_personal_information
from itou.utils.readonly import http_methods, readonly_view
from itou.utils.urls import get_safe_url
from itou.utils.views import with_triggers_context
from itou.www.dashboard.forms import (
    CompanyMembershipsFormSet,
    EditJobSeekerInfoForm,
    EditUserEmailForm,
    EditUserInfoForm,
    EditUserNotificationForm,
    EmailTrackingConsentForm,
    PrescriberMembershipsFormSet,
)
from itou.www.search_views.forms import CompanySearchForm
from itou.www.stats import utils as stats_utils
from itou.www.stats.utils import get_stats_for_institution


logger = logging.getLogger(__name__)


class DashboardStatsLayoutKind(enum.StrEnum):
    EMPLOYER = "employer"
    PRESCRIBER = "prescriber"
    PRESCRIBER_FT = "prescriber_ft"
    PRESCRIBER_DEPT = "prescriber_dept"
    SD_IAE = "sd_iae"
    DGEFP = "dgefp"
    GEIQ = "geiq"

    LEGACY = "legacy"

    # Make the Enum work in Django's templates
    # See :
    # - https://docs.djangoproject.com/en/dev/ref/templates/api/#variables-and-lookups
    # - https://github.com/django/django/pull/12304
    do_not_call_in_templates = enum.nonmember(True)


def _employer_dashboard_context(request):
    current_org = get_current_company_or_404(request)
    states_to_process = [JobApplicationState.NEW, JobApplicationState.PROCESSING]
    if current_org.can_have_prior_action:
        states_to_process.append(JobApplicationState.PRIOR_TO_HIRE)

    job_applications_categories = [
        {
            "name": "À traiter",
            "states": states_to_process,
            "icon": "ri-notification-4-line",
            "badge": "bg-info-lighter",
        },
        {
            "name": "En attente",
            "states": [JobApplicationState.POSTPONED],
            "icon": "ri-time-line",
            "badge": "bg-info-lighter",
        },
        {
            "name": "Vivier",
            "states": [JobApplicationState.POOL],
            "icon": "ri-folder-user-line",
            "badge": "bg-info-lighter",
        },
    ]
    job_applications = current_org.job_applications_received.filter(archived_at=None).values("state").all()
    for category in job_applications_categories:
        category["counter"] = len([ja for ja in job_applications if ja["state"] in category["states"]])
        category["url"] = f"{reverse('apply:list_for_siae')}?{'&'.join([f'states={c}' for c in category['states']])}"

    pro_support_report_to_fill_count = None
    if current_org.is_subject_to_iae_rules:
        siae_job_seekers = User.objects.filter(
            kind=UserKind.JOB_SEEKER,
            pk__in=JobSeekerAssignment.objects.filter(company=current_org, ended_at=None).values("job_seeker"),
        )
        pro_support_report_to_fill_count = (
            siae_job_seekers.at_end_of_journey(siae=current_org)
            .with_last_contract_has_pro_support_report(siae=current_org)
            .filter(last_contract_has_pro_support_report=False)
            .count()
        )

    return {
        "pro_support_report_to_fill_count": pro_support_report_to_fill_count,
        "active_campaigns": (
            EvaluatedSiae.objects.for_company(current_org)
            .in_progress()
            .select_related("evaluation_campaign")
            .prefetch_related(
                "evaluated_job_applications",
                "evaluated_job_applications__evaluated_administrative_criteria",
            )
        ),
        "can_show_employee_records": current_org.can_use_employee_record,
        "can_show_financial_annexes": current_org.convention_can_be_accessed_by(request.user),
        "evaluated_siae_notifications": (
            EvaluatedSiae.objects.for_company(current_org)
            .exclude(notified_at=None)
            .viewable()
            .select_related("evaluation_campaign")
        ),
        "job_applications_categories": job_applications_categories,
        "list_exports_url": reverse("apply:list_prescriptions_exports"),
        "num_rejected_employee_records": (
            EmployeeRecord.objects.for_company(current_org)
            .filter(status__in=(Status.REJECTED, Status.MODIFICATION_REJECTED))
            .count()
        ),
        "siae_suspension_text_with_dates": (
            current_org.get_active_suspension_text_with_dates()
            # Otherwise they cannot be suspended
            if current_org.is_subject_to_iae_rules
            else None
        ),
        "states_to_process": states_to_process,
    }


@readonly_view
def dashboard(request, template_name="dashboard/dashboard.html"):
    saved_searches = SavedSearch.add_city_name_attr(request.user.saved_searches.all())
    context = {
        "active_geiq_campaign": None,
        "active_campaigns": [],
        "closed_campaigns": [],
        "end_of_journey_count": None,
        "job_applications_categories": [],
        "can_show_financial_annexes": False,
        "can_show_employee_records": False,
        "can_view_stats_dashboard_widget": stats_utils.can_view_stats_dashboard_widget(request),
        "num_rejected_employee_records": 0,
        "pending_prolongation_requests": None,
        "evaluated_siae_notifications": EvaluatedSiae.objects.none(),
        "saved_searches": saved_searches,
        "siae_suspension_text_with_dates": None,
        "company_search_form": CompanySearchForm(),
        "stalled_job_seekers_count": None,
        "just_enrolled_otp_device_name": None,
        "just_enrolled_otp_alert_id": None,
    }
    # Displayed until the user logs out (the session is flushed) or dismisses it (a variable stored in the browser).
    if just_enrolled_otp_device_name := request.session.get(JUST_ENROLLED_DEVICE_NAME_SESSION_KEY):
        context["just_enrolled_otp_device_name"] = just_enrolled_otp_device_name
        context["just_enrolled_otp_alert_id"] = f"otp-enrollment-alert-{request.user.otp_device.pk}"

    if request.from_employer:
        context.update(_employer_dashboard_context(request))
    elif request.from_prescriber:
        if current_org := request.current_organization:
            context["stalled_job_seekers_count"] = User.objects.assigned_job_seeker_ids(
                request.user,
                request.current_organization,
                stalled=True,
            ).count()
            if current_org.is_authorized:
                context["ITOU_DIAGNOSTIC_URL"] = global_constants.ITOU_DIAGNOSTIC_URL
                context["pending_prolongation_requests"] = ProlongationRequest.objects.filter(
                    prescriber_organization=current_org,
                    status=ProlongationRequestStatus.PENDING,
                ).count()
                # Contracts are not scoped to a company: a prescriber follows the whole IAE journey.
                assigned_job_seekers = User.objects.filter(
                    pk__in=User.objects.assigned_job_seeker_ids(request.user, current_org, archived=False)
                )
                context["end_of_journey_count"] = assigned_job_seekers.at_end_of_journey().count()
    elif request.from_institution:
        current_org = get_current_institution_or_404(request)
        six_months_ago = timezone.now() - timezone.timedelta(days=182)
        for campaign in EvaluationCampaign.objects.for_institution(current_org).viewable():
            if campaign.ended_at is None or campaign.ended_at >= six_months_ago:
                context["active_campaigns"].append(campaign)
            else:
                context["closed_campaigns"].append(campaign)
    elif request.user.is_job_seeker:
        # Force job seekers to complete their profile.
        required_attributes = ["title", "first_name", "last_name", "address_line_1", "post_code", "city"]
        for attr in required_attributes:
            if not getattr(request.user, attr):
                return HttpResponseRedirect(reverse("dashboard:edit_user_info"))
        # A user who used France Connect and has authentified before
        # the deployment of the new "birth_name" field should not be
        # redirected to the profile edit form: they cannot edit their
        # birth name, since it's provided by France Connect.
        #
        # FIXME (dbaty, 2026-11-26): remove the second part of the
        # condition (and `test_job_seeker_with_idp_without_birth_name_redirection`)
        # after the first Monday following the deployment, once we're
        # sure that the session of previously connected users have
        # expired (which will force users to login again through
        # France Connect, which will set their birth name).
        if not request.user.jobseeker_profile.birth_name and not hasattr(
            IdentityProviderToOIDCUserData[request.user.identity_provider],
            "birth_name",
        ):
            return HttpResponseRedirect(reverse("dashboard:edit_user_info"))

        iae_eligibility_diagnosis = EligibilityDiagnosis.objects.last_for_job_seeker(request.user)
        geiq_eligibility_diagnosis = (
            GEIQEligibilityDiagnosis.objects.diagnoses_for(
                job_seeker=request.user,
                for_geiq=None,
                for_job_seeker=True,
            )
            .prefetch_related("selected_administrative_criteria__administrative_criteria")
            .first()
        )

        context |= {
            "iae_eligibility_diagnosis": iae_eligibility_diagnosis,
            "geiq_eligibility_diagnosis": geiq_eligibility_diagnosis,
        }
    return render(request, template_name, context)


def dashboard_stats(request, template_name="dashboard/dashboard_stats.html"):
    if not stats_utils.can_view_stats_dashboard_widget(request):
        return HttpResponseForbidden()

    context = {
        "layout_kind": DashboardStatsLayoutKind.LEGACY,
        "DashboardStatsLayoutKind": DashboardStatsLayoutKind,
        "stats_kpi": None,
    }

    if request.from_employer:
        context["siae_suspension_text_with_dates"] = (
            request.current_organization.get_active_suspension_text_with_dates()
            # Otherwise they cannot be suspended
            if request.current_organization.is_subject_to_iae_rules
            else None
        )
        if stats_utils.can_view_stats_siae(request):
            context.update(
                {
                    "layout_kind": DashboardStatsLayoutKind.EMPLOYER,
                    "can_view_stats_siae_etp": stats_utils.can_view_stats_siae_etp(request),
                    "can_view_stats_siae_beneficiaries": stats_utils.can_view_stats_siae_beneficiaries(request),
                }
            )
    elif request.from_prescriber:
        if stats_utils.can_view_stats_cd(request):
            context["layout_kind"] = DashboardStatsLayoutKind.PRESCRIBER_DEPT
        elif stats_utils.can_view_stats_ft(request):
            context["layout_kind"] = DashboardStatsLayoutKind.PRESCRIBER_FT
        elif stats_utils.can_view_stats_ph(request):
            context.update(
                {
                    "layout_kind": DashboardStatsLayoutKind.PRESCRIBER,
                    "can_view_stats_ph_whitelisted": stats_utils.can_view_stats_ph_whitelisted(request),
                }
            )
            context["layout_kind"] = DashboardStatsLayoutKind.PRESCRIBER
    elif request.from_institution:
        if request.current_organization.kind in [
            InstitutionKind.DGEFP_IAE,
            InstitutionKind.DREETS_IAE,
            InstitutionKind.DDETS_IAE,
        ]:
            context["stats_kpi"] = {
                DatumKey.FLUX_IAE_DATA_UPDATED_AT: caches["stats"].get(DatumKey.FLUX_IAE_DATA_UPDATED_AT),
                DatumKey.JOB_SEEKER_STILL_SEEKING_AFTER_30_DAYS: get_stats_for_institution(
                    request.current_organization, DatumKey.JOB_SEEKER_STILL_SEEKING_AFTER_30_DAYS
                ),
                DatumKey.JOB_APPLICATION_WITH_HIRING_DIFFICULTY: get_stats_for_institution(
                    request.current_organization, DatumKey.JOB_APPLICATION_WITH_HIRING_DIFFICULTY
                ),
                DatumKey.RATE_OF_AUTO_PRESCRIPTION: get_stats_for_institution(
                    request.current_organization,
                    DatumKey.RATE_OF_AUTO_PRESCRIPTION,
                    is_percentage=True,
                ),
            }
        if stats_utils.can_view_stats_dgefp_iae(request):
            context["layout_kind"] = DashboardStatsLayoutKind.DGEFP
        elif stats_utils.can_view_stats_ddets_iae(request) or stats_utils.can_view_stats_dreets_iae(request):
            context["layout_kind"] = DashboardStatsLayoutKind.SD_IAE
        elif stats_utils.can_view_stats_geiq_execution_assessment(request):
            context["layout_kind"] = DashboardStatsLayoutKind.GEIQ

    if context["layout_kind"] is DashboardStatsLayoutKind.LEGACY:
        context.update(
            {
                "can_view_stats_ddets_log": stats_utils.can_view_stats_ddets_log(request),
                "can_view_stats_dihal": stats_utils.can_view_stats_dihal(request),
                "can_view_stats_drihl": stats_utils.can_view_stats_drihl(request),
                "can_view_stats_iae_network": stats_utils.can_view_stats_iae_network(request),
                "can_view_stats_convergence": stats_utils.can_view_stats_convergence(request),
            }
        )
        context["has_view_stats_items"] = any(v for k, v in context.items() if k.startswith("can_view_stats_"))

    return render(request, template_name, context)


class ItouPasswordChangeView(PasswordChangeView):
    """
    https://github.com/pennersr/django-allauth/issues/468
    """

    success_url = reverse_lazy("dashboard:index")


@skip_compliance_checks
@with_triggers_context()
def edit_user_email(request, template_name="dashboard/edit_user_email.html"):
    if request.user.has_sso_provider:
        return HttpResponseForbidden()
    form = EditUserEmailForm(request.user, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        address, _ = EmailAddress.objects.get_or_create(user=request.user, email=form.cleaned_data["email"])
        # Do no update the user email : django allauth will do it when confirming the email.
        send_verification_email_to_address(request, address=address)
        return HttpResponseRedirect(reverse("dashboard:index"))

    return render(request, template_name, {"form": form})


@skip_compliance_checks
@with_triggers_context
def edit_user_info(request, template_name="dashboard/edit_user_info.html"):
    """
    Edit a user.
    """
    dashboard_url = reverse_lazy("dashboard:index")
    prev_url = get_safe_url(request, "prev_url", fallback_url=dashboard_url)
    with_email_tracking_consent = request.user.can_answer_email_tracking_consent
    memberships_formsets = []

    if request.user.is_job_seeker:
        form = EditJobSeekerInfoForm(
            instance=request.user,
            editor=request.user,
            data=request.POST or None,
            back_url=request.get_full_path(),
            with_email_tracking_consent=with_email_tracking_consent,
        )
    else:
        form = EditUserInfoForm(
            instance=request.user,
            data=request.POST or None,
            with_email_tracking_consent=with_email_tracking_consent,
        )
        if request.user.is_professional:
            company_ids = [org.pk for org in request.organizations if isinstance(org, Company)]
            prescriber_organization_ids = [
                org.pk for org in request.organizations if isinstance(org, PrescriberOrganization)
            ]
            company_memberships = (
                request.user.companymembership_set.filter(company_id__in=company_ids)
                .select_related("company")
                .order_by("joined_at")
            )
            prescriber_memberships = (
                request.user.prescribermembership_set.filter(organization_id__in=prescriber_organization_ids)
                .select_related("organization")
                .order_by("joined_at")
            )
            if company_memberships:
                memberships_formsets.append(
                    CompanyMembershipsFormSet(
                        data=request.POST or None,
                        queryset=company_memberships,
                        prefix="company_memberships",
                    )
                )
            if prescriber_memberships:
                memberships_formsets.append(
                    PrescriberMembershipsFormSet(
                        data=request.POST or None,
                        queryset=prescriber_memberships,
                        prefix="prescriber_memberships",
                    )
                )

    if request.method == "POST" and all([form.is_valid(), *[formset.is_valid() for formset in memberships_formsets]]):
        form.save()
        for formset in memberships_formsets:
            formset.save()
        messages.success(request, "Les informations de votre profil ont bien été mises à jour.", extra_tags="toast")
        success_url = get_safe_url(request, "success_url", fallback_url=dashboard_url)
        return HttpResponseRedirect(success_url)

    context = {
        "form": form,
        "memberships_formsets": memberships_formsets,
        "membership_forms": [membership_form for formset in memberships_formsets for membership_form in formset],
        "prev_url": prev_url,
        "preview_mode": False,
    }

    return render(request, template_name, context)


@with_triggers_context
@check_request(lambda request: request.from_employer or request.from_prescriber)
def edit_job_seeker_info(request, job_seeker_public_id, template_name="dashboard/edit_job_seeker_info.html"):
    job_seeker = get_object_or_404(
        User.objects.filter(kind=UserKind.JOB_SEEKER).select_related("jobseeker_profile"),
        public_id=job_seeker_public_id,
    )
    old_email_address = job_seeker.email
    if not can_edit_personal_information(request, job_seeker):
        raise PermissionDenied

    dashboard_url = reverse_lazy("dashboard:index")
    back_url = get_safe_url(request, "back_url", fallback_url=dashboard_url)
    form = EditJobSeekerInfoForm(
        instance=job_seeker,
        editor=request.user,
        data=request.POST or None,
        back_url=request.get_full_path(),
    )
    preview_mode = False

    if request.method == "POST" and form.is_valid():
        # We only display the preview/confirmation modal if the form has been changed
        preview_mode = form.data.get("preview") and form.has_changed()

        if preview_mode is False:
            return HttpResponseRedirect(back_url)

        if form.data.get("confirm"):
            form.save()
            messages.success(request, "Les informations de l’usager ont bien été mises à jour.", extra_tags="toast")
            if "email" in form.changed_data:
                EditJobSeekerEmailNotification(
                    job_seeker,
                    organization=request.current_organization,
                    old_email_address=old_email_address,
                ).send()
            EditJobSeekerInfoNotification(job_seeker, organization=request.current_organization).send()
            return HttpResponseRedirect(back_url)

    context = {
        "form": form,
        "job_seeker": job_seeker,
        "prev_url": back_url,
        "matomo_custom_title": "Informations personnelles du candidat",
        "preview_mode": preview_mode,
    }

    return render(request, template_name, context)


@require_POST
def switch_organization(request):
    next_url = get_safe_url(request, "next_url")

    try:
        key = request.POST["organization_key"]
    except KeyError:
        return HttpResponseBadRequest(b"organization_key is missing")

    if not request.user.is_professional or key not in {
        organization.organization_switch_key for organization in request.organizations
    }:
        raise Http404()

    request.session[global_constants.ITOU_SESSION_CURRENT_ORGANIZATION_KEY] = key
    return HttpResponseRedirect(next_url)


@skip_compliance_checks
def edit_user_notifications(request, template_name="dashboard/edit_user_notifications.html"):
    if request.user.is_staff:
        raise Http404("L'utilisateur admin ne peut gérer ses notifications.")
    elif request.from_institution:
        raise Http404("Ce compte utilisateur ne peut gérer ses notifications.")
    elif request.user.is_job_seeker:
        notification_form = EditUserNotificationForm(user=request.user, structure=None, data=request.POST or None)
    else:
        notification_form = EditUserNotificationForm(
            user=request.user, structure=request.current_organization, data=request.POST or None
        )

    dashboard_url = reverse_lazy("dashboard:index")
    back_url = get_safe_url(request, "back_url", fallback_url=dashboard_url)

    if request.method == "POST" and notification_form.is_valid():
        notification_form.save()
        messages.success(request, "Vos préférences de notifications ont été modifiées.", extra_tags="toast")
        success_url = get_safe_url(request, "success_url", fallback_url=dashboard_url)
        return HttpResponseRedirect(success_url)

    context = {
        "notification_form": notification_form,
        "back_url": back_url,
    }

    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@with_triggers_context
def email_tracking_consent(request, template_name="dashboard/email_tracking_consent.html"):
    """Ask the user whether they consent to email open tracking (tracking pixel).

    Users are redirected here by EmailTrackingConsentMiddleware until they answer, once TermsAcceptanceMiddleware
    no longer redirects them to the terms.
    """
    next_url = get_safe_url(request, "next", fallback_url=reverse("dashboard:index"))
    if not request.user.must_answer_email_tracking_consent:
        return HttpResponseRedirect(next_url)

    form = EmailTrackingConsentForm(data=request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if getattr(request.user, "is_hijacked", False):
            raise PermissionDenied("Seul l’utilisateur peut répondre à cette question.")
        if form.is_valid():
            consent = form.cleaned_data["email_tracking_consent"]
            consent_changed = request.user.set_email_tracking_consent(consent)
            if consent_changed:
                request.user.save(update_fields=["email_tracking_consent", "email_tracking_consent_updated_at"])
            logger.info("user=%d answered the email tracking consent question: consent=%s", request.user.pk, consent)
            return HttpResponseRedirect(next_url)

    return render(request, template_name, {"form": form})


def api_token(request, template_name="dashboard/api_token.html"):
    if not (request.from_employer and request.is_current_organization_admin):
        raise PermissionDenied

    token_is_new = False
    if request.method == "POST":
        deleted = False
        if request.POST.get("action") == "regenerate":
            deleted, _objs = Token.objects.filter(user=request.user).delete()
        token, token_is_new = Token.objects.get_or_create(user=request.user)
        if token_is_new:
            if deleted:
                msg = "Votre token a été regénéré avec succès."
                logger.info("API token regenerated")
            else:
                msg = "Votre nouveau token a été créé avec succès."
                logger.info("API token created")
            messages.success(request, msg, extra_tags="toast")
            NewAPITokenNotification(
                request.user, token_created_at=token.created, request_ip_address=get_client_ip(request)
            ).send()
    else:
        token = Token.objects.filter(user=request.user).first()  # May be None if no token
    if token:
        token_key = token if token_is_new else ("*" * (len(token.key) - 3) + token.key[-3:])
    else:
        token_key = None
    context = {
        "back_url": reverse("dashboard:index"),
        "login_string": TOKEN_ID_STR,
        "token_is_new": token_is_new,
        "token_key": token_key,
        "companies": request.user.companymembership_set.order_by("pk").values(
            "is_admin",
            display_name=Coalesce(NullIf(F("company__brand"), Value("")), F("company__name")),
            uid=F("company__uid"),
        ),
    }

    return render(request, template_name, context)


@method_decorator(skip_compliance_checks, name="dispatch")
class AccountMigrationView(TemplateView):
    template_name = "account/activate_pro_connect_account.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_professional and not request.user.is_staff:
            return HttpResponseRedirect(reverse("dashboard:index"))
        return super().dispatch(request, *args, **kwargs)

    def _get_params(self):
        params = {
            "previous_url": self.request.get_full_path(),
            "user_email": self.request.user.email,
        }
        next = get_safe_url(self.request, REDIRECT_FIELD_NAME)
        if next:
            params["next_url"] = next
        return params

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        params = self._get_params()
        pro_connect_url = reverse("pro_connect:authorize", query=params) if settings.PRO_CONNECT_BASE_URL else None
        context["pro_connect_url"] = pro_connect_url
        return context
