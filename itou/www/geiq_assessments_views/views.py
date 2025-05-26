import enum
import logging
import operator
from functools import partial

from django.conf import settings
from django.contrib import messages
from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.db.models import Case, Count, F, IntegerField, Prefetch, Q, Sum, Value, When
from django.db.models.functions import Greatest
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST

from itou.common_apps.address.departments import DEPARTMENT_TO_REGION, REGIONS
from itou.companies.enums import CompanyKind
from itou.companies.models import Company
from itou.files.models import save_file
from itou.geiq_assessments import sync, tasks
from itou.geiq_assessments.enums import AssessmentContractDetailsTab, AssessmentTransition, InstitutionAction
from itou.geiq_assessments.models import (
    MIN_DAYS_IN_YEAR_FOR_ALLOWANCE,
    Assessment,
    AssessmentCampaign,
    AssessmentInstitutionLink,
    AssessmentState,
    EmployeeContract,
    LabelInfos,
)
from itou.geiq_assessments.notifications import (
    AssessmentFixRequestedForGeiqNotification,
    AssessmentFixRequestedForInstitutionNotification,
    AssessmentReviewedForDREETSLaborInspectorNotification,
    AssessmentReviewedForGeiqNotification,
    AssessmentSubmittedForLaborInspectorNotification,
)
from itou.institutions.enums import InstitutionKind
from itou.institutions.models import Institution, InstitutionMembership
from itou.utils.auth import check_request
from itou.utils.export import to_streaming_response
from itou.utils.pagination import pager
from itou.utils.readonly import http_methods, readonly_view
from itou.www.geiq_assessments_views.export import get_export_format, serialize_employee_contract
from itou.www.geiq_assessments_views.forms import (
    ActionFinancialAssessmentForm,
    AllowanceRefusalJustificationForm,
    AllowanceRequestJustificationForm,
    AskForFixCommentForm,
    AssessmentsFilterForInstitutionForm,
    ContractFilterForm,
    CreateForm,
    GeiqCommentForm,
    ReviewForm,
)


logger = logging.getLogger(__name__)


INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_DETAILS = (
    InstitutionKind.DDETS_GEIQ,
    InstitutionKind.DREETS_GEIQ,
)

INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_LIST = INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_DETAILS + (
    InstitutionKind.DGEFP_GEIQ,
    InstitutionKind.FFGEIQ,
)


def employer_has_access_to_assessments(request):
    """
    Return True if the user can access the GEIQ assessment module.

    Access is restricted to GEIQ organization admins
    """

    if (organization := getattr(request, "current_organization", None)) and organization.kind == CompanyKind.GEIQ:
        return request.is_current_organization_admin
    return False


def get_allowance_stats_for_geiq(assessment, *, for_assessment_details=False):
    extra_stats = (
        {
            "contracts_nb": Count("pk"),
            "contracts_selected_nb": Count("pk", filter=Q(allowance_requested=True)),
            "allowance_of_0_selected_nb": Count(
                "pk", filter=Q(allowance_requested=True, employee__allowance_amount=0)
            ),
            "contracts_awaiting_justification_nb": Count(
                "pk",
                filter=Q(
                    allowance_requested=True,
                    nb_days_in_campaign_year__lt=MIN_DAYS_IN_YEAR_FOR_ALLOWANCE,
                    allowance_request_justification_reason="",
                ),
            ),
        }
        if not for_assessment_details
        else {}
    )
    return EmployeeContract.objects.filter(employee__assessment=assessment).aggregate(
        allowance_of_814_selected_nb=Count("pk", filter=Q(allowance_requested=True, employee__allowance_amount=814)),
        allowance_of_1400_selected_nb=Count("pk", filter=Q(allowance_requested=True, employee__allowance_amount=1400)),
        potential_allowance_amount=Sum("employee__allowance_amount", filter=Q(allowance_requested=True)),
        with_allowance_granted_previous_year_nb=Count("pk", filter=Q(employee__allowance_granted_previous_year=True)),
        **extra_stats,
    )


def get_allowance_stats_for_institution(assessment, *, for_assessment_details=False):
    extra_stats = (
        {
            "apprenticeship_contracts_nb": Count("pk", filter=Q(other_data__nature_contrat__libelle_abr="CAPP")),
            "apprenticeship_contracts_selected_nb": Count(
                "pk", filter=Q(other_data__nature_contrat__libelle_abr="CAPP", allowance_granted=True)
            ),
            "professionalization_contracts_nb": Count("pk", filter=Q(other_data__nature_contrat__libelle_abr="CPRO")),
            "professionalization_contracts_selected_nb": Count(
                "pk", filter=Q(other_data__nature_contrat__libelle_abr="CPRO", allowance_granted=True)
            ),
            "contracts_with_90_days_in_assessment_year_nb": Count(
                "pk", filter=Q(nb_days_in_campaign_year__gte=MIN_DAYS_IN_YEAR_FOR_ALLOWANCE)
            ),
            "contracts_with_90_days_in_assessment_year_selected_nb": Count(
                "pk", filter=Q(nb_days_in_campaign_year__gte=MIN_DAYS_IN_YEAR_FOR_ALLOWANCE, allowance_granted=True)
            ),
        }
        if for_assessment_details
        else {
            "allowance_of_0_nb": Count("pk", filter=Q(employee__allowance_amount=0)),
            "allowance_of_0_selected_nb": Count("pk", filter=Q(employee__allowance_amount=0, allowance_granted=True)),
            "contracts_awaiting_justification_nb": Count(
                "pk", filter=Q(allowance_granted=False, allowance_refusal_reason="")
            ),
        }
    )
    return EmployeeContract.objects.filter(employee__assessment=assessment, allowance_requested=True).aggregate(
        contracts_nb=Count("pk"),  # submitted contracts nb
        contracts_selected_nb=Count("pk", filter=Q(allowance_granted=True)),  # accepted contracts nb
        allowance_of_814_nb=Count("pk", filter=Q(employee__allowance_amount=814)),
        allowance_of_814_selected_nb=Count("pk", filter=Q(employee__allowance_amount=814, allowance_granted=True)),
        allowance_of_1400_nb=Count("pk", filter=Q(employee__allowance_amount=1400)),
        allowance_of_1400_selected_nb=Count("pk", filter=Q(employee__allowance_amount=1400, allowance_granted=True)),
        potential_allowance_amount=Sum("employee__allowance_amount", filter=Q(allowance_granted=True)),
        with_allowance_granted_previous_year_nb=Count("pk", filter=Q(employee__allowance_granted_previous_year=True)),
        **extra_stats,
    )


def get_dreets_memberships_for_assessment(assessment):
    return InstitutionMembership.objects.filter(
        institution__kind=InstitutionKind.DREETS_GEIQ,
        institution__assessment_links__assessment=assessment,
    ).select_related("user")


@readonly_view
@check_request(employer_has_access_to_assessments)
def list_for_geiq(request, template_name="geiq_assessments_views/list_for_geiq.html"):
    assessments = (
        Assessment.objects.filter(companies=request.current_organization)
        .select_related("campaign", "created_by")
        .prefetch_related(
            Prefetch(
                "institution_links",
                queryset=AssessmentInstitutionLink.objects.select_related("institution"),
            ),
        )
        .order_by("created_at", "pk")  # pk to stabilize order on exceptional created_at duplicates
    )
    context = {
        "assessments": assessments,
        "current_campaign": AssessmentCampaign.objects.filter(year=timezone.localdate().year - 1).first(),
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(employer_has_access_to_assessments)
def create_assessment(request, template_name="geiq_assessments_views/create.html"):
    organization_siret = request.current_organization.siret
    current_campaign = AssessmentCampaign.objects.filter(year=timezone.localdate().year - 1).first()
    if not current_campaign or not current_campaign.is_open:
        raise PermissionDenied
    campaign_label_infos = LabelInfos.objects.filter(campaign=current_campaign).first()
    label_data = campaign_label_infos.data if campaign_label_infos else []
    for geiq_data in label_data:
        if organization_siret in [geiq_data["siret"], *(antenna["siret"] for antenna in geiq_data["antennes"])]:
            geiq_info = geiq_data
            break
    else:
        geiq_info = None

    context = {
        "siret": organization_siret,
        "campaign_label_infos": campaign_label_infos,
        "geiq_info": geiq_info,
        "conflicting_antennas": [],
    }
    if geiq_info is None:
        return render(request, template_name, context)

    antenna_names = {antenna_info["id"]: antenna_info["nom"] for antenna_info in geiq_info["antennes"]}
    antenna_sirets = {antenna_info["id"]: antenna_info["siret"] for antenna_info in geiq_info["antennes"]}
    antenna_postcodes = {antenna_info["id"]: antenna_info["cp"] for antenna_info in geiq_info["antennes"]}
    campaign_qs = AssessmentCampaign.objects.filter(pk=campaign_label_infos.campaign_id)
    # Take a lock on the campaign to prevent concurrent creation
    campaign = (
        campaign_qs.select_for_update(of=("self",), no_key=True).get()
        if request.method == "POST"
        else campaign_qs.get()
    )
    existing_antenna_ids = set()
    existing_main_geiq = False
    # Check existing assessments
    for existing_assessment in Assessment.objects.filter(campaign=campaign, label_geiq_id=geiq_info["id"]).only(
        "with_main_geiq", "label_antennas"
    ):
        existing_antenna_ids.update(
            [antenna["id"] for antenna in existing_assessment.label_antennas]
            if existing_assessment.label_antennas
            else []
        )
        existing_main_geiq |= existing_assessment.with_main_geiq

    create_form = CreateForm(
        antenna_names=antenna_names,
        antenna_sirets=antenna_sirets,
        existing_antenna_ids=existing_antenna_ids,
        existing_main_geiq=existing_main_geiq,
        geiq_name=geiq_info["nom"],
        geiq_siret=geiq_info.get("siret"),
        data=request.POST or None,
    )

    conflicting_antennas = create_form.conflicting_antennas()
    if request.method == "POST" and create_form.is_valid() and not conflicting_antennas:
        antenna_sirets = {antenna_info["id"]: antenna_info["siret"] for antenna_info in geiq_info["antennes"]}
        label_antennas = []
        sirets = set()
        if create_form.cleaned_data.get("main_geiq"):
            if geiq_siret := geiq_info["siret"]:
                sirets.add(geiq_siret)

        for antenna_id, antenna_name in antenna_names.items():
            if create_form.cleaned_data.get(create_form.get_antenna_field(antenna_id)):
                label_antennas.append(
                    {"id": antenna_id, "name": antenna_name, "post_code": antenna_postcodes[antenna_id]}
                )
                if antenna_siret := antenna_sirets[antenna_id]:
                    sirets.add(antenna_siret)

        ddets = create_form.cleaned_data["ddets"]
        dreets = create_form.cleaned_data["dreets"]

        assessment = Assessment.objects.create(
            created_by=request.user,
            campaign=campaign,
            label_geiq_name=geiq_info["nom"],
            label_geiq_id=geiq_info["id"],
            label_geiq_post_code=geiq_info["cp"],
            label_antennas=sorted(label_antennas, key=operator.itemgetter("id")),  # Stable order to detect duplicates
            with_main_geiq=create_form.cleaned_data["main_geiq"],
        )
        assessment.companies.add(request.current_organization)
        for company in (
            Company.objects.filter(kind=CompanyKind.GEIQ, siret__in=filter(None, sirets))
            .exclude(pk=request.current_organization.pk)
            .all()
        ):
            assessment.companies.add(company)

        ddets_dreets = (
            Institution.objects.filter(
                kind=InstitutionKind.DREETS_GEIQ, department__in=REGIONS[DEPARTMENT_TO_REGION[ddets.department]]
            ).first()
            if ddets
            else None
        )
        if ddets:
            AssessmentInstitutionLink.objects.create(assessment=assessment, institution=ddets, with_convention=True)

        if dreets:
            AssessmentInstitutionLink.objects.create(assessment=assessment, institution=dreets, with_convention=True)
        if ddets_dreets and ddets_dreets != dreets:
            AssessmentInstitutionLink.objects.create(
                assessment=assessment, institution=ddets_dreets, with_convention=False
            )
        logger.info(
            "user=%s created assessment=%s", request.user.pk, assessment.pk, extra={"geiq_assessment": assessment.pk}
        )
        # Assessment creation immediately triggers the retrieval of the files.
        for file_field in tasks.SYNC_FILE_API_METHOD:
            # Useful for tests because we can inspect the callbacks using `django_capture_on_commit_callbacks`.
            transaction.on_commit(partial(tasks.sync_assessment_file, assessment.pk, file_field=file_field))
        return HttpResponseRedirect(reverse("geiq_assessments_views:details_for_geiq", kwargs={"pk": assessment.pk}))

    context["conflicting_antennas"] = conflicting_antennas
    context["form"] = create_form
    return render(request, template_name, context)


class AssessmentDetailsTab(models.TextChoices):
    MAIN = "main", "Mon dossier"
    KPI = "kpi", "Indicateurs clés"
    RESULT = "result", "Résultat"


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(employer_has_access_to_assessments)
def assessment_details_for_geiq(request, pk, template_name="geiq_assessments_views/assessment_details_for_geiq.html"):
    assessment = get_object_or_404(
        Assessment.objects.select_related("campaign")
        .filter(companies=request.current_organization)
        .prefetch_related(
            Prefetch(
                "institution_links",
                queryset=AssessmentInstitutionLink.objects.select_related("institution").order_by("institution__kind"),
            )
        ),
        pk=pk,
    )

    if request.method == "POST":
        if assessment.submitted_at:
            messages.info(request, "Ce bilan a déjà été soumis. Vous ne pouvez plus le modifier.")
        elif missing_actions := assessment.missing_actions_to_submit():
            messages.warning(
                request,
                f"Ce bilan ne peut pas encore être soumis. Ces actions sont manquantes : {','.join(missing_actions)}",
            )
        else:
            assessment.submit(user=request.user)
            # Preselect contracts for institution validation, those that have not been already refused with a reason
            EmployeeContract.objects.filter(employee__assessment=assessment, allowance_refusal_reason="").update(
                allowance_granted=F("allowance_requested")
            )
            institution_members = {
                membership.user
                for membership in InstitutionMembership.objects.filter(
                    institution__in=[link.institution_id for link in assessment.institution_links.all()],
                ).select_related("user")
            }
            for member in institution_members:
                AssessmentSubmittedForLaborInspectorNotification(member, assessment=assessment).send()
            return HttpResponseRedirect(
                reverse("geiq_assessments_views:details_for_geiq", kwargs={"pk": assessment.pk})
            )

    conventionned_institutions = assessment.conventionned_institutions()
    if not conventionned_institutions:
        # This shouldn't happen
        institution_to_contact = "l’institution référente"
    elif len(conventionned_institutions) == 1:
        institution_to_contact = f"la {conventionned_institutions[0]}"
    else:
        institution_to_contact = (
            "la "
            + ", la ".join(str(institution) for institution in conventionned_institutions[:-1])
            + f" ou la {conventionned_institutions[-1]}"
        )

    failsafe_cache = caches["failsafe"]
    context = {
        "assessment": assessment,
        "back_url": reverse("geiq_assessments_views:list_for_geiq"),
        "matomo_custom_title": "Bilan d’exécution - page de detail GEIQ",
        "active_tab": AssessmentDetailsTab.MAIN,
        "PILOTAGE_INSTITUTION_EMAIL_CONTACT": settings.PILOTAGE_INSTITUTION_EMAIL_CONTACT,
        "institution_to_contact": institution_to_contact,
        "summary_document_error": not assessment.summary_document_file_id
        and bool(failsafe_cache.get(tasks.file_error_cache_key(assessment.pk, "summary_document_file"))),
        "structure_financial_assessment_error": not assessment.structure_financial_assessment_file_id
        and bool(failsafe_cache.get(tasks.file_error_cache_key(assessment.pk, "structure_financial_assessment_file"))),
    }
    if assessment.contracts_selection_validated_at:
        context["stats"] = get_allowance_stats_for_geiq(assessment, for_assessment_details=True)
    return render(request, template_name, context)


@readonly_view
@check_request(lambda request: employer_has_access_to_assessments(request) or request.from_institution)
def assessment_get_file(request, pk, *, file_field):
    if request.from_employer:
        filter_kwargs = {"companies": request.current_organization}
    elif request.from_institution:
        filter_kwargs = {"institutions": request.current_organization, "submitted_at__isnull": False}
    else:
        raise Http404  # This should never happen thanks to check_request
    assessments = Assessment.objects.filter(**filter_kwargs).select_related("campaign")
    assessment = get_object_or_404(assessments, pk=pk)
    match file_field:
        # case "summary_document_file":
        #    filename = assessment.summary_document_filename()
        # case "structure_financial_assessment_file":
        #    filename = assessment.structure_financial_assessment_filename()
        case "action_financial_assessment_file":
            filename = assessment.action_financial_assessment_filename()
        case _:
            raise Http404
    file = getattr(assessment, file_field)
    if file is None:
        raise Http404
    return HttpResponseRedirect(
        file.url(
            parameters={
                "ResponseContentDisposition": content_disposition_header(as_attachment=False, filename=filename)
            }
        )
    )


@require_POST
@check_request(employer_has_access_to_assessments)
def assessment_sync_file(request, pk, *, file_field):
    assessment = get_object_or_404(Assessment.objects.filter(companies=request.current_organization), pk=pk)

    match file_field:
        case "summary_document_file":
            template_name = "geiq_assessments_views/includes/summary_document_box.html"
        case "structure_financial_assessment_file":
            template_name = "geiq_assessments_views/includes/structure_financial_assessment_box.html"
        case _:
            raise Http404

    error = False
    syncing = False
    if not getattr(assessment, file_field):
        error = caches["failsafe"].get(tasks.file_error_cache_key(assessment.pk, file_field))
        if not error:
            # We schedule the retrieval then let the front poll until the file is available (or an error is cached).
            tasks.sync_assessment_file(assessment.pk, file_field=file_field)
            syncing = True
    context = {"assessment": assessment, "error": error, "syncing": syncing}
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(employer_has_access_to_assessments)
def upload_action_financial_assessment(
    request, pk, template_name="geiq_assessments_views/action_financial_assessment_upload.html"
):
    assessment = get_object_or_404(
        Assessment.objects.filter(companies=request.current_organization, submitted_at__isnull=True), pk=pk
    )
    form = ActionFinancialAssessmentForm(data=request.POST or None, files=request.FILES or None)
    back_url = reverse("geiq_assessments_views:details_for_geiq", kwargs={"pk": assessment.pk})
    context = {
        "assessment": assessment,
        "form": form,
        "back_url": back_url,
    }
    if request.method == "POST" and form.is_valid():
        assessment_pdf = form.cleaned_data["assessment_file"]
        assessment.action_financial_assessment_file = save_file(folder="geiq-assessments/", file=assessment_pdf)
        assessment.save(update_fields=("action_financial_assessment_file",))
        return HttpResponseRedirect(back_url)
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(employer_has_access_to_assessments)
def assessment_comment(request, pk, template_name="geiq_assessments_views/assessment_comment.html"):
    assessment = get_object_or_404(
        Assessment.objects.filter(companies=request.current_organization, submitted_at__isnull=True), pk=pk
    )
    form = GeiqCommentForm(instance=assessment, data=request.POST or None)
    back_url = reverse("geiq_assessments_views:details_for_geiq", kwargs={"pk": assessment.pk})
    context = {
        "assessment": assessment,
        "form": form,
        "back_url": back_url,
    }
    if request.method == "POST" and form.is_valid():
        form.save()
        logger.info(
            "user=%s updated the comment of assessment=%s",
            request.user.pk,
            assessment.pk,
            extra={"geiq_assessment": assessment.pk},
        )
        return HttpResponseRedirect(back_url)
    return render(request, template_name, context)


@require_POST
@check_request(employer_has_access_to_assessments)
def assessment_contracts_sync(request, pk):
    assessment = get_object_or_404(Assessment.objects.filter(companies=request.current_organization), pk=pk)

    context = {"assessment": assessment, "active_tab": AssessmentDetailsTab.MAIN, "error": False}
    if not assessment.contracts_synced_at:
        # Only sync if the file is not already set
        try:
            context["assessment"] = sync.sync_employee_and_contracts(assessment)
        except Exception as e:
            # (ImproperlyConfigured, geiq_label.LabelAPIError) are expected
            # but letting other exceptions slip breaks the interface so better catch them all
            logger.exception("Exception while trying to retrieve contracts infos from label API - exception=%s", e)
            context["error"] = True
    return render(request, "geiq_assessments_views/includes/contracts_box.html", context)


class ContractsAction(enum.StrEnum):
    VALIDATE = "validate"
    INVALIDATE = "invalidate"

    # Make the Enum work in Django's templates
    # See :
    # - https://docs.djangoproject.com/en/dev/ref/templates/api/#variables-and-lookups
    # - https://github.com/django/django/pull/12304
    do_not_call_in_templates = enum.nonmember(True)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(lambda request: employer_has_access_to_assessments(request) or request.from_institution)
def assessment_contracts_list(request, pk, template_name="geiq_assessments_views/assessment_contracts_list.html"):
    if request.from_employer:
        filter_kwargs = {"companies": request.current_organization}
        contract_filter_kwargs = {}
    elif request.from_institution:
        filter_kwargs = {"institutions": request.current_organization, "submitted_at__isnull": False}
        contract_filter_kwargs = {"allowance_requested": True}
    else:
        raise Http404  # This should never happen thanks to check_request
    assessment = get_object_or_404(Assessment.objects.filter(**filter_kwargs).select_related("campaign"), pk=pk)

    back_url, can_validate, can_invalidate, stats = None, False, False, None  # defined to please the linters
    if request.from_employer:
        stats = get_allowance_stats_for_geiq(assessment, for_assessment_details=False)
        back_url = reverse("geiq_assessments_views:details_for_geiq", kwargs={"pk": assessment.pk})
        if not assessment.submitted_at:
            can_validate = not assessment.contracts_selection_validated_at
            can_invalidate = not can_validate
    elif request.from_institution:
        stats = get_allowance_stats_for_institution(assessment, for_assessment_details=False)
        back_url = reverse("geiq_assessments_views:details_for_institution", kwargs={"pk": assessment.pk})
        if not assessment.reviewed_at:
            can_validate = not assessment.grants_selection_validated_at
            can_invalidate = not can_validate

    if request.method == "POST":
        try:
            action = ContractsAction(request.POST.get("action"))
        except ValueError:
            raise Http404
        if action == ContractsAction.VALIDATE:
            if not can_validate or stats["contracts_awaiting_justification_nb"]:
                raise PermissionDenied
            if request.from_employer:
                assessment.contracts_selection_validated_at = timezone.now()
                assessment.save(update_fields=("contracts_selection_validated_at",))
                logger.info(
                    "user=%s validated the contract selection of assessment=%s",
                    request.user.pk,
                    assessment.pk,
                    extra={"geiq_assessment": assessment.pk},
                )
            elif request.from_institution:
                assessment.grants_selection_validated_at = timezone.now()
                assessment.save(update_fields=("grants_selection_validated_at",))
                logger.info(
                    "user=%s validated the contract selection of assessment=%s",
                    request.user.pk,
                    assessment.pk,
                    extra={"geiq_assessment": assessment.pk},
                )
            next_url = back_url
        elif action == ContractsAction.INVALIDATE:
            if not can_invalidate:
                raise PermissionDenied
            if request.from_employer:
                assessment.contracts_selection_validated_at = None
                assessment.save(update_fields=("contracts_selection_validated_at",))
                logger.info(
                    "user=%s invalidated the contract selection of assessment=%s",
                    request.user.pk,
                    assessment.pk,
                    extra={"geiq_assessment": assessment.pk},
                )
            elif request.from_institution:
                assessment.grants_selection_validated_at = None
                assessment.decision_validated_at = None
                assessment.save(update_fields=("decision_validated_at", "grants_selection_validated_at"))
                logger.info(
                    "user=%s invalidated the contract selection of assessment=%s",
                    request.user.pk,
                    assessment.pk,
                    extra={"geiq_assessment": assessment.pk},
                )
            next_url = request.path
        else:
            # Unreachable code
            raise Http404

        return HttpResponseRedirect(next_url)

    contracts_qs = (
        EmployeeContract.objects.filter(employee__assessment=assessment, **contract_filter_kwargs)
        .select_related("employee__assessment")
        .order_by("employee__last_name", "employee__first_name")
    )

    # Initializing the filter form with the raw parameters
    filters_form = ContractFilterForm(data=request.GET, employee_contracts_qs=contracts_qs)

    contracts_qs = filters_form.filter(contracts_qs)

    contracts_page = pager(
        contracts_qs,
        request.GET.get("page"),
        items_per_page=settings.PAGE_SIZE_LARGE,
    )
    context = {
        "assessment": assessment,
        "back_url": back_url,
        "contracts_page": contracts_page,
        "campaign_year": assessment.campaign.year,
        "previous_campaign_year": assessment.campaign.year - 1,
        "can_validate": can_validate,
        "can_invalidate": can_invalidate,
        "ContractsAction": ContractsAction,
        "stats": stats,
        "filters_form": filters_form,
    }
    if request.htmx:
        template_name += "#contracts-results-table"
    return render(request, template_name, context)


@readonly_view
@check_request(lambda request: employer_has_access_to_assessments(request) or request.from_institution)
def assessment_contracts_export(request, pk, include_unselected_by_geiq):
    contract_filter_kwargs = {}
    if request.from_employer:
        if include_unselected_by_geiq:
            raise Http404
        filter_kwargs = {"companies": request.current_organization}
    elif request.from_institution:
        filter_kwargs = {"institutions": request.current_organization, "submitted_at__isnull": False}
        if not include_unselected_by_geiq:
            contract_filter_kwargs = {"allowance_requested": True}
    else:
        raise Http404  # This should never happen thanks to check_request
    assessment = get_object_or_404(Assessment.objects.filter(**filter_kwargs).select_related("campaign"), pk=pk)
    contracts_qs = (
        EmployeeContract.objects.filter(employee__assessment=assessment, **contract_filter_kwargs)
        .select_related("employee__assessment__campaign")
        .prefetch_related("employee__prequalifications")
        .order_by("employee__last_name", "employee__first_name", "start_at", "pk")
    )
    export_format = get_export_format(request, include_unselected_by_geiq)

    header_map = {
        "Nombre de jours réalisés en N-2": f"Nombre de jours réalisés en {assessment.campaign.year - 1}",
        "Nombre de jours réalisés en N-1": f"Nombre de jours réalisés en {assessment.campaign.year}",
        "Nombre de jours réalisés en N": f"Nombre de jours réalisés en {assessment.campaign.year + 1}",
    }
    headers = [header_map.get(k, k) for k in export_format.keys()]
    return to_streaming_response(
        contracts_qs,
        f"Contrats - {assessment.label_geiq_name} - {timezone.localdate().isoformat()}",
        headers,
        partial(serialize_employee_contract, export_format=export_format),
        columns=[column.export_format for column in export_format.values()],
    )


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(lambda request: employer_has_access_to_assessments(request) or request.from_institution)
def assessment_contracts_details(
    request, contract_pk, tab, template_name="geiq_assessments_views/assessment_contracts_details.html"
):
    try:
        details_tab = AssessmentContractDetailsTab(tab)
    except ValueError:
        raise Http404
    if request.from_employer:
        if tab not in AssessmentContractDetailsTab.get_employer_tabs():
            raise Http404
        filter_kwargs = {"employee__assessment__companies": request.current_organization}
    elif request.from_institution:
        if tab not in AssessmentContractDetailsTab.get_institution_tabs():
            raise Http404
        filter_kwargs = {
            "employee__assessment__institutions": request.current_organization,
            "employee__assessment__submitted_at__isnull": False,
            "allowance_requested": True,
        }
    else:
        raise Http404  # This should never happen thanks to check_request
    contract_qs = EmployeeContract.objects.filter(**filter_kwargs).select_related("employee__assessment__campaign")
    if details_tab == AssessmentContractDetailsTab.SUPPORT_AND_TRAINING:
        contract_qs = contract_qs.prefetch_related("employee__prequalifications")
    contract = get_object_or_404(contract_qs, pk=contract_pk)

    editable = False
    context = {}
    if request.from_employer:
        if not contract.employee.assessment.submitted_at:
            editable = not contract.employee.assessment.contracts_selection_validated_at
        if details_tab == AssessmentContractDetailsTab.ALLOWANCE_REQUEST_JUSTIFICATION:
            if not contract.requires_justification:
                raise Http404  # Tab is displayed and accessible only if the contract requires justification.
            allowance_request_justification_form = AllowanceRequestJustificationForm(
                data=request.POST or None,
                initial={
                    "allowance_request_reason": contract.allowance_request_justification_reason,
                    "allowance_request_details": contract.allowance_request_justification_details,
                },
            )
            if contract.employee.assessment.contracts_selection_validated_at:
                for fieldname in allowance_request_justification_form.fields:
                    allowance_request_justification_form.fields[fieldname].disabled = True
            context |= {"allowance_request_justification_form": allowance_request_justification_form}
            if request.method == "POST":
                if allowance_request_justification_form.is_valid():
                    if contract.employee.assessment.contracts_selection_validated_at:
                        messages.error(
                            request,
                            "La sélection des contrats a déjà été validée : "
                            "vous ne pouvez plus modifier le motif de sollicitation de l’aide pour ce contrat.",
                        )
                    else:
                        contract.allowance_request_justification_reason = (
                            allowance_request_justification_form.cleaned_data["allowance_request_reason"]
                        )
                        contract.allowance_request_justification_details = (
                            allowance_request_justification_form.cleaned_data["allowance_request_details"]
                        )
                        contract.save(
                            update_fields=(
                                "allowance_request_justification_reason",
                                "allowance_request_justification_details",
                            )
                        )
                    return HttpResponseRedirect(
                        reverse(
                            "geiq_assessments_views:assessment_contracts_details",
                            kwargs={
                                "contract_pk": str(contract.pk),
                                "tab": AssessmentContractDetailsTab.CONTRACT.value,
                            },
                        )
                    )
    elif request.from_institution:
        if not contract.employee.assessment.reviewed_at:
            editable = not contract.employee.assessment.grants_selection_validated_at
        if details_tab == AssessmentContractDetailsTab.ALLOWANCE_REFUSAL_JUSTIFICATION:
            if contract.allowance_granted:
                raise Http404
            allowance_refusal_justification_form = AllowanceRefusalJustificationForm(
                data=request.POST
                if request.POST.get("action") == InstitutionAction.ALLOWANCE_REFUSAL_JUSTIFICATION
                else None,
                initial={
                    "allowance_refusal_reason": contract.allowance_refusal_reason,
                    "allowance_refusal_details": contract.allowance_refusal_details,
                },
            )
            if contract.employee.assessment.grants_selection_validated_at:
                for fieldname in allowance_refusal_justification_form.fields:
                    allowance_refusal_justification_form.fields[fieldname].disabled = True
            context |= {"allowance_refusal_justification_form": allowance_refusal_justification_form}

        if request.method == "POST":
            try:
                action = InstitutionAction(request.POST.get("action"))
            except ValueError:
                raise Http404

            if action in [InstitutionAction.REFUSE_ALLOWANCE, InstitutionAction.GRANT_ALLOWANCE]:
                redirect_to_tab = None
                if contract.employee.assessment.grants_selection_validated_at:
                    messages.error(
                        request,
                        "La sélection des contrats a déjà été validée : "
                        "vous ne pouvez plus accorder ou refuser l’aide pour ce contrat.",
                    )
                elif action is InstitutionAction.REFUSE_ALLOWANCE:
                    contract.allowance_granted = False
                    contract.save(update_fields=("allowance_granted",))
                    redirect_to_tab = AssessmentContractDetailsTab.ALLOWANCE_REFUSAL_JUSTIFICATION.value
                elif action is InstitutionAction.GRANT_ALLOWANCE:
                    contract.allowance_granted = True
                    contract.allowance_refusal_reason = ""
                    contract.allowance_refusal_details = ""
                    contract.save(
                        update_fields=(
                            "allowance_granted",
                            "allowance_refusal_reason",
                            "allowance_refusal_details",
                        )
                    )
                    if details_tab == AssessmentContractDetailsTab.ALLOWANCE_REFUSAL_JUSTIFICATION:
                        redirect_to_tab = AssessmentContractDetailsTab.EMPLOYEE.value
                if redirect_to_tab:
                    return HttpResponseRedirect(
                        reverse(
                            "geiq_assessments_views:assessment_contracts_details",
                            kwargs={"contract_pk": str(contract.pk), "tab": redirect_to_tab},
                        )
                    )

            elif action is InstitutionAction.ALLOWANCE_REFUSAL_JUSTIFICATION:
                if details_tab != AssessmentContractDetailsTab.ALLOWANCE_REFUSAL_JUSTIFICATION:
                    raise Http404
                if allowance_refusal_justification_form.is_valid():
                    if contract.employee.assessment.grants_selection_validated_at:
                        messages.error(
                            request,
                            "La sélection des contrats a déjà été validée : "
                            "vous ne pouvez plus modifier le motif de refus.",
                        )
                    else:
                        contract.allowance_refusal_reason = allowance_refusal_justification_form.cleaned_data[
                            "allowance_refusal_reason"
                        ]
                        contract.allowance_refusal_details = allowance_refusal_justification_form.cleaned_data[
                            "allowance_refusal_details"
                        ]
                        contract.save(update_fields=("allowance_refusal_reason", "allowance_refusal_details"))

    context |= {
        "back_url": reverse(
            "geiq_assessments_views:assessment_contracts_list", kwargs={"pk": contract.employee.assessment.pk}
        ),
        "assessment": contract.employee.assessment,
        "editable": editable,
        "contract": contract,
        "matomo_custom_title": f"Bilan d’exécution - page de detail d’un contrat - {tab}",
        "active_tab": details_tab,
        "MIN_DAYS_IN_YEAR_FOR_ALLOWANCE": MIN_DAYS_IN_YEAR_FOR_ALLOWANCE,
    }
    return render(request, template_name, context)


@require_POST
@check_request(lambda request: employer_has_access_to_assessments(request) or request.from_institution)
def assessment_contracts_toggle(
    request, contract_pk, new_value, template_name="geiq_assessments_views/includes/contracts_switch.html"
):
    back_url = None

    if request.from_employer:
        filter_kwargs = {"employee__assessment__companies": request.current_organization}
    elif request.from_institution:
        filter_kwargs = {
            "employee__assessment__institutions": request.current_organization,
            "employee__assessment__submitted_at__isnull": False,
            "allowance_requested": True,
        }
    else:
        raise Http404  # This should never happen thanks to check_request
    contract = get_object_or_404(
        EmployeeContract.objects.filter(**filter_kwargs)
        .select_related("employee__assessment")
        .select_for_update(of=("self",), no_key=True),
        pk=contract_pk,
    )
    assessment = contract.employee.assessment
    if (
        request.from_employer
        and not assessment.contracts_selection_validated_at
        and contract.allowance_requested != new_value
    ):
        contract.allowance_requested = new_value
        contract.save(update_fields=("allowance_requested",))
    elif (
        request.from_institution
        and not assessment.grants_selection_validated_at
        and contract.allowance_granted != new_value
    ):
        contract.allowance_granted = new_value
        updated_fields = ["allowance_granted"]
        if contract.allowance_granted and contract.allowance_refusal_reason:
            contract.allowance_refusal_reason = ""
            contract.allowance_refusal_details = ""
            updated_fields += ["allowance_refusal_reason", "allowance_refusal_details"]
        contract.save(update_fields=updated_fields)

    # For the buttons not relying on HTMX (i.e. cards/boxes inside contract details tabs).
    if not request.htmx:
        tab = AssessmentContractDetailsTab.CONTRACT
        if contract.requires_justification and not contract.allowance_request_justification_reason:
            tab = AssessmentContractDetailsTab.ALLOWANCE_REQUEST_JUSTIFICATION
        if contract.employee.assessment.contracts_selection_validated_at:
            messages.error(
                request,
                "La sélection des contrats a déjà été validée : "
                "vous ne pouvez plus modifier le statut de sollicitation de l’aide pour ce contrat.",
            )
        return HttpResponseRedirect(
            reverse(
                "geiq_assessments_views:assessment_contracts_details",
                kwargs={"contract_pk": contract.pk, "tab": tab.value},
            )
        )

    stats = None
    if request.from_employer:
        stats = get_allowance_stats_for_geiq(assessment, for_assessment_details=False)
        back_url = reverse("geiq_assessments_views:details_for_geiq", kwargs={"pk": assessment.pk})
    elif request.from_institution:
        stats = get_allowance_stats_for_institution(assessment, for_assessment_details=False)
        back_url = reverse("geiq_assessments_views:details_for_institution", kwargs={"pk": assessment.pk})

    context = {
        "assessment": assessment,
        "contract": contract,
        "editable": True,
        "value": new_value,
        "stats": stats,
        "ContractsAction": ContractsAction,
        "back_url": back_url,
    }
    return render(request, template_name, context)


@readonly_view
@check_request(employer_has_access_to_assessments)
def assessment_kpi(request, pk, template_name="geiq_assessments_views/assessment_kpi.html"):
    assessment = get_object_or_404(
        Assessment.objects.filter(contracts_synced_at__isnull=False)
        .filter(companies=request.current_organization)
        .prefetch_related(
            Prefetch(
                "institution_links",
                queryset=AssessmentInstitutionLink.objects.select_related("institution"),
            ),
        ),
        pk=pk,
    )

    context = {
        "assessment": assessment,
        "back_url": reverse("geiq_assessments_views:list_for_geiq"),
        "matomo_custom_title": "Bilan d’exécution - onglet des indicateurs clés",
        "active_tab": AssessmentDetailsTab.KPI,
    }
    return render(request, template_name, context)


@readonly_view
@check_request(employer_has_access_to_assessments)
def assessment_result(request, pk, template_name="geiq_assessments_views/assessment_result.html"):
    assessment = get_object_or_404(
        Assessment.objects.filter(final_reviewed_at__isnull=False)
        .filter(companies=request.current_organization)
        .prefetch_related(
            Prefetch(
                "institution_links",
                queryset=AssessmentInstitutionLink.objects.select_related("institution"),
            ),
        ),
        pk=pk,
    )

    stats = EmployeeContract.objects.filter(employee__assessment=assessment, allowance_requested=True).aggregate(
        allowance_of_814_nb=Count("pk", filter=Q(employee__allowance_amount=814, allowance_granted=True)),
        allowance_of_814_submitted_nb=Count("pk", filter=Q(employee__allowance_amount=814)),
        allowance_of_1400_nb=Count("pk", filter=Q(employee__allowance_amount=1400, allowance_granted=True)),
        allowance_of_1400_submitted_nb=Count("pk", filter=Q(employee__allowance_amount=1400)),
        potential_allowance_amount=Sum("employee__allowance_amount", filter=Q(allowance_granted=True)),
    )

    context = {
        "assessment": assessment,
        "back_url": reverse("geiq_assessments_views:list_for_geiq"),
        "matomo_custom_title": "Bilan d’exécution - onglet des indicateurs clés",
        "active_tab": AssessmentDetailsTab.RESULT,
        "abs_balance_amount": abs(assessment.granted_amount - assessment.advance_amount),
        "stats": stats,
    }
    return render(request, template_name, context)


@readonly_view
@check_request(lambda request: request.from_institution)
def list_for_institution(request, template_name="geiq_assessments_views/list_for_institution.html"):
    organization_kind = request.current_organization.kind
    if organization_kind not in INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_LIST:
        raise Http404
    if organization_kind in (InstitutionKind.DGEFP_GEIQ, InstitutionKind.FFGEIQ):
        filters = {}  # can list all assessments
        annotate_kwargs = {"can_view_amounts": Q(final_reviewed_at__isnull=False)}
    else:
        filters = {"institutions": request.current_organization}
        annotate_kwargs = {"can_view_amounts": Q(reviewed_at__isnull=False)}
    assessments = (
        Assessment.objects.filter(**filters)
        .select_related("campaign")
        .prefetch_related("institution_links__institution")
        .annotate(
            contracts_nb=Count("employees__contracts", filter=Q(employees__contracts__allowance_requested=True)),
            state_order=Case(
                When(state=AssessmentState.REVIEWED, then=Value(0)),
                When(state=AssessmentState.SUBMITTED, then=Value(1)),
                When(state=AssessmentState.NEW, then=Value(2)),
                When(state=AssessmentState.FINAL_REVIEWED, then=Value(3)),
                default=Value(0),
                output_field=IntegerField(),
            ),
            last_updated_at=Greatest(
                "created_at",
                "decision_validated_at",
                "grants_selection_validated_at",
                "reviewed_at",
                "final_reviewed_at",
            ),
            potential_allowance_amount=Sum(
                "employees__contracts__employee__allowance_amount",
                filter=Q(employees__contracts__allowance_granted=True),
            ),
            **annotate_kwargs,
        )
        .order_by("state_order", "-last_updated_at")
    )

    filters_form = AssessmentsFilterForInstitutionForm(assessments, request.GET)

    if filters_form.is_valid():
        assessments = filters_form.filter(assessments)

    context = {
        "assessments": assessments,
        "can_access_details": organization_kind in INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_DETAILS,
        "filters_form": filters_form,
        "filters_counter": filters_form.get_filters_counter(),
    }
    return render(
        request,
        "geiq_assessments_views/includes/assessments_list_results_for_institutions.html"
        if request.htmx
        else template_name,
        context,
    )


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(lambda request: request.from_institution)
def assessment_details_for_institution(
    request, pk, template_name="geiq_assessments_views/assessment_details_for_institution.html"
):
    # FIXME(ewen): split this view as it has significantly grown
    if request.current_organization.kind not in INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_DETAILS:
        raise Http404
    assessment = get_object_or_404(
        Assessment.objects.filter(institutions=request.current_organization)
        .select_related("campaign", "created_by", "submitted_by")
        .prefetch_related("logs"),
        pk=pk,
    )
    ask_for_institution_fix_comment_form = None
    if request.current_organization.kind == InstitutionKind.DREETS_GEIQ:
        ask_for_institution_fix_comment_form = AskForFixCommentForm(
            data=request.POST
            if request.POST and request.POST.get("action") == InstitutionAction.ASK_FOR_INSTITUTION_FIX
            else None
        )
    ask_for_geiq_fix_comment_form = AskForFixCommentForm(
        data=request.POST
        if request.POST and request.POST.get("action") == InstitutionAction.ASK_FOR_GEIQ_FIX
        else None
    )
    if request.method == "POST":
        redirect_to_details = True
        try:
            action = InstitutionAction(request.POST.get("action"))
        except ValueError:
            raise Http404
        if action is InstitutionAction.REVIEW:
            if request.current_organization.kind == InstitutionKind.DDETS_GEIQ:
                if not assessment.reviewed_at:
                    assessment.review(user=request.user, institution=request.current_organization)
                    logger.info(
                        "user=%s reviewed the assessment=%s",
                        request.user.pk,
                        assessment.pk,
                        extra={"geiq_assessment": assessment.pk},
                    )
                    dreets_members = {
                        membership.user for membership in get_dreets_memberships_for_assessment(assessment)
                    }
                    for member in dreets_members:
                        AssessmentReviewedForDREETSLaborInspectorNotification(member, assessment=assessment).send()
                else:
                    # DDETS trying to review an already reviewed assessment
                    raise PermissionDenied
            elif request.current_organization.kind == InstitutionKind.DREETS_GEIQ:
                if not assessment.final_reviewed_at:
                    assessment.final_review(user=request.user, institution=request.current_organization)
                    logger.info(
                        "user=%s dreets-reviewed the assessment=%s",
                        request.user.pk,
                        assessment.pk,
                        extra={"geiq_assessment": assessment.pk},
                    )
                    AssessmentReviewedForGeiqNotification(assessment.submitted_by, assessment=assessment).send()
                else:
                    # DREETS trying to review an already final_reviewed assessment
                    raise PermissionDenied
            else:
                # Unexpected institution kind
                raise PermissionDenied

        elif action is InstitutionAction.ASK_FOR_INSTITUTION_FIX:
            if not ask_for_institution_fix_comment_form.is_valid():
                # Auto-show the modal and the form with errors
                redirect_to_details = False
            else:
                if assessment.final_reviewed_at:
                    messages.error(request, "Ce dossier a déjà été validé : vous ne pouvez plus le corriger.")
                elif request.current_organization.kind != InstitutionKind.DREETS_GEIQ:
                    messages.error(request, "Seules les DREETS peuvent corriger un dossier.")
                elif not assessment.reviewed_at:
                    messages.warning(request, "Ce bilan n’a pas encore été contrôlé : il n’y a rien à corriger.")
                else:
                    comment = ask_for_institution_fix_comment_form.cleaned_data["comment"]
                    AssessmentFixRequestedForInstitutionNotification(
                        assessment.reviewed_by,
                        assessment=assessment,
                        institution=request.current_organization,
                        comment=comment,
                    ).send()
                    assessment.ask_for_institution_fix(
                        user=request.user, institution=request.current_organization, comment=comment
                    )
                    logger.info(
                        "user=%s asked for an institution fix of assessment=%s",
                        request.user.pk,
                        assessment.pk,
                        extra={"geiq_assessment": assessment.pk},
                    )

        elif action is InstitutionAction.ASK_FOR_GEIQ_FIX:
            if not ask_for_geiq_fix_comment_form.is_valid():
                # Auto-show the modal and the form with errors
                redirect_to_details = False
            else:
                if assessment.final_reviewed_at:
                    messages.error(
                        request, "Ce dossier a déjà été validé : vous ne pouvez plus demander au GEIQ de le corriger."
                    )
                elif not assessment.submitted_at:
                    messages.error(
                        request,
                        "Ce bilan n’a pas encore été transmis par le GEIQ : vous ne pouvez pas le renvoyer au GEIQ.",
                    )
                else:
                    comment = ask_for_geiq_fix_comment_form.cleaned_data["comment"]
                    AssessmentFixRequestedForGeiqNotification(
                        assessment.submitted_by,
                        assessment=assessment,
                        institution=request.current_organization,
                        comment=comment,
                    ).send()
                    assessment.ask_for_geiq_fix(
                        user=request.user,
                        institution=request.current_organization,
                        comment=comment,
                    )
                    logger.info(
                        "user=%s asked for a geiq fix of assessment=%s",
                        request.user.pk,
                        assessment.pk,
                        extra={"geiq_assessment": assessment.pk},
                    )
        if redirect_to_details:
            return HttpResponseRedirect(
                reverse("geiq_assessments_views:details_for_institution", kwargs={"pk": assessment.pk})
            )

    last_geiq_fix_transition = (
        [log for log in assessment.logs.all() if log.transition == AssessmentTransition.ASK_FOR_GEIQ_FIX] or [None]
    )[0]

    dreets_contact_emails = []
    if request.current_organization.kind == InstitutionKind.DDETS_GEIQ:
        dreets_contact_emails = list(
            get_dreets_memberships_for_assessment(assessment)
            .exclude(user__email=settings.PILOTAGE_INSTITUTION_EMAIL_CONTACT)
            .values_list("user__email", flat=True)
            .distinct()
            .order_by("user__email")
        )

    context = {
        "assessment": assessment,
        "back_url": reverse("geiq_assessments_views:list_for_institution"),
        "stats": (
            get_allowance_stats_for_institution(assessment, for_assessment_details=True)
            if assessment.submitted_at
            else None
        ),
        "matomo_custom_title": "Bilan d’exécution - page de detail Institution",
        "InstitutionAction": InstitutionAction,
        "InstitutionKind": InstitutionKind,
        "ask_for_institution_fix_comment_form": ask_for_institution_fix_comment_form,
        "ask_for_geiq_fix_comment_form": ask_for_geiq_fix_comment_form,
        "abs_balance_amount": abs(assessment.granted_amount - assessment.advance_amount),
        "last_geiq_fix_transition": last_geiq_fix_transition,
        "dreets_contact_emails": dreets_contact_emails,
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_request(lambda request: request.from_institution)
def assessment_review(request, pk, template_name="geiq_assessments_views/assessment_review.html"):
    assessment = get_object_or_404(
        Assessment.objects.filter(
            institutions=request.current_organization, grants_selection_validated_at__isnull=False
        ),
        pk=pk,
    )
    back_url = reverse("geiq_assessments_views:details_for_institution", kwargs={"pk": assessment.pk})
    form = ReviewForm(instance=assessment, data=request.POST if request.method == "POST" else None)
    context = {
        "assessment": assessment,
        "form": form,
        "back_url": back_url,
    }
    if request.method == "POST" and form.is_valid():
        if assessment.reviewed_at:
            messages.warning(request, "Ce bilan a déjà été validé. Vous ne pouvez plus saisir de décision.")
        else:
            form.save()
            logger.info(
                "user=%s validated the decision of assessment=%s",
                request.user.pk,
                assessment.pk,
                extra={"geiq_assessment": assessment.pk},
            )
            return HttpResponseRedirect(back_url)
    # Avoid stats computation on successful POST
    context["stats"] = (
        EmployeeContract.objects.filter(employee__assessment=assessment)
        .filter(allowance_requested=True)
        .aggregate(
            allowance_of_814_nb=Count("pk", filter=Q(allowance_granted=True, employee__allowance_amount=814)),
            allowance_of_1400_nb=Count("pk", filter=Q(allowance_granted=True, employee__allowance_amount=1400)),
            refused_allowance_nb=Count("pk", filter=Q(allowance_granted=False)),
            potential_allowance_amount=Sum(
                Case(
                    When(allowance_granted=True, then="employee__allowance_amount"),
                    default=0,
                    output_field=models.IntegerField(),
                )
            ),
        )
    )

    return render(request, template_name, context)


@readonly_view
@check_request(lambda request: request.from_institution)
def assessment_print(request, pk, template_name="geiq_assessments_views/assessment_print.html"):
    assessment = get_object_or_404(
        Assessment.objects.filter(
            institutions=request.current_organization,
            grants_selection_validated_at__isnull=False,
            final_reviewed_at__isnull=False,
        ),
        pk=pk,
    )
    context = {
        "matomo_custom_title": "Imprimer la décision",
        "assessment": assessment,
        "stats": (
            EmployeeContract.objects.filter(employee__assessment=assessment)
            .filter(allowance_requested=True)
            .aggregate(
                allowance_of_814_nb=Count("pk", filter=Q(allowance_granted=True, employee__allowance_amount=814)),
                allowance_of_1400_nb=Count("pk", filter=Q(allowance_granted=True, employee__allowance_amount=1400)),
                refused_allowance_nb=Count("pk", filter=Q(allowance_granted=False)),
                potential_allowance_amount=Sum(
                    Case(
                        When(allowance_granted=True, then="employee__allowance_amount"),
                        default=0,
                        output_field=models.IntegerField(),
                    )
                ),
            )
        ),
        # Balance and refund amounts are originally live-calculated directly in the form when reviewing the assessment.
        # Following calculations must give the same results as the inline script from `assessment_review.html`.
        "balance_amount": assessment.granted_amount - assessment.advance_amount
        if assessment.granted_amount > assessment.advance_amount
        else None,  # `None` to show up as "-", not "0,00 €"
        "refund_amount": assessment.advance_amount - assessment.granted_amount
        if assessment.advance_amount > assessment.granted_amount
        else None,
    }

    return render(request, template_name, context)
