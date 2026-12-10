import json
import uuid

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, reverse
from django.urls import path
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from itou.api.inbound_parsing.enums import InboundParsingKind
from itou.insertion.models import (
    GenericReferenceItem,
    MobilizationEmail,
    MobilizationEvent,
    Orientation,
    OrientationProcessLink,
    OrientationTransitionLog,
    Service,
    ServiceSearch,
    Structure,
)
from itou.utils.admin import ItouModelAdmin, ItouTabularInline, ReadonlyMixin, get_admin_view_link
from itou.utils.apis.inbound_parsing import generate_inbound_parsing_address


class InsertionAdmin(ReadonlyMixin, ItouModelAdmin):
    show_facets = admin.ShowFacets.ALWAYS

    extra_readonly_fields = ()

    def get_readonly_fields(self, request, obj=None):
        own_fields = [field.name for field in self.model._meta.fields + self.model._meta.many_to_many]
        return own_fields + list(self.extra_readonly_fields)


@admin.register(GenericReferenceItem)
class GenericReferenceItemAdmin(InsertionAdmin):
    list_display = ["pk", "kind", "value", "label", "source", "updated_at"]
    list_display_links = ["pk", "value"]
    list_filter = ["source", "kind"]
    ordering = ["kind", "value"]
    search_fields = ["value", "label", "description"]


class ServicesInline(ReadonlyMixin, ItouTabularInline):
    model = Service
    show_change_link = True
    fields = readonly_fields = ["uid", "name", "kind", "created_at", "updated_at"]
    ordering = ["uid"]


@admin.register(Structure)
class StructureAdmin(InsertionAdmin):
    list_display = ["pk", "name", "siret", "source", "city", "services_count", "is_active", "updated_at"]
    list_display_links = ["pk", "name"]
    list_filter = ["source", "is_active"]
    list_select_related = ["source"]
    show_full_result_count = False
    date_hierarchy = "updated_on"
    ordering = ["-updated_at", "-created_at"]
    search_fields = ["uid", "siret", "name", "city", "post_code"]
    inlines = [ServicesInline]
    fieldsets = [
        ("Identification", {"fields": ["uid", "name", "siret", "source", "source_link"]}),
        ("Présentation", {"fields": ["description", "website", "accessibilite_lieu"]}),
        ("Contact", {"fields": ["email", "phone"]}),
        (
            "Adresse",
            {"fields": ["address_line_1", "address_line_2", "post_code", "city", "insee_city", "coordinates"]},
        ),
        ("Horaires", {"fields": ["opening_hours"]}),
        ("État", {"fields": ["is_active"]}),
        ("Dates", {"fields": ["updated_on", "created_at", "updated_at"]}),
    ]

    def get_queryset(self, request):
        services_count = (
            Service.include_inactive.filter(structure=OuterRef("pk"))
            .values("structure")
            .annotate(count=Count("pk"))
            .values("count")
        )
        return Structure.include_inactive.select_related(*self.list_select_related).annotate(
            _services_count=Coalesce(Subquery(services_count), 0)
        )

    @admin.display(description="services", ordering="_services_count")
    def services_count(self, obj):
        return obj._services_count


@admin.register(Service)
class ServiceAdmin(InsertionAdmin):
    list_display = ["pk", "name", "structure_link", "source", "kind", "city", "is_active", "updated_at"]
    list_display_links = ["pk", "name"]
    list_filter = ["source", "kind", "is_active"]
    list_select_related = ["structure", "source", "kind"]
    show_full_result_count = False
    date_hierarchy = "updated_on"
    ordering = ["-updated_at", "-created_at"]
    search_fields = ["uid", "name", "structure__name", "city"]
    extra_readonly_fields = ["structure_link", "extra_formatted"]
    fieldsets = [
        ("Identification", {"fields": ["uid", "name", "structure_link", "source", "source_link"]}),
        ("Présentation", {"fields": ["description", "kind", "thematics"]}),
        (
            "Publics & accès",
            {
                "fields": [
                    "publics",
                    "publics_details",
                    "access_conditions_di",
                    "eligibility_zones",
                    "receptions",
                    "fee",
                    "fee_details",
                ]
            },
        ),
        (
            "Mobilisation",
            {"fields": ["mobilizations", "mobilizations_details", "lien_mobilisation", "mobilization_publics"]},
        ),
        (
            "Adresse",
            {"fields": ["address_line_1", "address_line_2", "post_code", "city", "insee_city", "coordinates"]},
        ),
        ("Contact", {"fields": ["contact_full_name", "contact_email", "contact_phone"]}),
        (
            "Horaires",
            {
                "fields": [
                    "opening_hours",
                    "volume_horaire_hebdomadaire",
                    "nombre_semaines",
                ]
            },
        ),
        ("Orientation", {"fields": ["average_orientation_response_delay_days"]}),
        ("État", {"fields": ["is_active"]}),
        ("Dates", {"fields": ["updated_on", "created_at", "updated_at"]}),
        ("Données complémentaires", {"fields": ["extra_formatted"]}),
    ]

    def get_queryset(self, request):
        return Service.include_inactive.select_related(*self.list_select_related)

    @admin.display(description="structure")
    def structure_link(self, obj):
        return get_admin_view_link(obj.structure, content=obj.structure.name)

    @admin.display(description="données complémentaires (data·inclusion)")
    def extra_formatted(self, obj):
        if obj.extra is None:
            return "—"
        return format_html(
            "<pre>{}</pre>",
            json.dumps(obj.extra, indent=2, ensure_ascii=False, sort_keys=True),
        )


@admin.register(MobilizationEvent)
class MobilizationEventAdmin(InsertionAdmin):
    list_display = [
        "pk",
        "kind",
        "service__name",
        "structure__name",
        "user",
        "prescriber_organization",
        "company",
        "created_at",
    ]
    list_display_links = ["pk", "kind"]
    list_select_related = ["structure", "service"]
    list_filter = ["kind"]
    ordering = ["-created_at"]
    show_full_result_count = False

    fields = readonly_fields = [
        "pk",
        "kind",
        "user",
        "service_link",
        "structure_link",
        "prescriber_organization_link",
        "company_link",
        "service_external_link",
        "orientation_link",
        "created_at",
    ]

    @admin.display(description="structure")
    def structure_link(self, obj):
        return get_admin_view_link(obj.structure, content=obj.structure.name)

    @admin.display(description="service")
    def service_link(self, obj):
        return get_admin_view_link(obj.service, content=obj.service.name)

    @admin.display(description="organisation prescriptrice")
    def prescriber_organization_link(self, obj):
        return get_admin_view_link(obj.prescriber_organization, content=obj.prescriber_organization.name)

    @admin.display(description="entreprise")
    def company_link(self, obj):
        return get_admin_view_link(obj.company, content=obj.company.name)

    @admin.display(description="orientation")
    def orientation_link(self, obj):
        if obj.orientation:
            return get_admin_view_link(
                obj.orientation, content=f"Orientation pour {obj.orientation.beneficiary.get_full_name()}"
            )
        return "-"


@admin.register(ServiceSearch)
class ServiceSearchAdmin(InsertionAdmin):
    list_display = ["pk", "loc_kind", "loc_code", "keyword", "num_results", "page", "user", "created_at"]
    list_filter = ["loc_kind"]
    list_select_related = ["user"]
    ordering = ["-created_at"]
    show_full_result_count = False


@admin.register(MobilizationEmail)
class MobilizationEmailAdmin(InsertionAdmin):
    list_display = [
        "pk",
        "service__name",
        "sender",
        "sender_prescriber_organization",
        "sender_company",
        "sent_at",
        "has_been_answered",
    ]
    list_display_links = ["pk", "service__name"]
    list_select_related = ["service", "sender_prescriber_organization", "sender_company"]
    ordering = ["-sent_at"]
    show_full_result_count = False

    fields = readonly_fields = [
        "pk",
        "sender",
        "display_inbound_parsing_email",
        "service_link",
        "sender_prescriber_organization_link",
        "sender_company_link",
        "mobilization_event",
        "sent_at",
        "answered_at",
    ]

    @admin.display(boolean=True, description="répondu")
    def has_been_answered(self, obj):
        return bool(obj.answered_at)

    @admin.display(description="adresse technique d’inbound parsing")
    def display_inbound_parsing_email(self, obj):
        return generate_inbound_parsing_address(key=obj.inbound_parsing_key, kind=InboundParsingKind.SERVICE_ANSWER)

    @admin.display(description="service")
    def service_link(self, obj):
        return get_admin_view_link(obj.service, content=obj.service.name)

    @admin.display(description="organisation prescriptrice émettrice")
    def sender_prescriber_organization_link(self, obj):
        return get_admin_view_link(obj.sender_prescriber_organization, content=obj.sender_prescriber_organization.name)

    @admin.display(description="entreprise émettrice")
    def sender_company_link(self, obj):
        return get_admin_view_link(obj.sender_company, content=obj.sender_company.name)


class OrientationTransitionLogInline(ReadonlyMixin, ItouTabularInline):
    model = OrientationTransitionLog
    extra = 0
    readonly_fields = ("transition", "from_state", "to_state", "timestamp")


class OrientationProcessLinkInline(ItouTabularInline):
    model = OrientationProcessLink
    extra = 0
    fields = readonly_fields = ["id", "created_at", "first_opened_at", "process_link", "is_valid"]
    ordering = ["-created_at"]

    def has_add_permission(self, request, obj):
        return False

    @admin.display(description="En cours de validité", boolean=True)
    def is_valid(self, obj):
        return obj.is_valid


@require_POST
def create_orientation_process_link_view(request, orientation_id):
    if not request.user.has_perm(f"{OrientationProcessLink._meta.app_label}.add_orientationprocesslink"):
        raise PermissionDenied

    orientation = get_object_or_404(Orientation, pk=orientation_id)
    link = OrientationProcessLink.objects.create(orientation=orientation)
    messages.success(request, f"Un lien magique a été créé : {link.process_link}")
    return redirect(reverse("admin:insertion_orientation_change", kwargs={"object_id": orientation.pk}))


@admin.register(Orientation)
class OrientationAdmin(ItouModelAdmin):
    change_form_template = "admin/insertion/change_orientation_form.html"
    list_display = [
        "pk",
        "status",
        "beneficiary",
        "service",
        "sender_organization_display",
        "created_at",
    ]
    list_filter = ["status", "sender_kind", "created_at"]
    list_select_related = [
        "beneficiary",
        "sender",
        "sender_prescriber_organization",
        "sender_company",
        "service",
        "service__structure",
    ]
    ordering = ["-created_at"]
    inlines = [OrientationTransitionLogInline, OrientationProcessLinkInline]
    fieldsets = [
        (
            "Orientation",
            {
                "fields": [
                    "status",
                    "beneficiary",
                    "service",
                    "duration_weekly_hours",
                    "duration_weeks",
                    "data_protection_commitment",
                    "refusal_reasons",
                    "refusal_details",
                ]
            },
        ),
        (
            "Origine",
            {
                "fields": [
                    "sender",
                    "sender_kind",
                    "sender_company",
                    "sender_prescriber_organization",
                ]
            },
        ),
        (
            "Usager",
            {
                "fields": [
                    "beneficiary_contact_preferences",
                    "beneficiary_other_contact_method",
                    "beneficiary_availability",
                    "requirements",
                    "situation",
                    "situation_other",
                ]
            },
        ),
        (
            "Référent",
            {
                "fields": [
                    "referent_first_name",
                    "referent_last_name",
                    "referent_email",
                    "referent_phone",
                    "orientation_reasons",
                ]
            },
        ),
        (
            "Audit",
            {
                "fields": [
                    "processing_date",
                    "created_at",
                    "updated_at",
                ]
            },
        ),
    ]

    def get_readonly_fields(self, request, obj=None):
        # All fields remain readonly but the object is editable to allow deleting orientation process links
        return [field.name for field in self.model._meta.fields + self.model._meta.many_to_many]

    def get_search_fields(self, request):
        search_fields = []
        search_term = request.GET.get("q", "").strip()
        try:
            uuid.UUID(search_term)
        except TypeError, ValueError:
            pass
        else:
            search_fields.append("pk__exact")

        return search_fields or ["status__startswith"]

    @admin.display(description="structure émettrice")
    def sender_organization_display(self, obj):
        organization = obj.sender_organization
        return organization.name if organization else "—"

    def get_urls(self):
        urls = super().get_urls()
        return [
            path(
                "<uuid:orientation_id>/create-orientation-process-link",
                self.admin_site.admin_view(create_orientation_process_link_view),
                name="insertion_create_orientation_process_link",
            )
        ] + urls
