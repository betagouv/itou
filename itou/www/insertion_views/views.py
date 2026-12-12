import datetime
import enum
import functools
import hashlib
import logging
from collections import defaultdict

from data_inclusion.schema.v1.thematiques import Categorie
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import login_not_required
from django.core.exceptions import PermissionDenied
from django.db.models import Prefetch, Q
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.html import mark_safe
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST
from django.views.generic import DetailView
from django.views.generic.base import TemplateView
from django.views.generic.edit import FormView
from itoutils.django.decoupage_administratif.admin_division_parsing import get_division_label
from rest_framework import status

from itou.companies.models import Company
from itou.files.models import File, save_file
from itou.insertion import models as insertion_models
from itou.insertion.division_labels import bulk_load_division_labels
from itou.insertion.enums import (
    CONTACT_KIND_TO_MOBILIZATION_EVENT_KIND,
    MobilizationEventKind,
    OrientationStatus,
)
from itou.insertion.opening_hours import format_osm_hours
from itou.insertion.utils import (
    get_job_seeker_from_request,
    get_missing_orientation_beneficiary_field_labels,
    get_orient_for_job_seeker_context,
)
from itou.job_applications.enums import SenderKind
from itou.prescribers.models import PrescriberOrganization
from itou.users.enums import ActionKind, UserKind
from itou.users.models import JobSeekerAssignment, User
from itou.users.perms import (
    add_user_can_view_personal_information,
    can_orient_towards_insertion_service,
    can_register_mobilization_event,
)
from itou.users.utils import refresh_rsa_certification
from itou.utils.auth import LoginNotRequiredMixin, check_request
from itou.utils.pagination import pager
from itou.utils.perms.utils import can_edit_personal_information, can_view_personal_information
from itou.utils.phone import normalize_phone_number
from itou.utils.readonly import ReadonlyViewMixin, http_methods, readonly_view
from itou.utils.session import SessionNamespace, SessionNamespaceException
from itou.utils.templatetags.str_filters import mask_unless
from itou.utils.urls import get_safe_url
from itou.www.insertion_views.forms import (
    ContactOrientationForm,
    OrientationConformityForm,
    OrientationDocumentsForm,
    OrientationReferentForm,
    OrientationSelectJobSeekerForm,
    OrientationsFilterForm,
    RefusalOrientationForm,
    SendEmailForm,
)
from itou.www.utils.wizard import WizardView


logger = logging.getLogger(__name__)

# Users coming from the DORA campaign get the Zendesk callback widget along the orientation tunnel.
# The mtm_campaign param is only present on the tunnel entry point, hence the session flag.
DORA_CAMPAIGN_SESSION_KEY = "dora_orientation_campaign"

# A "prise de contact" started from the service card, waiting for a job seeker to be selected or created.
CONTACT_ORIENTATION_SESSION_KEY = "contact_orientation"


class StructureCardView(LoginNotRequiredMixin, ReadonlyViewMixin, TemplateView):
    template_name = "insertion/structure_card.html"

    def setup(self, request, structure_uid, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.structure = get_object_or_404(
            insertion_models.Structure.objects.select_related("source").prefetch_related(
                Prefetch(
                    "services",
                    queryset=insertion_models.Service.objects.order_by("name")
                    .select_related("kind")
                    .prefetch_related("receptions"),
                ),
                "reseaux_porteurs",
            ),
            uid=structure_uid,
        )

    def get_context_data(self, **kwargs):
        services = list(self.structure.services.all())
        for service, perimeter in zip(
            services,
            bulk_load_division_labels([service.eligibility_zones for service in services]),
        ):
            service.perimeter = perimeter or "France entière"
        return super().get_context_data(**kwargs) | {
            "structure": self.structure,
            "matomo_custom_title": "Fiche structure d’insertion",
            "back_url": get_safe_url(
                self.request,
                "back_url",
                fallback_url=reverse("search:services_home"),
            ),
            "services": services,
            "formatted_opening_hours": format_osm_hours(self.structure.opening_hours),
            "can_register_mobilization_event": can_register_mobilization_event(self.request),
        }


class ServiceDetailView(LoginNotRequiredMixin, DetailView):
    model = insertion_models.Service
    queryset = insertion_models.Service.objects.select_related(
        "source",
        "fee",
        "kind",
        "structure",
        "structure__source",
        "insee_city",
    ).prefetch_related(
        "thematics",
        "publics",
        Prefetch("receptions", queryset=insertion_models.GenericReferenceItem.objects.order_by("label")),
        "mobilizations",
        "mobilization_publics",
    )
    slug_field = "uid"
    slug_url_kwarg = "service_uid"
    template_name = "insertion/service_card.html"
    context_object_name = "service"

    def format_categories(self) -> list[tuple[str, str]]:
        categories = defaultdict(list)
        for thematic in self.object.thematics.all():
            category = thematic.value.split("--")[0]
            categories[Categorie(category).label].append(thematic.label)
        return [
            (category_label, ", ".join(sorted(categories[category_label])))
            for category_label in sorted(categories.keys())
        ]

    def get_send_email_form(self, request, job_seeker):
        if not can_orient_towards_insertion_service(request):
            return

        email_context = {
            "service": self.object,
            "job_seeker": job_seeker,
            "sender": request.user,
            "can_view_personal_information": (
                can_view_personal_information(request, job_seeker) if job_seeker else False
            ),
        }
        prefilled_body = mark_safe(
            get_template("insertion/send_email_service_prefilled_body.txt").render(email_context).strip()
        )
        form = SendEmailForm(initial={"body": prefilled_body}, data=request.POST or None)
        return form

    def get_context_data(self, **kwargs):
        has_contact_to_display = bool(
            self.object.contact_full_name or self.object.contact_email or self.object.contact_phone
        )

        is_contact_public = bool((self.object.extra or {}).get("is_contact_public"))
        contact_requires_login = not (self.request.user.is_authenticated or is_contact_public)
        can_view_contact_modal = has_contact_to_display and not contact_requires_login
        show_phone_number_copy_button = not self.request.user.is_authenticated and is_contact_public

        orient_for_job_seeker_context = get_orient_for_job_seeker_context(self.request)
        send_email_form = self.get_send_email_form(self.request, orient_for_job_seeker_context.get("job_seeker"))
        can_orient = can_orient_towards_insertion_service(self.request)
        # The job seeker travels in the query string: get_job_seeker_from_request() only reads request.GET.
        start_contact_orientation_url = reverse(
            "insertion_views:start_contact_orientation",
            kwargs={"service_uid": self.object.uid},
            query=contact_orientation_query(orient_for_job_seeker_context.get("job_seeker")),
        )
        return (
            super().get_context_data(**kwargs)
            | orient_for_job_seeker_context
            | {
                "formatted_opening_hours": format_osm_hours(self.object.opening_hours),
                "back_url": get_safe_url(self.request, "back_url", fallback_url=reverse("search:services_home")),
                "matomo_custom_title": "Fiche de service d'insertion",
                "geographic_perimeter": get_division_label(self.object.eligibility_zones) or "France entière",
                "credential_documents": self.object.generate_extra_credential_documents_info(),
                "formatted_categories": self.format_categories(),
                "has_contact_to_display": has_contact_to_display,
                "can_view_contact_modal": can_view_contact_modal,
                "contact_requires_login": contact_requires_login,
                "show_phone_number_copy_button": show_phone_number_copy_button,
                "can_register_mobilization_event": can_register_mobilization_event(self.request),
                "send_email_form": send_email_form,
                "contact_orientation_form": ContactOrientationForm() if can_orient else None,
                "start_contact_orientation_url": start_contact_orientation_url,
            }
        )

    def post(self, request, *args, **kwargs):
        if not request.htmx or not can_orient_towards_insertion_service(request):
            raise PermissionDenied
        self.object = self.get_object()
        if not self.object.contact_email:
            raise PermissionDenied
        orient_for_job_seeker_context = get_orient_for_job_seeker_context(request)
        send_email_form = self.get_send_email_form(request, orient_for_job_seeker_context.get("job_seeker"))
        partial_name = "#service-send-email-content"
        if send_email_form.is_valid():
            prescriber_organization = request.current_organization if request.from_prescriber else None
            company = request.current_organization if request.from_employer else None
            mobilization_event = (
                insertion_models.MobilizationEvent.objects.filter(
                    user=request.user,
                    prescriber_organization=prescriber_organization,
                    company=company,
                    service=self.object,
                    kind=MobilizationEventKind.SERVICE_CONTACT_EMAIL,
                    created_at__gte=timezone.now() - datetime.timedelta(hours=6),
                )
                .order_by("-created_at")
                .first()
            )
            mobilization_email = insertion_models.MobilizationEmail.objects.create(
                service=self.object,
                mobilization_event=mobilization_event,
                sender=request.user,
                sender_prescriber_organization=prescriber_organization,
                sender_company=company,
            )
            body = send_email_form.cleaned_data["body"]
            mobilization_email.free_form_email_to_service(body_message=body).send()
            # The email is sent, now save the contact in the sender's follow up table.
            # The email body is kept as the referent notes of the orientation to come.
            request.session[CONTACT_ORIENTATION_SESSION_KEY] = {
                "service_uid": self.object.uid,
                "kind": "email",
                "notes": body,
            }
            response = HttpResponse()
            response["HX-Redirect"] = reverse(
                "insertion_views:start_contact_orientation",
                kwargs={"service_uid": self.object.uid},
                query={"kind": "email"} | contact_orientation_query(orient_for_job_seeker_context.get("job_seeker")),
            )
            return response

        context = {"send_email_form": send_email_form, "service": self.object}
        return render(request, "insertion/includes/service_send_email_modal.html" + partial_name, context)


@login_not_required
@require_POST
def register_mobilization_event(request):
    if not can_register_mobilization_event(request):
        raise PermissionDenied()

    if not (kind := request.POST.get("kind")) or kind not in MobilizationEventKind.values:
        return JsonResponse({"message": "missing or bad kind"}, status=status.HTTP_400_BAD_REQUEST)
    if service_uid := request.POST.get("service_uid"):
        service = get_object_or_404(insertion_models.Service.objects.select_related("structure"), uid=service_uid)
        structure = service.structure
    elif structure_uid := request.POST.get("structure_uid"):
        service = None
        structure = get_object_or_404(insertion_models.Structure, uid=structure_uid)
    else:
        return JsonResponse({"message": "missing structure_uid"}, status=status.HTTP_400_BAD_REQUEST)

    organization = (
        request.current_organization if request.user.is_authenticated and request.user.is_professional else None
    )

    try:
        insertion_models.MobilizationEvent.objects.create_mobilization_event(
            session_key=request.session.session_key,
            kind=kind,
            user=request.user,
            organization=organization,
            structure=structure,
            service=service,
            service_external_link=request.POST.get("service_external_link", ""),
        )
    except Exception:
        logger.warning(
            "Unable to register mobilization event for user=%s, structure=%s, service=%s, kind=%s",
            request.user.pk,
            structure.uid,
            service.uid if service else None,
            kind,
        )
        return JsonResponse({"message": "server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    return JsonResponse({"message": "ok"})


def contact_orientation_query(job_seeker) -> dict:
    return {"job_seeker_public_id": str(job_seeker.public_id)} if job_seeker else {}


def get_pending_contact_orientation(request, service) -> dict | None:
    """The "prise de contact" the user started on this service card, if any."""
    pending = request.session.get(CONTACT_ORIENTATION_SESSION_KEY) or {}
    return pending if pending.get("service_uid") == service.uid else None


def create_contact_orientation(request, contact_kind, service, job_seeker, notes) -> insertion_models.Orientation:
    if request.from_employer:
        sender_kind = SenderKind.EMPLOYER
        sender_prescriber_organization = None
        sender_company = request.current_organization
    else:
        sender_kind = SenderKind.PRESCRIBER
        sender_prescriber_organization = request.current_organization
        sender_company = None

    # The referent is the user making the contact: the "prise de contact" collects no referent information.
    # Orientation.referent_phone only holds 10 digits, unlike the free form User.phone.
    referent_phone = normalize_phone_number(request.user.phone) or ""
    return insertion_models.Orientation.objects.create(
        service=service,
        beneficiary=job_seeker,
        sender=request.user,
        sender_kind=sender_kind,
        sender_prescriber_organization=sender_prescriber_organization,
        sender_company=sender_company,
        referent_last_name=request.user.last_name,
        referent_first_name=request.user.first_name,
        referent_phone=referent_phone,
        referent_email=request.user.email,
        referent_notes=notes,
        status=OrientationStatus.DIRECT_CONTACT,
        contact_kind=contact_kind,
    )


@check_request(can_orient_towards_insertion_service)
def start_contact_orientation(request, service_uid):
    """Save a phone call or an email sent to a service as a "prise de contact" orientation.

    A job seeker is required: when none is known yet, the user goes through the usual
    selection/creation tunnel and comes back here (see `start_orientation`).
    """
    service = get_object_or_404(insertion_models.Service.objects.select_related("structure"), uid=service_uid)
    pending = get_pending_contact_orientation(request, service) or {}
    kind = request.POST.get("kind") or request.GET.get("kind") or pending.get("kind", "")
    notes = request.POST.get("notes") or pending.get("notes", "")
    if kind not in CONTACT_KIND_TO_MOBILIZATION_EVENT_KIND:
        raise Http404

    job_seeker = get_job_seeker_from_request(request)
    if job_seeker is None:
        request.session[CONTACT_ORIENTATION_SESSION_KEY] = {
            "service_uid": service.uid,
            "kind": kind,
            "notes": notes,
        }
        return HttpResponseRedirect(
            reverse(
                "insertion_views:orientation_select_job_seeker",
                kwargs={"service_uid": service.uid},
                query={"kind": kind},
            )
        )

    orientation = create_contact_orientation(request, kind, service, job_seeker, notes)
    logger.info(
        "contact orientation created orientation=%s kind=%s for user=%s service_uid=%s job_seeker=%s",
        orientation.pk,
        kind,
        request.user.pk,
        service.uid,
        job_seeker.public_id,
    )

    # Link the iMER registered when clicking "Appeler" or "Envoyer un email" to the created Orientation.
    hashed_session_key = hashlib.sha256(request.session.session_key.encode()).hexdigest()
    event = (
        insertion_models.MobilizationEvent.objects.filter(
            kind=CONTACT_KIND_TO_MOBILIZATION_EVENT_KIND[kind],
            hashed_session_key=hashed_session_key,
            service=service,
            user=request.user,
            orientation__isnull=True,
        )
        .order_by("-created_at")
        .first()
    )
    if event is not None:
        event.orientation = orientation
        event.save(update_fields=["orientation"])

    JobSeekerAssignment.objects.upsert_assignment(
        job_seeker, request.user, request.current_organization, ActionKind.ORIENT
    )
    request.session.pop(CONTACT_ORIENTATION_SESSION_KEY, None)
    return HttpResponseRedirect(
        reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id})
    )


class OrientationStep(enum.StrEnum):
    CONFORMITY = "confirm"
    REFERENT = "fill"
    DOCUMENTS = "submit"
    do_not_call_in_templates = enum.nonmember(True)


@readonly_view
def start_orientation(request, service_uid):
    service = get_object_or_404(insertion_models.Service.objects.select_related("source"), uid=service_uid)
    # The intent is carried by the URL: a stale session key must not hijack a plain orientation.
    if request.GET.get("kind") in CONTACT_KIND_TO_MOBILIZATION_EVENT_KIND and get_pending_contact_orientation(
        request, service
    ):
        # The light creation tunnel comes back here.
        return HttpResponseRedirect(
            reverse(
                "insertion_views:start_contact_orientation",
                kwargs={"service_uid": service.uid},
                query=request.GET.dict(),
            )
        )
    if service.should_mobilize_via_external_link:
        return HttpResponseRedirect(reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}))
    if not service.is_orientable_via_internal_form:
        raise Http404
    if not (job_seeker_public_id := request.GET.get("job_seeker_public_id")):
        logger.info(
            "orientation wizard start_without_job_seeker user=%s service_uid=%s",
            request.user.pk,
            service.uid,
        )
        return HttpResponseRedirect(
            reverse(
                "insertion_views:orientation_select_job_seeker",
                kwargs={"service_uid": service.uid},
            )
        )
    job_seeker = get_object_or_404(User, public_id=job_seeker_public_id, kind=UserKind.JOB_SEEKER)
    logger.info(
        "orientation wizard start user=%s service_uid=%s job_seeker=%s",
        request.user.pk,
        service.uid,
        job_seeker.public_id,
    )
    return OrientationWizardView.initialize_session_and_start(
        request,
        reset_url=reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}),
        extra_session_data={
            "service_uid": service.uid,
            "job_seeker_public_id": str(job_seeker.public_id),
        },
    )


class OrientationSelectJobSeekerView(ReadonlyViewMixin, FormView):
    form_class = OrientationSelectJobSeekerForm
    template_name = "insertion/orientation_select_job_seeker.html"

    def dispatch(self, request, *args, **kwargs):
        if not (request.from_employer or request.from_prescriber):
            raise PermissionDenied("Vous n'êtes pas autorisé à orienter un usager.")
        # A "prise de contact" is saved for any service with contact details, orientable or not.
        if not self.is_direct_contact_orientation:
            if self.service.should_mobilize_via_external_link:
                return HttpResponseRedirect(
                    reverse("insertion_views:service_detail", kwargs={"service_uid": self.service.uid})
                )
            if not self.service.is_orientable_via_internal_form:
                raise Http404
        return super().dispatch(request, *args, **kwargs)

    def setup(self, request: HttpRequest, *args, service_uid: str, **kwargs) -> None:
        super().setup(request, *args, **kwargs)
        self.service = get_object_or_404(
            insertion_models.Service.objects.select_related("kind", "source", "structure"),
            uid=service_uid,
        )
        self.contact_orientation_kind = (
            request.GET.get("kind")
            if request.GET.get("kind") in CONTACT_KIND_TO_MOBILIZATION_EVENT_KIND
            and get_pending_contact_orientation(request, self.service)
            else ""
        )
        self.is_direct_contact_orientation = bool(self.contact_orientation_kind)
        if request.GET.get("mtm_campaign") == "DORA":
            request.session[DORA_CAMPAIGN_SESSION_KEY] = True

    def get_form_kwargs(self):
        return super().get_form_kwargs() | {"request": self.request}

    def form_valid(self, form):
        if self.is_direct_contact_orientation:
            return HttpResponseRedirect(
                reverse(
                    "insertion_views:start_contact_orientation",
                    kwargs={"service_uid": self.service.uid},
                    query={
                        "kind": self.contact_orientation_kind,
                        "job_seeker_public_id": form.cleaned_data["job_seeker"],
                    },
                )
            )
        return HttpResponseRedirect(
            reverse(
                "insertion_views:start_orientation",
                kwargs={"service_uid": self.service.uid},
                query={"job_seeker_public_id": form.cleaned_data["job_seeker"]},
            )
        )

    def get_context_data(self, **kwargs):
        service_detail_url = reverse("insertion_views:service_detail", kwargs={"service_uid": self.service.uid})
        return super().get_context_data(**kwargs) | {
            "service": self.service,
            "reset_url": service_detail_url,
            "create_job_seeker_url": reverse(
                "job_seekers_views:get_or_create_start",
                query={
                    "tunnel": "orientation",
                    "from_url": service_detail_url,
                    "service_uid": self.service.uid,
                }
                | ({"kind": self.contact_orientation_kind} if self.is_direct_contact_orientation else {}),
            ),
            "matomo_custom_title": "Orientation service - rechercher un usager",
            "is_direct_contact_orientation": self.is_direct_contact_orientation,
            # FIXME(vperron): remove this modal once the DORA migration is over (added 2026-10-23).
            "show_dora_modal": self.request.GET.get("mtm_campaign") == "DORA",
        }


class OrientationWizardView(WizardView):
    url_name = "insertion_views:orientation_steps"
    expected_session_kind = "orientation"
    template_name = "insertion/orientation_wizard.html"
    steps_config = {
        OrientationStep.CONFORMITY: OrientationConformityForm,
        OrientationStep.REFERENT: OrientationReferentForm,
        OrientationStep.DOCUMENTS: OrientationDocumentsForm,
    }

    def setup_wizard(self):
        self.service = get_object_or_404(
            insertion_models.Service.objects.select_related("kind", "structure", "fee", "source").prefetch_related(
                "publics",
            ),
            uid=self.wizard_session.get("service_uid"),
        )
        if not self.service.is_orientable_via_internal_form:
            raise Http404
        self.job_seeker = get_object_or_404(
            User.objects.select_related("jobseeker_profile"),
            public_id=self.wizard_session.get("job_seeker_public_id"),
            kind=UserKind.JOB_SEEKER,
        )
        self.can_view_personal_information = can_view_personal_information(self.request, self.job_seeker)

    def get_form(self, step, data):
        files = self.request.FILES if self.request.method == "POST" else None
        return self.get_form_class(step)(
            initial=self.get_form_initial(step), data=data, files=files, **self.get_form_kwargs(step)
        )

    def get_form_kwargs(self, step):
        if step == OrientationStep.CONFORMITY:
            return {"job_seeker": self.job_seeker}
        return {}

    def get_form_initial(self, step):
        if step == OrientationStep.REFERENT and self.wizard_session.get(step) is self.wizard_session.NOT_SET:
            user = self.request.user
            return {
                "referent_last_name": user.last_name,
                "referent_first_name": user.first_name,
                "referent_phone": user.phone,
                "referent_email": user.email,
            }
        return super().get_form_initial(step)

    def get(self, request, *args, **kwargs):
        logger.info(
            "orientation wizard step_viewed step=%s user=%s service_uid=%s job_seeker=%s",
            self.step,
            request.user.pk,
            self.service.uid,
            self.job_seeker.public_id,
        )
        if self.step == OrientationStep.CONFORMITY:
            # The RSA situation is displayed on this step, and is only refreshed when orienting:
            # the agreement with API Particulier limits the number of calls we can make.
            refresh_rsa_certification(self.job_seeker)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if self.step == OrientationStep.DOCUMENTS:
            if invalid_step := self.find_step_with_invalid_data_until_step(self.step):
                return HttpResponseRedirect(self.get_step_url(invalid_step))

            if not self.form.is_valid():
                return self.render_to_response(self.get_context_data(**kwargs))

            cleaned = self.form.cleaned_data
            referent_data = self.wizard_session.get(OrientationStep.REFERENT)

            if request.from_employer:
                sender_kind = SenderKind.EMPLOYER
                sender_prescriber_organization = None
                sender_company = request.current_organization
            else:
                sender_kind = SenderKind.PRESCRIBER
                sender_prescriber_organization = request.current_organization
                sender_company = None

            orientation = insertion_models.Orientation.objects.create(
                service=self.service,
                beneficiary=self.job_seeker,
                sender=request.user,
                sender_kind=sender_kind,
                sender_prescriber_organization=sender_prescriber_organization,
                sender_company=sender_company,
                referent_last_name=referent_data["referent_last_name"],
                referent_first_name=referent_data["referent_first_name"],
                referent_phone=referent_data["referent_phone"],
                referent_email=referent_data["referent_email"],
                orientation_reasons=referent_data.get("orientation_reason", ""),
                data_protection_commitment=cleaned["gdpr_consent"],
            )

            logger.info(
                "orientation wizard created orientation=%s for user=%s service_uid=%s job_seeker=%s",
                orientation.pk,
                request.user.pk,
                self.service.uid,
                self.job_seeker.public_id,
            )

            documents = []
            for field in ("credentials_documents_files", "credentials_proof_files"):
                for uploaded_file in cleaned.get(field) or []:
                    file = save_file(folder="orientations/", file=uploaded_file, anonymize_filename=False)
                    documents.append(file)
            orientation.documents.set(documents)

            # Send notifications
            process_link = insertion_models.OrientationProcessLink.objects.create(orientation=orientation)
            process_link.email_new_orientation_for_structure.send()
            if not orientation.sender_is_referent:
                orientation.email_new_orientation_for_referent.send()
            orientation.notification_new_for_beneficiary.send()
            orientation.notification_new_for_sender.send()

            # Link the originating iMER to the created Orientation.
            hashed_session_key = hashlib.sha256(request.session.session_key.encode()).hexdigest()
            event = (
                insertion_models.MobilizationEvent.objects.filter(
                    kind=MobilizationEventKind.SERVICE_ORIENTATION,
                    hashed_session_key=hashed_session_key,
                    service=self.service,
                    user=request.user,
                    orientation__isnull=True,
                )
                .order_by("-created_at")
                .first()
            )
            if event is not None:
                event.orientation = orientation
                event.save(update_fields=["orientation"])

            # Sync job seeker assignment
            JobSeekerAssignment.objects.upsert_assignment(
                self.job_seeker, request.user, request.current_organization, ActionKind.ORIENT
            )

            # A non-authorized prescriber may orient a job seeker whose account they did not create
            # (e.g. a first visit), but must not see their personal information
            messages.success(
                request,
                "Votre demande a bien été transmise !||"
                "Le récapitulatif de la demande vous a été envoyé, ainsi qu’à l’adresse e-mail de "
                f"{mask_unless(self.job_seeker.get_full_name(), predicate=self.can_view_personal_information)} : "
                f"{mask_unless(self.job_seeker.email, predicate=self.can_view_personal_information)}",
                extra_tags="toast",
            )
            self.wizard_session.delete()
            request.session.pop(DORA_CAMPAIGN_SESSION_KEY, None)
            return HttpResponseRedirect(
                reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id})
            )

        if self.form.is_valid():
            logger.info(
                "orientation wizard step_completed step=%s user=%s service_uid=%s job_seeker=%s",
                self.step,
                request.user.pk,
                self.service.uid,
                self.job_seeker.public_id,
            )
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        matomo_titles = {
            OrientationStep.CONFORMITY: "Orientation service - valider conformité",
            OrientationStep.REFERENT: "Orientation service - compléter demande",
            OrientationStep.DOCUMENTS: "Orientation service - documents justificatifs",
        }
        return super().get_context_data(**kwargs) | {
            "service": self.service,
            "job_seeker": self.job_seeker,
            "can_view_personal_information": self.can_view_personal_information,
            "can_edit_personal_information": can_edit_personal_information(self.request, self.job_seeker),
            "missing_beneficiary_fields": get_missing_orientation_beneficiary_field_labels(self.job_seeker),
            "credential_documents": self.service.generate_extra_credential_documents_info(),
            "OrientationStep": OrientationStep,
            "matomo_custom_title": matomo_titles[self.step],
            "matomo_custom_url": f"orientations/<uuid:session_uuid>/create/{self.step}/",
            "matomo_event_name": f"orientation-{self.step}-submit",
            "show_orientation_disclaimer": (
                self.step == OrientationStep.CONFORMITY and not self.wizard_session.get("disclaimer_dismissed", False)
            ),
            "orientation_session_uuid": self.wizard_session.name,
            "exit_url": get_orient_for_job_seeker_context(self.request)["exit_url"],
        }


@require_POST
def dismiss_orientation_alert(request, session_uuid):
    try:
        wizard_session = SessionNamespace(
            request.session,
            OrientationWizardView.expected_session_kind,
            session_uuid,
        )
    except SessionNamespaceException:
        raise Http404
    wizard_session.set("disclaimer_dismissed", True)
    return HttpResponseRedirect(
        get_safe_url(
            request,
            "next",
            fallback_url=reverse(
                OrientationWizardView.url_name,
                kwargs={"session_uuid": session_uuid, "step": OrientationStep.CONFORMITY},
            ),
        )
    )


@readonly_view
@check_request(can_orient_towards_insertion_service)
def orientations_list(request):
    template_name = "insertion/orientations/list.html"

    organization_kwargs = (
        {"sender_company": request.current_organization}
        if request.from_employer
        else {"sender_prescriber_organization": request.current_organization}
    )

    orientations = (
        insertion_models.Orientation.objects.filter(**organization_kwargs)
        .order_by("-updated_at", "-created_at", "-pk")
        .select_related("beneficiary", "sender", "service", "service__structure")
    )

    filters_form = OrientationsFilterForm(orientations, request.GET, request)
    filters_counter = 0
    if filters_form.is_valid():
        orientations = filters_form.filter(orientations)
        filters_counter = filters_form.get_qs_filters_counter()

    orientations_page = pager(orientations, request.GET.get("page"), items_per_page=settings.PAGE_SIZE_DEFAULT)
    add_user_can_view_personal_information(
        orientations_page, functools.partial(can_view_personal_information, request), user_attr="beneficiary"
    )

    context = {
        "orientations_page": orientations_page,
        "filters_form": filters_form,
        "filters_counter": filters_counter,
    }

    return render(
        request, "insertion/includes/orientations/list_orientations.html" if request.htmx else template_name, context
    )


@readonly_view
@check_request(can_orient_towards_insertion_service)
def orientation_details_for_sender(request, orientation_id):
    sender_prescriber_organization = (
        request.current_organization if isinstance(request.current_organization, PrescriberOrganization) else None
    )
    sender_company = request.current_organization if isinstance(request.current_organization, Company) else None
    orientation = get_object_or_404(
        insertion_models.Orientation.objects.select_related(
            "beneficiary",
            "beneficiary__jobseeker_profile",
            "beneficiary__jobseeker_profile__birth_country",
            "service",
            "service__structure",
            "service__source",
        ).prefetch_related("documents"),
        id=orientation_id,
        sender_prescriber_organization=sender_prescriber_organization,
        sender_company=sender_company,
    )

    context = {
        "orientation": orientation,
        "can_view_personal_information": can_view_personal_information(request, orientation.beneficiary),
        "can_process": False,
        # Only the service provider gets a process link; the shared liaison sheet expects the variable.
        "link": None,
        "back_url": get_safe_url(request, "back_url"),
        "matomo_custom_title": "Détail d’une orientation",
    }

    # A "prise de contact" is told apart by its contact_kind, not by its status: it keeps the kind
    # once the sender has marked it as accepted or declined.
    if orientation.contact_kind:
        context["has_actions"] = orientation.status == OrientationStatus.DIRECT_CONTACT
        context["matomo_custom_title"] = "Détail d’une prise de contact"
        return render(request, "insertion/orientations/contact_details.html", context)

    return render(request, "insertion/orientations/details.html", context)


@check_request(can_orient_towards_insertion_service)
@http_methods(db_write=["POST"])
def process_contact_orientation(request, orientation_id):
    """Let the sender of a "prise de contact" mark it as accepted or declined."""
    sender_prescriber_organization = (
        request.current_organization if isinstance(request.current_organization, PrescriberOrganization) else None
    )
    sender_company = request.current_organization if isinstance(request.current_organization, Company) else None
    orientation = get_object_or_404(
        insertion_models.Orientation.objects.exclude(contact_kind=""),
        id=orientation_id,
        sender_prescriber_organization=sender_prescriber_organization,
        sender_company=sender_company,
    )
    details_url = reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id})

    transition, message = {
        "accept": (orientation.contact_accept, "La demande a été acceptée"),
        "refuse": (orientation.contact_refuse, "La demande a été déclinée"),
    }.get(request.POST.get("action"), (None, None))
    if transition is None:
        raise Http404

    if not transition.is_available():
        messages.warning(request, "Cette demande a déjà été traitée.", extra_tags="toast")
        return HttpResponseRedirect(details_url)

    transition()
    logger.info(
        "contact orientation processed orientation=%s action=%s user=%s",
        orientation.pk,
        request.POST["action"],
        request.user.pk,
    )
    messages.success(request, message, extra_tags="toast")
    return HttpResponseRedirect(details_url)


@login_not_required
def orientation_details_for_service_provider(request):
    template_name = "insertion/orientations/details.html"

    link = get_object_or_404(
        insertion_models.OrientationProcessLink.objects.select_related(
            "orientation",
            "orientation__beneficiary",
            "orientation__beneficiary__jobseeker_profile",
            "orientation__beneficiary__jobseeker_profile__birth_country",
            "orientation__sender",
            "orientation__sender_prescriber_organization",
            "orientation__sender_company",
            "orientation__service",
            "orientation__service__structure",
            "orientation__service__source",
        ).prefetch_related("orientation__documents"),
        id=request.GET.get("token"),
    )
    if not link.is_valid:
        template_name = "insertion/orientations/ask_for_new_orientation_process_link.html"

        context = {
            "matomo_custom_title": "Demande d’un nouveau lien d’accès au détail d’une orientation "
            " pour offreur de service",
            "disable_button": False,
        }

        if request.method == "POST":
            new_link = insertion_models.OrientationProcessLink.objects.create(orientation=link.orientation)
            new_link.email_new_link_for_structure.send()
            messages.success(
                request,
                "Nouveau lien généré||"
                "Un e-mail avec un nouveau lien d’accès a été envoyé à l’adresse de contact du service.",
                extra_tags="toast",
            )
            context["disable_button"] = True

        return render(request, template_name, context)

    orientation = link.orientation

    if not link.first_opened_at:
        link.first_opened_at = timezone.now()
        link.save(update_fields=["first_opened_at"])

    if request.method == "POST" and request.POST.get("action") == "accept":
        if not orientation.accept.is_available():
            messages.warning(request, "Cette orientation a déjà été traitée.", extra_tags="toast")
        else:
            orientation.accept()
            messages.success(
                request,
                "Demande d’orientation acceptée||"
                "Un e-mail récapitulatif va vous être envoyé ainsi qu’à toutes les parties prenantes.",
                extra_tags="toast",
            )
            return HttpResponseRedirect(
                reverse("insertion_views:orientation_details_for_service_provider", query={"token": link.id})
            )

    has_actions = orientation.status == OrientationStatus.PENDING

    context = {
        "link": link,
        "orientation": orientation,
        "can_view_personal_information": True,
        "can_process": True,
        "has_actions": has_actions,
        "back_url": None,
        "matomo_custom_title": "Détail d’une orientation pour offreur de service",
    }

    return render(request, template_name, context)


@readonly_view
@login_not_required
def document_download(request, document_id):
    link = None
    if token_id := request.GET.get("token"):
        is_valid_filter = Q(
            created_at__gte=timezone.now()
            - datetime.timedelta(seconds=insertion_models.OrientationProcessLink.MAX_VALIDITY_SECONDS)
        )
        link = get_object_or_404(
            insertion_models.OrientationProcessLink.objects.filter(is_valid_filter).select_related("orientation"),
            id=token_id,
        )
        queryset = File.objects.filter(orientations__in=[link.orientation])
    elif request.user.is_authenticated:
        orientation_filter = {}
        if request.from_prescriber:
            orientation_filter = {"sender_prescriber_organization": request.current_organization}
        elif request.from_employer:
            orientation_filter = {"sender_company": request.current_organization}
        else:
            raise Http404
        orientation_subquery = insertion_models.Orientation.objects.filter(Q(**orientation_filter))
        queryset = File.objects.filter(orientations__in=orientation_subquery)
    else:
        raise Http404

    document = get_object_or_404(queryset, id=document_id)
    filename = document.key.split("/")[-1]
    if token_id:
        logger.info("orientation document_download orientation_process_link=%s document=%s", link.pk, document.pk)
    else:
        logger.info("orientation document_download user=%s document=%s", request.user.pk, document.pk)
    return HttpResponseRedirect(
        document.url(parameters={"ResponseContentDisposition": content_disposition_header(False, filename)})
    )


@login_not_required
def refuse_orientation(request):
    template_name = "insertion/orientations/refuse.html"

    link = get_object_or_404(
        insertion_models.OrientationProcessLink.objects.filter(
            orientation__status=OrientationStatus.PENDING
        ).select_related(
            "orientation",
            "orientation__beneficiary",
            "orientation__sender",
            "orientation__service",
            "orientation__service__structure",
        ),
        id=request.GET.get("token"),
    )
    if not link.is_valid:
        raise PermissionDenied()
    orientation = link.orientation

    if not link.first_opened_at:
        link.first_opened_at = timezone.now()
        link.save(update_fields=["first_opened_at"])

    form = RefusalOrientationForm(instance=orientation, data=request.POST or None)

    if request.method == "POST" and form.is_valid():
        orientation = form.save(commit=False)
        orientation.refuse()
        messages.info(
            request,
            "Demande d’orientation déclinée||"
            "Un e-mail récapitulatif va vous être envoyé ainsi qu’à toutes les parties prenantes.",
            extra_tags="toast",
        )
        return HttpResponseRedirect(
            reverse("insertion_views:orientation_details_for_service_provider", query={"token": link.id})
        )

    context = {
        "orientation": orientation,
        "form": form,
        "reset_url": reverse("insertion_views:orientation_details_for_service_provider", query={"token": link.id}),
        "matomo_custom_title": "Décliner une orientation",
    }

    return render(request, template_name, context)
