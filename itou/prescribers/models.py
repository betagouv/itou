from django.conf import settings
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.postgres.search import TrigramSimilarity
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from itou.common_apps.address.models import AddressMixin, AddressQuerySet
from itou.common_apps.organizations.models import (
    MEMBERSHIP_FUNCTION_MAX_LENGTH,
    MembershipAbstract,
    OrganizationAbstract,
    OrganizationKind,
    OrganizationQuerySet,
)
from itou.emails.utils import get_email_message
from itou.prescribers.enums import (
    DGFT_SAFIR_CODE,
    DRFT_SAFIR_CODES,
    DTFT_SAFIR_CODE_TO_DEPARTMENTS,
    PrescriberAuthorizationLogSource,
    PrescriberAuthorizationLogStatus,
    PrescriberAuthorizationStatus,
    PrescriberOrganizationKind,
    categories_for_kind,
)
from itou.utils.urls import get_absolute_url, get_tally_form_url
from itou.utils.validators import validate_code_safir, validate_siret


class PrescriberOrganizationQuerySet(AddressQuerySet, OrganizationQuerySet):
    def autocomplete(self, search_string, limit=10):
        queryset = (
            self.annotate(similarity=TrigramSimilarity("name", search_string))
            .filter(similarity__gt=0.1)
            .order_by("-similarity")
        )
        return queryset[:limit]

    def by_safir_code(self, safir_code):
        return self.filter(code_safir_pole_emploi=safir_code).first()

    def with_has_active_members(self):
        return self.annotate(
            has_active_members=Exists(PrescriberMembership.objects.filter(organization=OuterRef("pk")))
        )

    def authorized_for_member_email(self, email):
        # The default manager only keeps active members, whose user is active too.
        return self.filter(
            Exists(PrescriberMembership.objects.filter(user__email=email, organization=OuterRef("pk"))),
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
        )


class PrescriberOrganizationManager(models.Manager):
    def get_accredited_orgs_for(self, org):
        """
        Returns organizations accredited by the given organization.
        """
        if org.kind == PrescriberOrganizationKind.DEPT and org.is_authorized:
            return self.filter(
                department=org.department,
                is_brsa=True,
                authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            )
        return self.none()

    def create_organization(self, attributes):
        organization = self.model(**attributes)
        organization.save()
        # Notify support.
        if organization.authorization_status == PrescriberAuthorizationStatus.NOT_SET:
            organization.must_validate_prescriber_organization_email().send()
        return organization


class PrescriberOrganization(AddressMixin, OrganizationAbstract):
    """
    The organization of a prescriber, e.g.: Pôle emploi, missions locales, Cap emploi etc.

    A "prescriber" is always represented by a User object with `kind=="prescriber"`.

    The "prescriber" has the possibility of being a member of an organization represented by a
    `PrescriberOrganization` object through `PrescriberMembership`.

    However it is not required for a "prescriber" to be a member of an organization.

    There are 3 possible cases:

    Case 1
        A "prescriber" is alone (e.g. "éducateur de rue"). In this case there is only a `User` object
            - User.kind = "prescriber"
        This kind of prescriber can't be "authorized", because authorization is set on the prescriber organization.

    Case 2
        A "prescriber" is a member of an organization (e.g. an association of unemployed people etc.)
        and uses the platform with 0 or n collaborators.
        In this case there are 3 objects:
            - User.kind = "prescriber"
            - PrescriberOrganization.is_authorized = False
            - PrescriberMembership

    Case 3
        This case is a variant of case 2 where the organization is "authorized" at national level or by
        the Prefect (e.g. Pôle emploi, CCAS, Cap emploi…). This is similar to case 2  with an additional
        flag for the organization:
            - User.kind = "prescriber"
            - PrescriberOrganization.is_authorized = True
            - PrescriberMembership

    In the last 2 cases, there can be n members by organization.

    Case 1: refers to an orienter without organisation ("orienteur solo").

    Case 2: refers to an unauthorized prescriber ("orienteur" or simply "prescripteur").

    Case 3: refers to an authorized prescriber ("prescripteur habilité").
    """

    ORGANIZATION_KIND = OrganizationKind.PRESCRIBER_ORGANIZATION

    # Rules:
    # - a SIRET was not mandatory in the past (some entries still have a "blank" siret)
    # - a SIRET is now required for all organizations, except for Pôle emploi agencies
    # - a SIRET now can have several kinds
    # This is enforced at the DB level with a `unique_together` constraint + `null=True`.
    # `null=True` is required to avoid unique constraint violations when saving multiple
    # objects with "blank" values (e.g. Pôle emploi agencies or old entries that existed
    # prior to the mandatory siret).
    # See https://docs.djangoproject.com/en/3.1/ref/models/fields/#null
    siret = models.CharField(verbose_name="siret", max_length=14, validators=[validate_siret], null=True, blank=True)
    kind = models.CharField(
        verbose_name="type",
        max_length=20,
        choices=PrescriberOrganizationKind.choices,
        default=PrescriberOrganizationKind.OTHER,
    )
    is_brsa = models.BooleanField(
        verbose_name="conventionné pour le suivi des BRSA",
        default=False,
        help_text="Indique si l'organisme est conventionné par le conseil départemental pour le suivi des BRSA.",
    )
    phone = models.CharField(verbose_name="téléphone", max_length=20, blank=True)
    email = models.EmailField(verbose_name="e-mail", blank=True)
    website = models.URLField(verbose_name="site web", blank=True)
    description = models.TextField(verbose_name="description", blank=True)
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        verbose_name="membres",
        through="PrescriberMembership",
        blank=True,
        through_fields=("organization", "user"),
    )
    code_safir_pole_emploi = models.CharField(
        verbose_name="code Safir",
        help_text="Code unique d'une agence France Travail.",
        validators=[validate_code_safir],
        max_length=5,
        blank=True,
        # Empty values are stored as NULL if both `null=True` and `unique=True` are set.
        # This avoids unique constraint violations when saving multiple objects with blank values.
        null=True,
        unique=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="créé par",
        related_name="created_prescriber_organization_set",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,  # For traceability and accountability
    )

    authorization_status = models.CharField(
        verbose_name="statut de l'habilitation",
        max_length=20,
        choices=PrescriberAuthorizationStatus.choices,
        default=PrescriberAuthorizationStatus.NOT_SET,
    )
    authorization_updated_at = models.DateTimeField(verbose_name="date de MAJ du statut de l'habilitation", null=True)
    authorization_updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="dernière MAJ de l'habilitation par",
        related_name="authorization_status_set",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,  # Only staff can update it, and we shouldn't delete one of those accounts
    )

    # Use the generic relation to let NotificationSettings being collected on deletion
    notification_settings = GenericRelation(
        "communications.NotificationSettings",
        content_type_field="structure_type",
        object_id_field="structure_pk",
        related_query_name="prescriber_organization",
    )
    is_searchable = models.BooleanField(
        verbose_name="peut apparaître dans la recherche", default=True, db_default=True
    )

    objects = PrescriberOrganizationManager.from_queryset(PrescriberOrganizationQuerySet)()

    class Meta:
        verbose_name = "organisation"
        constraints = [
            models.UniqueConstraint(
                name="unique_siret_per_kind",
                fields=["siret", "kind"],
                condition=~models.Q(kind=PrescriberOrganizationKind.OTHER),
                violation_error_message=(
                    'Seules les organisations de type "Autre" peuvent avoir '
                    "des doublons avec un SIRET non null identique."
                ),
            ),
            models.CheckConstraint(
                name="validated_odc_is_brsa",
                condition=~models.Q(
                    authorization_status=PrescriberAuthorizationStatus.VALIDATED,
                    kind=PrescriberOrganizationKind.ODC,
                    is_brsa=False,
                ),
                violation_error_message=(
                    "Une organisation habilitée délégataire d'un Conseil Départemental "
                    "doit être conventionnée pour le suivi des BRSA."
                ),
            ),
            models.CheckConstraint(
                name="prevent_validated_authorization_if_other",
                condition=~models.Q(
                    authorization_status=PrescriberAuthorizationStatus.VALIDATED,
                    kind=PrescriberOrganizationKind.OTHER,
                ),
                violation_error_message='Une organisation habilitée ne peut pas être de type "Autre".',
            ),
            models.CheckConstraint(
                name="prevent_not_required_authorization_unless_other",
                condition=~models.Q(
                    authorization_status=PrescriberAuthorizationStatus.NOT_REQUIRED,
                )
                | models.Q(
                    kind=PrescriberOrganizationKind.OTHER,
                ),
                violation_error_message=(
                    'Seules les organisations de type "Autre" peuvent avoir le statut '
                    '"Pas d\'habilitation nécessaire".'
                ),
            ),
            models.CheckConstraint(
                condition=models.Q(siret__regex=r"\A[0-9]{14}\Z"),
                name="prescriber_organization_siret_regex",
            ),
        ]

    def clean(self, *args, **kwargs):
        super().clean()
        self.clean_code_safir_pole_emploi()
        self.clean_siret()

    def clean_code_safir_pole_emploi(self):
        """
        A code SAFIR can only be set for PE agencies.
        """
        if self.kind != PrescriberOrganizationKind.FT and self.code_safir_pole_emploi:
            raise ValidationError({"code_safir_pole_emploi": "Le Code Safir est réservé aux agences France Travail."})

    def clean_siret(self):
        """
        SIRET is required for all organizations, except for PE agencies.
        """
        if self.kind != PrescriberOrganizationKind.FT:
            if not self.siret:
                raise ValidationError({"siret": "Le SIRET est obligatoire."})
            if self._meta.model.objects.exclude(pk=self.pk).filter(siret=self.siret, kind=self.kind).exists():
                raise ValidationError({"siret": f"Ce SIRET est déjà utilisé avec le type '{self.kind}'."})

    @property
    def is_authorized(self):
        return self.authorization_status == PrescriberAuthorizationStatus.VALIDATED

    @property
    def accompaniment_categories(self):
        return categories_for_kind(self.kind)

    @property
    def accept_survey_url(self):
        """
        Returns the typeform's satisfaction survey URL to be sent after a successful hiring.
        """
        kwargs = {
            "idorganisation": self.pk,
            "region": self.region or "",
            "departement": self.department or "",
        }

        return get_tally_form_url("w2EoDp", **kwargs)

    def get_card_url(self):
        if not self.is_authorized:
            return None
        return reverse("prescribers_views:card", kwargs={"org_id": self.pk})

    def has_refused_authorization(self):
        return self.authorization_status == PrescriberAuthorizationStatus.REFUSED

    def has_pending_authorization(self):
        """
        Pending manual verification of authorization by support staff.
        """
        return self.authorization_status == PrescriberAuthorizationStatus.NOT_SET

    def requires_authorization_proof(self):
        """
        An unknown organization claiming to be authorized must provide a written proof.
        """
        return self.kind == PrescriberOrganizationKind.OTHER and self.has_pending_authorization()

    def validated_prescriber_organization_email(self):
        """
        Send an email to the user who asked for the validation
        of a new prescriber organization
        """
        to = [u.email for u in self.active_members]
        context = {"organization": self}
        subject = "prescribers/email/validated_prescriber_organization_email_subject.txt"
        body = "prescribers/email/validated_prescriber_organization_email_body.md"
        return get_email_message(to, context, subject, body)

    def refused_prescriber_organization_email(self):
        """
        Send an email to the user who asked for the validation
        of a new prescriber organization when refused
        """
        to = [u.email for u in self.active_members]
        context = {"organization": self}
        subject = "prescribers/email/refused_prescriber_organization_email_subject.txt"
        body = "prescribers/email/refused_prescriber_organization_email_body.md"
        return get_email_message(to, context, subject, body)

    def must_validate_prescriber_organization_email(self):
        """
        Send an email to the support:
        signup of a **newly created** prescriber organization, with unregistered/unchecked org
        => prescriber organization authorization must be validated
        """
        to = [settings.ITOU_EMAIL_CONTACT]
        context = {
            "organization": self,
            "admin_url": get_absolute_url(
                reverse("admin:prescribers_prescriberorganization_change", kwargs={"object_id": self.pk})
            ),
        }
        subject = "prescribers/email/must_validate_prescriber_organization_email_subject.txt"
        body = "prescribers/email/must_validate_prescriber_organization_email_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def is_dgft(self):
        """
        DGFT, as in "Direction Générale France Travail" is a special FT agency which oversees the whole country.
        """
        return self.kind == PrescriberOrganizationKind.FT and self.code_safir_pole_emploi == DGFT_SAFIR_CODE

    @property
    def is_drft(self):
        """
        DRFT, as in "Direction Régionale France Travail", are special FT agencies which oversee their whole region.
        """
        return self.kind == PrescriberOrganizationKind.FT and self.code_safir_pole_emploi in DRFT_SAFIR_CODES

    @property
    def is_dtft(self):
        """
        DTFT, as in "Direction Territoriale France Travail", are special FT agencies which generally oversee
        their whole department and sometimes more than one department.
        """
        return (
            self.kind == PrescriberOrganizationKind.FT
            and self.code_safir_pole_emploi in DTFT_SAFIR_CODE_TO_DEPARTMENTS
        )

    def get_documentation_link(self):
        return "https://aide.emplois.inclusion.beta.gouv.fr/hc/fr/articles/14737265161617"

    def accept_authorization(self, user, source):
        log = self.authorization_logs.create(
            user=user,
            source=source,
            authorization_kind=self.kind,
            new_status=PrescriberAuthorizationStatus.VALIDATED,
        )
        self.authorization_status = PrescriberAuthorizationStatus.VALIDATED
        self.authorization_updated_at = log.timestamp
        self.authorization_updated_by = user
        if self.kind == PrescriberOrganizationKind.ODC:
            # This field will be removed soon
            self.is_brsa = True
            self.save(
                update_fields=[
                    "authorization_status",
                    "updated_at",
                    "is_brsa",
                    "authorization_updated_at",
                    "authorization_updated_by",
                ]
            )
        else:
            self.save(
                update_fields=[
                    "authorization_status",
                    "updated_at",
                    "authorization_updated_at",
                    "authorization_updated_by",
                ]
            )
        self.validated_prescriber_organization_email().send()

    def refuse_authorization(self, user, source):
        log = self.authorization_logs.create(
            user=user,
            source=source,
            authorization_kind=self.kind,
            new_status=PrescriberAuthorizationStatus.REFUSED,
        )
        self.authorization_status = PrescriberAuthorizationStatus.REFUSED
        self.authorization_updated_at = log.timestamp
        self.authorization_updated_by = user
        self.kind = PrescriberOrganizationKind.OTHER
        if self.is_brsa:
            # This field will be removed soon
            self.is_brsa = False
            self.save(
                update_fields=[
                    "authorization_status",
                    "kind",
                    "updated_at",
                    "is_brsa",
                    "authorization_updated_at",
                    "authorization_updated_by",
                ]
            )
        else:
            self.save(
                update_fields=[
                    "authorization_status",
                    "kind",
                    "updated_at",
                    "authorization_updated_at",
                    "authorization_updated_by",
                ]
            )
        self.refused_prescriber_organization_email().send()


class PrescriberAuthorizationLog(models.Model):
    organization = models.ForeignKey(
        PrescriberOrganization, on_delete=models.CASCADE, related_name="authorization_logs"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="authored_authorization_logs",
        null=True,
        on_delete=models.RESTRICT,  # For traceability and accountability
    )
    user_prescriber_organization = models.ForeignKey(
        "PrescriberOrganization",
        verbose_name="organisation prescriptrice à l'origine de la MAJ de l'habilitation",
        related_name="authored_authorization_logs",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,  # For traceability and accountability
    )
    user_institution = models.ForeignKey(
        "institutions.Institution",
        verbose_name="institution à l'origine de la MAJ de l'habilitation",
        related_name="authored_authorization_logs",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,  # For traceability and accountability
    )
    timestamp = models.DateTimeField(
        verbose_name="date de MAJ du statut de l'habilitation",
        # FIXME(alaurent) switch to auto_now_add=True
        default=timezone.now,
    )
    authorization_kind = models.CharField(
        verbose_name="type d'habilitation",
        choices=PrescriberOrganizationKind.choices,
    )
    new_status = models.CharField(
        verbose_name="nouveau statut de l'habilitation",
        choices=PrescriberAuthorizationLogStatus.choices,
    )
    source = models.CharField(
        verbose_name="source de l'action",
        choices=PrescriberAuthorizationLogSource.choices,
    )

    @property
    def user_org(self):
        return self.user_prescriber_organization or self.user_institution

    class Meta:
        verbose_name = "log de modification d'habilitations"
        verbose_name_plural = "logs de modification d'habilitations"
        constraints = [
            models.CheckConstraint(
                name="user_prescriber_organization_and_user_institution_not_both_set",
                condition=models.Q(user_prescriber_organization__isnull=True)
                | models.Q(user_institution__isnull=True),
                violation_error_message=(
                    "Les champs user_prescriber_organization et user_institution ne peuvent pas "
                    "être tous deux renseignés."
                ),
            ),
            models.CheckConstraint(
                name="prescriber_authorization_log_new_status_invalid",
                condition=Q(new_status__in=PrescriberAuthorizationLogStatus.values),
                violation_error_message="Le nouveau statut est nécessairement un de ceux logués.",
            ),
            models.CheckConstraint(
                name="prescriber_authorization_log_authorization_kind_invalid",
                condition=Q(
                    ~Q(authorization_kind__in=[PrescriberOrganizationKind.OTHER, ""])
                    # We didn"t save the refused kind before this model was added
                    | Q(source=PrescriberAuthorizationLogSource.LEGACY, authorization_kind="")
                ),
                violation_error_message='Le type ne peut pas être "Autre" ou "".',
            ),
            models.CheckConstraint(
                name="prescriber_authorization_log_source_user_consistency",
                condition=Q(
                    source__in=[PrescriberAuthorizationLogSource.ADMIN, PrescriberAuthorizationLogSource.PROFESSIONAL],
                    user__isnull=False,
                )
                | Q(source=PrescriberAuthorizationLogSource.FT_SYNC, user__isnull=True)
                | Q(source=PrescriberAuthorizationLogSource.LEGACY),
                violation_error_message="La source et le champ user ne sont pas cohérents.",
            ),
            models.CheckConstraint(
                name="prescriber_authorization_log_user_org_consistency",
                condition=Q(
                    Q(user_prescriber_organization__isnull=True, user_institution__isnull=True)
                    & ~Q(source=PrescriberAuthorizationLogSource.PROFESSIONAL)
                )
                | Q(
                    ~Q(user_prescriber_organization__isnull=True, user_institution__isnull=True)
                    & Q(source=PrescriberAuthorizationLogSource.PROFESSIONAL),
                ),
                violation_error_message=(
                    "Un des champs user_prescriber_organization ou user_institution doit être renseigné "
                    'quand la source est "PROFESSIONAL".'
                ),
            ),
            models.CheckConstraint(
                name="prescriber_authorization_log_has_source",
                violation_error_message="La source est incorrecte.",
                condition=models.Q(source__in=PrescriberAuthorizationLogSource.values),
            ),
        ]


class PrescriberMembership(MembershipAbstract):
    """Intermediary model between `User` and `PrescriberOrganization`."""

    organization = models.ForeignKey(PrescriberOrganization, on_delete=models.CASCADE, related_name="memberships")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="updated_prescribermembership_set",
        null=True,
        on_delete=models.RESTRICT,  # For traceability and accountability
        verbose_name="mis à jour par",
    )
    function = models.CharField(
        verbose_name="fonction occupée dans l’organisation",
        max_length=MEMBERSHIP_FUNCTION_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
    )

    class Meta:
        unique_together = ("user_id", "organization_id")

    def request_for_invitation(self, requestor):
        """
        A new user can ask for an invitation to join a prescriber organization.
        The list of members is sorted by:
        - admin
        - date joined
        and the first member of the list will be contacted.
        This feature is only available for prescribers but it should
        be common to every organization.
        """
        to_user = self.user
        to = [to_user.email]
        data = {
            "first_name": requestor.first_name,
            "last_name": requestor.last_name,
            "email": requestor.email,
            # The invitation form offers to switch to this organization when another one is active
            "organization": self.organization.uid,
        }
        invitation_url = "{}?{}".format(reverse("invitations_views:invite_prescriber_with_org"), urlencode(data))
        context = {
            "to": to_user,
            "organization": self.organization,
            "requestor": requestor,
            "full_name": requestor.get_full_name(),
            "email": requestor.email,
            "invitation_url": get_absolute_url(invitation_url),
        }
        subject = "common/emails/request_for_invitation_subject.txt"
        body = "common/emails/request_for_invitation_body.md"
        return get_email_message(to, context, subject, body)

    def get_organization(self):
        return self.organization
