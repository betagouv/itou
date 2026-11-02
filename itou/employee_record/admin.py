import itertools

import xworkflows
from django import forms
from django.contrib import admin, messages
from django.db.models import Count, Q
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import path, reverse
from django.utils.html import format_html
from itoutils.urls import add_url_params

import itou.employee_record.models as models
from itou.companies import models as companies_models
from itou.employee_record.enums import Status
from itou.employee_record.models import EmployeeRecordUpdateNotification
from itou.utils.admin import (
    ItouModelAdmin,
    ItouTabularInline,
    ReadonlyMixin,
    get_admin_view_link,
    get_organization_view_link,
)
from itou.utils.db import statement_timeout
from itou.utils.pagination import FuzzyCountPaginator


class EmployeeRecordUpdateNotificationInline(ReadonlyMixin, ItouTabularInline):
    model = models.EmployeeRecordUpdateNotification

    fields = (
        "created_at",
        "status",
        "asp_batch_file",
        "asp_batch_line_number",
    )

    readonly_fields = fields
    fk_name = "employee_record"

    show_change_link = True
    extra = 0


class EmployeeRecordAdminForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if "financial_annex" in self.fields:
            self.fields["financial_annex"].required = False
            self.fields["financial_annex"].queryset = companies_models.SiaeFinancialAnnex.objects.filter(
                convention=self.instance.job_application.to_company.convention
            ).order_by("-number")


def _compute_employee_record_stats():

    list_url = reverse("admin:employee_record_employeerecord_changelist")

    def _format_value(value, total):
        if not value:
            return str(value)
        if not total:
            return "-"
        return f"{value} ({100 * value / total:.2f} %)"

    status_aggregates = {str(status): Count("pk", filter=Q(status=status)) for status in Status}

    counts = models.EmployeeRecord.objects.aggregate(
        total=Count("pk"),
        # Count by status
        **status_aggregates,
    )
    errors_infos = {}
    for status, error_code, count in sorted(
        models.EmployeeRecord.objects.filter(status__in=(Status.REJECTED, Status.MODIFICATION_REJECTED))
        .values_list("status", "asp_processing_code")
        .annotate(count=Count("pk"))
    ):
        errors_infos.setdefault(status, {})[error_code] = {
            "count": count,
            "value": _format_value(count, counts[status]),
            "url": add_url_params(list_url, {"status": status, "asp_processing_code": error_code}),
        }

    stats = {
        "total": counts["total"],
        "infos": {},
    }
    for status in Status:
        stats["infos"][status.label] = {
            "value": _format_value(counts[status], counts["total"]),
            "infos": errors_infos.get(status, {}),
            "url": add_url_params(list_url, {"status": status}),
        }
    return stats


@statement_timeout(25_000)  # This page can be slow
def stats(request, model_admin):
    context_data = {
        **admin.site.each_context(request),
        "title": "Statistiques fiches salarié",
        "subtitle": None,
        "statistic": _compute_employee_record_stats(),
    }
    return render(request, "admin/employee_record/stats.html", context_data)


class ASPExchangeInformationAdminMixin:
    @admin.display(description="dernier mouvement")
    def last_movement(self, obj):
        movement = sorted(
            itertools.chain([obj], obj.update_notifications.all()), key=lambda e: max(e.created_at, e.updated_at)
        ).pop()
        return get_admin_view_link(movement, content=str(movement))

    @admin.display(description="dernier envoi")
    def last_exchange(self, obj):
        exchanges = [
            exchange for exchange in itertools.chain([obj], obj.update_notifications.all()) if exchange.asp_batch_file
        ]
        if not exchanges:
            return "Aucun"

        last_exchange = sorted(exchanges, key=lambda e: e.asp_batch_file).pop()
        return get_admin_view_link(last_exchange, content=str(last_exchange))

    @admin.display(description="données SIAE envoyées")
    def company_data_sent(self, obj):
        if not obj.archived_json:
            return self.get_empty_value_display()

        siret = obj.archived_json["siret"]
        measure = obj.archived_json["mesure"]
        return f"{siret} ({measure})"

    @admin.display(description="données usager envoyées")
    def user_data_sent(self, obj):
        if not obj.archived_json:
            return self.get_empty_value_display()

        firstname = obj.archived_json["personnePhysique"]["prenom"]
        lastname = obj.archived_json["personnePhysique"]["nomUsage"]
        id_itou = obj.archived_json["personnePhysique"]["idItou"]
        return f"{firstname}, {lastname} ({id_itou})"

    @admin.display(description="données PASS IAE envoyées")
    def approval_data_sent(self, obj):
        if not obj.archived_json:
            return self.get_empty_value_display()

        number = obj.archived_json["personnePhysique"]["passIae"]
        start = obj.archived_json["personnePhysique"]["passDateDeb"]
        end = obj.archived_json["personnePhysique"]["passDateFin"]
        return f"{number} ({start} – {end})"


class EmployeeRecordTransitionLogInline(ReadonlyMixin, ItouTabularInline):
    model = models.EmployeeRecordTransitionLog
    extra = 0
    fields = (
        "transition",
        "from_state_display",
        "to_state_display",
        "user",
        "timestamp",
        "asp_processing_display",
        "asp_batch_file",
    )
    readonly_fields = fields
    raw_id_fields = ("user",)
    show_change_link = True
    list_select_related = ("employee_record", "employee_record__job_application")

    @admin.display(description="statut initial")
    def from_state_display(self, obj):
        return obj.get_modified_object().status.workflow.states[obj.from_state].title

    @admin.display(description="statut final")
    def to_state_display(self, obj):
        return obj.get_modified_object().status.workflow.states[obj.to_state].title

    @admin.display(description="traitement ASP")
    def asp_processing_display(self, obj):
        if obj.asp_processing_code:
            asp_processing_label = obj.asp_processing_label
            if obj.asp_processing_code == "3308":
                asp_processing_label = (
                    "Le champ Commune de Naissance doit être en cohérence avec le code commune indiqué sur le NIR"
                )
            return f"{obj.asp_processing_code}/{asp_processing_label}"
        return self.get_empty_value_display()


@admin.register(models.EmployeeRecord)
class EmployeeRecordAdmin(ASPExchangeInformationAdminMixin, ItouModelAdmin):
    change_list_template = "admin/employee_record/change_list_with_stats.html"

    form = EmployeeRecordAdminForm
    list_select_related = ["job_application__job_seeker"]

    inlines = (EmployeeRecordUpdateNotificationInline, EmployeeRecordTransitionLogInline)

    list_display = (
        "pk",
        "created_at",
        "updated_at",
        "approval_number",
        "employee_full_name",
        "siret",
        "asp_processing_code",
        "status",
    )

    list_filter = (
        "status",
        "processed_as_duplicate",
    )

    search_fields = (
        "siret",
        "approval_number",
        "asp_batch_file",
    )

    raw_id_fields = ("job_application",)

    readonly_fields = (
        "pk",
        "status",
        "created_at",
        "updated_at",
        "processed_at",
        "approval_number_link",
        "job_application",
        "job_seeker_link",
        "job_seeker_profile_link",
        "ntt",
        "company_link",
        "asp_id",
        "asp_measure",
        "asp_processing_type",
        "asp_batch_file",
        "asp_batch_line_number",
        "asp_processing_code",
        "asp_processing_label",
        "archived_json",
        # Custom admin fields
        "last_movement",
        "last_exchange",
        "company_data_sent",
        "user_data_sent",
        "approval_data_sent",
        "has_watched_data_updated_at_set",
    )
    show_full_result_count = False
    paginator = FuzzyCountPaginator

    fieldsets = (
        (
            "Aide",
            {
                "fields": (
                    "last_movement",
                    "last_exchange",
                )
            },
        ),
        (
            "Informations",
            {
                "fields": (
                    "pk",
                    "status",
                    "job_application",
                    "approval_number_link",
                    "job_seeker_link",
                    "job_seeker_profile_link",
                    "ntt",
                    "company_link",
                    "asp_measure",
                    "asp_id",
                    "financial_annex",
                    "created_at",
                    "updated_at",
                    "processed_at",
                )
            },
        ),
        (
            "Traitement ASP",
            {
                "fields": (
                    "asp_processing_type",
                    "asp_batch_file",
                    "asp_batch_line_number",
                    "asp_processing_code",
                    "asp_processing_label",
                    "company_data_sent",
                    "user_data_sent",
                    "approval_data_sent",
                    "archived_json",
                    "has_watched_data_updated_at_set",
                )
            },
        ),
    )

    change_form_template = "admin/employee_record/employeerecord_change_form.html"

    @admin.display(description="Nom")
    def employee_full_name(self, obj):
        return obj.job_application.job_seeker.get_full_name()

    @admin.display(description="numéro d'agrément")
    def approval_number_link(self, obj):
        if approval_number := obj.approval_number:
            url = reverse("admin:approvals_approval_change", args=(obj.job_application.approval_id,))
            return format_html('<a href="{}">{}</a>', url, approval_number)

    @admin.display(description="salarié")
    def job_seeker_link(self, obj):
        if job_seeker := obj.job_application.job_seeker:
            return get_admin_view_link(job_seeker, content=job_seeker.display_with_pii)

        return self.get_empty_value_display()

    @admin.display(description="profil du salarié")
    def job_seeker_profile_link(self, obj):
        job_seeker_profile = obj.job_application.job_seeker.jobseeker_profile
        return get_admin_view_link(job_seeker_profile, content=f"Profil salarié ID:{job_seeker_profile.pk}")

    @admin.display(description="Structure mère")
    def company_link(self, obj):
        try:
            asp_company = companies_models.Company.objects.get(
                siret=obj.siret,
                pk=obj.job_application.to_company.canonical_company.pk,
            )
        except companies_models.Company.DoesNotExist, companies_models.Company.MultipleObjectsReturned:
            return obj.siret
        else:
            return get_organization_view_link(asp_company, display_attr="display_name")

    @admin.display(description="type de traitement")
    def asp_processing_type(self, obj):
        if obj.processed_as_duplicate:
            return "Intégrée par les emplois suite à une erreur 3436 (doublon PASS IAE/SIRET)"
        if obj.asp_processing_code == obj.ASP_PROCESSING_SUCCESS_CODE:
            return "Intégrée par l'ASP"
        return self.get_empty_value_display()

    @admin.display(description="Mise à jour nécessaire des dates du PASS IAE", boolean=True)
    def has_watched_data_updated_at_set(self, obj):
        return obj.has_watched_data_updated_at_set

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(has_watched_data_updated_at_set=Q(watched_data_updated_at__isnull=False))
        )

    def _get_queryset_with_relations(self, request):
        qs = super()._get_queryset_with_relations(request)
        # Re-add watched_data_updated_at as deferred
        # to allow response_change method to trigger transition
        # (the deferred fields list is emptied by ItouModelAdmin)
        return qs.defer("watched_data_updated_at")

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        # EmployeeRecordUpdateNotification() are readonly, but we don't want to block EmployeeRecord() deletion
        perms_needed.discard(EmployeeRecordUpdateNotification._meta.verbose_name)
        return deleted_objects, model_count, perms_needed, protected

    def response_change(self, request, obj):
        for transition in obj.status.transitions():
            if f"transition_{transition.name}" in request.POST:
                try:
                    getattr(obj, transition.name)(user=request.user)
                except xworkflows.AbortTransition as e:
                    self.message_user(request, e, messages.ERROR)
                return HttpResponseRedirect(request.get_full_path())

        return super().response_change(request, obj)

    def render_change_form(self, request, context, *, obj=None, **kwargs):
        if obj:
            system_transitions = {
                models.EmployeeRecordTransition.WAIT_FOR_ASP_RESPONSE,
                models.EmployeeRecordTransition.REJECT,
                models.EmployeeRecordTransition.PROCESS,
                models.EmployeeRecordTransition.PROCESS_MODIFICATION,
                models.EmployeeRecordTransition.SCHEDULE_MODIFICATION,
                models.EmployeeRecordTransition.WAIT_FOR_MODIFICATION_ASP_RESPONSE,
                models.EmployeeRecordTransition.REJECT_MODIFICATION,
            }
            context.update(
                {
                    "available_transitions": [
                        transition
                        for transition in obj.status.transitions()
                        if getattr(obj, transition.name).is_available() and transition.name not in system_transitions
                    ]
                }
            )
        return super().render_change_form(request, context, **kwargs)

    @property
    def stats_url(self):
        return reverse(f"admin:{self.opts.app_label}_{self.opts.model_name}_stats")

    def get_urls(self):
        additional_urls = [
            path(
                "stats",
                self.admin_site.admin_view(stats),
                name=f"{self.opts.app_label}_{self.opts.model_name}_stats",
                kwargs={"model_admin": self},
            ),
        ]
        return additional_urls + super().get_urls()


@admin.register(models.EmployeeRecordUpdateNotification)
class EmployeeRecordUpdateNotificationAdmin(ReadonlyMixin, ASPExchangeInformationAdminMixin, ItouModelAdmin):
    list_display = (
        "pk",
        "created_at",
        "updated_at",
        "asp_processing_code",
        "status",
    )

    list_filter = ("status",)

    raw_id_fields = ("employee_record",)

    readonly_fields = (
        "pk",
        "employee_record",
        "created_at",
        "updated_at",
        "asp_batch_file",
        "asp_batch_line_number",
        "asp_processing_code",
        "asp_processing_label",
        "archived_json",
        # Custom admin fields
        "company_data_sent",
        "user_data_sent",
        "approval_data_sent",
    )

    search_fields = [
        "employee_record__siret",
        "employee_record__approval_number",
        "asp_batch_file",
    ]

    show_full_result_count = False
    paginator = FuzzyCountPaginator

    fieldsets = (
        (
            "Informations",
            {
                "fields": (
                    "pk",
                    "status",
                    "employee_record",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            "Traitement ASP",
            {
                "fields": (
                    "asp_batch_file",
                    "asp_batch_line_number",
                    "asp_processing_code",
                    "asp_processing_label",
                    "company_data_sent",
                    "user_data_sent",
                    "approval_data_sent",
                    "archived_json",
                )
            },
        ),
    )


@admin.register(models.EmployeeRecordTransitionLog)
class EmployeeRecordTransitionLogAdmin(ReadonlyMixin, ItouModelAdmin):
    pass
