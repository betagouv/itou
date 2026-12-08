from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import HttpResponseRedirect
from django.urls import path, reverse

from itou.common_apps.organizations.admin import HasMembersFilter, MembersInline, OrganizationAdmin
from itou.common_apps.organizations.views import BaseTransferView
from itou.prescribers.admin_forms import PrescriberOrganizationAdminForm
from itou.prescribers.enums import (
    PrescriberAuthorizationLogSource,
    PrescriberAuthorizationLogStatus,
    PrescriberAuthorizationStatus,
    PrescriberOrganizationKind,
)
from itou.prescribers.models import PrescriberAuthorizationLog, PrescriberMembership, PrescriberOrganization
from itou.utils.admin import (
    CreatedOrUpdatedByMixin,
    ItouGISMixin,
    ItouTabularInline,
    PkSupportRemarkInline,
    ReadonlyMixin,
)
from itou.utils.apis.exceptions import GeocodingDataError


class TmpMissingSiretFilter(admin.SimpleListFilter):
    """
    Temporary filter to list organizations without SIRET (except Pôle emploi).
    They were created prior to the new Prescriber's signup process.
    Delete this filter when all SIRETs are filled in.
    """

    title = "SIRET à renseigner"
    parameter_name = "missing_siret"

    def lookups(self, request, model_admin):
        return (("yes", "Oui"),)

    def queryset(self, request, queryset):
        value = self.value()
        if value == "yes":
            return (
                queryset.exclude(kind=PrescriberOrganizationKind.FT.value)
                .exclude(members=None)
                .filter(siret__isnull=True)
            )
        return queryset


class TmpCanBeDeletedFilter(admin.SimpleListFilter):
    """
    Temporary filter to list organizations without members (except Pôle emploi).
    They were created by us prior to the new Prescriber's signup process based
    on various sources of data and assumptions.
    Delete this filter when they are all deleted.
    """

    title = "Sans membres à supprimer"
    parameter_name = "missing_members"

    def lookups(self, request, model_admin):
        return (("yes", "Oui"),)

    def queryset(self, request, queryset):
        value = self.value()
        if value == "yes":
            return queryset.filter(members=None).exclude(kind=PrescriberOrganizationKind.FT.value)
        return queryset


class IsAuthorizedFilter(admin.SimpleListFilter):
    title = "habilitation"
    parameter_name = "is_authorized"

    def lookups(self, request, model_admin):
        return (("yes", "Oui"), ("no", "Non"))

    def queryset(self, request, queryset):
        value = self.value()
        if value == "yes":
            return queryset.filter(authorization_status=PrescriberAuthorizationStatus.VALIDATED)
        if value == "no":
            return queryset.exclude(authorization_status=PrescriberAuthorizationStatus.VALIDATED)
        return queryset


class AuthorizationValidationRequired(admin.SimpleListFilter):
    title = "Validation de l'habilitation requise"
    parameter_name = "authorization_validation_required"

    def lookups(self, request, model_admin):
        return (("required", "Requise"),)

    def queryset(self, request, queryset):
        if self.value() == "required":
            return queryset.filter(authorization_status=PrescriberAuthorizationStatus.NOT_SET, _member_count__gt=0)
        return queryset


class DuplicateSiretWithKindOtherFilter(admin.SimpleListFilter):
    title = 'Doublons (organisations de type "Autre" avec SIRET identiques)'
    parameter_name = "duplicate_organizations"

    def lookups(self, request, model_admin):
        return (("yes", "Oui"),)

    def queryset(self, request, queryset):
        siret_dups = queryset.values("siret").annotate(Count("id")).filter(id__count__gte=1).values("siret")
        if self.value() == "yes":
            return queryset.filter(kind=PrescriberOrganizationKind.OTHER, siret__in=siret_dups).order_by("siret")
        return queryset


class PrescriberOrganizationMembersInline(MembersInline):
    model = PrescriberOrganization.members.through
    MEMBERSHIP_RO_LIMIT = 200

    def has_change_permission(self, request, obj=None):
        # A few organizations have more than 250 members, which causes the form
        # to have more than 1000 fields (the limit set in DATA_UPLOAD_MAX_NUMBER_FIELDS)
        # we believe that with 200+ members, there's no need to ask the support team to manually add a member
        return not bool(
            obj and PrescriberMembership.include_inactive.filter(organization=obj).count() > self.MEMBERSHIP_RO_LIMIT
        )


class PrescriberAuthorizationLogInline(ReadonlyMixin, ItouTabularInline):
    model = PrescriberAuthorizationLog
    extra = 0
    fields = (
        "timestamp",
        "user",
        "user_prescriber_organization",
        "user_institution",
        "new_status",
        "authorization_kind",
    )
    readonly_fields = fields
    fk_name = "organization"


@admin.register(PrescriberOrganization)
class PrescriberOrganizationAdmin(ItouGISMixin, CreatedOrUpdatedByMixin, OrganizationAdmin):
    class Media:
        css = {"all": ("css/itou-admin.css",)}

    form = PrescriberOrganizationAdminForm
    change_form_template = "admin/prescribers/change_form.html"
    fieldsets = (
        (
            "Organisation",
            {
                "fields": (
                    "pk",
                    "siret",
                    "kind",
                    "is_brsa",
                    "name",
                    "phone",
                    "email",
                    "website",
                    "code_safir_pole_emploi",
                    "is_authorized",
                    "description",
                )
            },
        ),
        (
            "Adresse",
            {
                "fields": (
                    "address_line_1",
                    "address_line_2",
                    "post_code",
                    "city",
                    "department",
                    "automatic_geocoding_update",
                    "coords",
                    "geocoding_score",
                )
            },
        ),
        (
            "Info",
            {
                "fields": (
                    "created_by",
                    "created_at",
                    "updated_at",
                    "authorization_status",
                    "is_searchable",
                )
            },
        ),
    )
    inlines = (
        PrescriberOrganizationMembersInline,
        PkSupportRemarkInline,
        PrescriberAuthorizationLogInline,
    )
    list_display = ("pk", "siret", "name", "kind", "post_code", "city", "department", "is_authorized", "member_count")
    list_display_links = ("pk", "name")
    list_filter = (
        AuthorizationValidationRequired,
        TmpMissingSiretFilter,
        TmpCanBeDeletedFilter,
        HasMembersFilter,
        IsAuthorizedFilter,
        DuplicateSiretWithKindOtherFilter,
        "kind",
        "is_brsa",
        "department",
    )
    raw_id_fields = ("created_by",)
    readonly_fields = (
        "pk",
        "created_by",
        "created_at",
        "updated_at",
        "is_authorized",
        "authorization_status",
        "geocoding_score",
    )
    search_fields = (
        "pk",
        "siret",
        "name",
        "code_safir_pole_emploi",
        "city",
        "department",
        "post_code",
        "address_line_1",
    )

    def save_model(self, request, obj, form, change):
        if change:
            if form.cleaned_data.get("automatic_geocoding_update") and obj.geocoding_address:
                try:
                    # Refresh geocoding.
                    obj.geocode_address()
                except GeocodingDataError:
                    messages.error(request, "L'adresse semble erronée car le geocoding n'a pas pu être recalculé.")

            if "kind" in form.changed_data:
                # Make authorization not required when switching organization kind to "Other".
                if form.cleaned_data.get("kind") == PrescriberOrganizationKind.OTHER:
                    obj.authorization_status = PrescriberAuthorizationStatus.NOT_REQUIRED
                    messages.warning(
                        request,
                        "L'habilitation n'est plus nécessaire pour ce type d'organisation.",
                    )
                # Unset authorization when switching organization kind from "Other".
                else:
                    obj.authorization_status = PrescriberAuthorizationStatus.NOT_SET
                    messages.warning(
                        request,
                        (
                            "L'habilitation a été invalidée suite au changement de type de l'organisation ; veuillez "
                            "à présent valider ou refuser l'habilitation."
                        ),
                    )

        else:
            if not obj.geocoding_score and obj.geocoding_address:
                try:
                    # Set geocoding.
                    obj.geocode_address()
                except GeocodingDataError:
                    # do nothing, the user has not made any changes to the address
                    pass

        super().save_model(request, obj, form, change)

    def response_change(self, request, obj):
        """
        Override to add custom "actions" in `self.change_form_template` for:
        * refusing authorization
        * validating authorization
        """
        if "_authorization_action_refuse" in request.POST:
            # Same checks in change_form template to display the button
            if request.user.is_itou_admin or obj.has_pending_authorization():
                if (
                    self.get_queryset(request)
                    .filter(siret=obj.siret, kind=PrescriberOrganizationKind.OTHER)
                    .exclude(pk=obj.pk)
                    .exists()
                ):
                    msg = (
                        "Impossible de refuser cette habilitation: cela changerait son type vers « Autre » "
                        "et une autre organisation de type « Autre » a le même SIRET."
                    )
                    self.message_user(request, msg, messages.ERROR)
                    return HttpResponseRedirect(request.get_full_path())
                log = PrescriberAuthorizationLog.objects.create(
                    organization=obj,
                    user=request.user,
                    source=PrescriberAuthorizationLogSource.ADMIN,
                    authorization_kind=obj.kind,
                    new_status=PrescriberAuthorizationLogStatus.REFUSED,
                )
                obj.authorization_status = PrescriberAuthorizationStatus.REFUSED
                obj.authorization_updated_at = log.timestamp
                obj.authorization_updated_by = request.user
                obj.kind = PrescriberOrganizationKind.OTHER
                obj.save()
                obj.refused_prescriber_organization_email().send()
            else:
                raise PermissionDenied()

        if "_authorization_action_validate" in request.POST:
            # Same checks as change_form template to display the button
            if request.user.is_itou_admin or obj.has_pending_authorization() or obj.has_refused_authorization():
                # Organizations typed as "Other" cannot be marked valid
                if obj.kind == PrescriberOrganizationKind.OTHER:
                    msg = (
                        "Avant d’habiliter cette organisation, vous devez sélectionner un type différent de « Autre »."
                    )
                    self.message_user(request, msg, messages.ERROR)
                    return HttpResponseRedirect(request.get_full_path())
                log = PrescriberAuthorizationLog.objects.create(
                    organization=obj,
                    user=request.user,
                    source=PrescriberAuthorizationLogSource.ADMIN,
                    authorization_kind=obj.kind,
                    new_status=PrescriberAuthorizationLogStatus.VALIDATED,
                )
                obj.authorization_status = PrescriberAuthorizationStatus.VALIDATED
                obj.authorization_updated_at = log.timestamp
                obj.authorization_updated_by = request.user
                obj.save()
                obj.validated_prescriber_organization_email().send()
            else:
                raise PermissionDenied()

        return super().response_change(request, obj)

    def get_change_view_title(self, obj) -> str:
        return f"Modifier l’organisation prescriptrice {obj.name} · {obj._meta.object_name}(pk={obj.pk})"

    @admin.display(boolean=True, description="Habilitation")
    def is_authorized(self, obj):
        return obj.is_authorized

    def get_urls(self):
        urls = super().get_urls()
        return [
            path(
                "transfer/<int:from_org_pk>",
                self.admin_site.admin_view(PrescriberOrgTransferView.as_view()),
                {"model_admin": self},
                name="transfer_prescriberorg_data",
            ),
            path(
                "transfer/<int:from_org_pk>/<int:to_org_pk>",
                self.admin_site.admin_view(PrescriberOrgTransferView.as_view()),
                {"model_admin": self},
                name="transfer_prescriberorg_data",
            ),
        ] + urls


class PrescriberOrgTransferView(BaseTransferView):
    model = PrescriberOrganization

    def get_redirect_url(self):
        return reverse(
            "admin:transfer_prescriberorg_data",
            kwargs={
                "from_org_pk": self.object.pk,
                "to_org_pk": self.to_org.pk,
            },
        )

    def get_success_url(self):
        return reverse(
            "admin:prescribers_prescriberorganization_change",
            kwargs={"object_id": self.object.pk},
        )
