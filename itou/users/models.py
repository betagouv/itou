import datetime
import logging
import time
import uuid
from collections import Counter
from functools import reduce

from allauth.account.forms import default_token_generator
from allauth.account.utils import user_pk_to_url_str
from citext import CIEmailField
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.auth.models import AbstractUser, UserManager
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.search import (
    Lexeme,
    SearchQuery,
    SearchRank,
    SearchVector,
    SearchVectorField,
    psql_escape,
)
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxLengthValidator, RegexValidator
from django.db import models
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Upper
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.functional import cached_property
from django.utils.safestring import mark_safe

from itou.asp.models import (
    AllocationDuration,
    Commune,
    Country,
    EducationLevel,
    EITIContributions,
    LaneExtension,
    LaneType,
    RSAAllocation,
)
from itou.common_apps.address.departments import department_from_postcode
from itou.common_apps.address.format import compute_hexa_address
from itou.common_apps.address.models import AddressMixin
from itou.companies.constants import IAE_CONTRACT_ENDING_SOON_DAYS
from itou.companies.enums import ProSupportReportBarrier
from itou.companies.models import Company, CompanyMembership, Contract, ProSupportReport
from itou.emails.utils import get_email_message
from itou.otp.models import ItouTOTPDevice
from itou.prescribers.enums import PrescriberAuthorizationStatus
from itou.prescribers.models import PrescriberMembership, PrescriberOrganization
from itou.users.enums import (
    ActionKind,
    AssignmentEndReason,
    BarriersStatementSource,
    IdentityCertificationAuthorities,
    IdentityProvider,
    JobSeekerAssignmentDisplayMode,
    JobSeekerCreationSource,
    LackOfNIRReason,
    LackOfPoleEmploiId,
    Nationality,
    Title,
    UserKind,
)
from itou.users.notifications import JobSeekerCreatedByProxyNotification
from itou.utils import iso_standards
from itou.utils.apis import api_particulier
from itou.utils.db import or_queries
from itou.utils.france_standards import NIR
from itou.utils.legal_terms import get_latest_terms_datetime
from itou.utils.models import AbstractFieldsHistoryModel
from itou.utils.templatetags.str_filters import mask_unless
from itou.utils.urls import get_absolute_url
from itou.utils.validators import validate_birthdate, validate_nir, validate_pole_emploi_id


logger = logging.getLogger(__name__)

# Written by API Particulier only, and reset whenever the identity it was queried with changes.
RSA_CERTIFICATION_FIELDS = [
    "rsa_certified_beneficiary",
    "rsa_certified_start_date",
    "rsa_certification_checked_at",
    "rsa_last_certification_attempt_at",
]

ERROR_UNIQUE_NIR_CODE = "unique_nir_if_not_empty"


class UserQuerySet(models.QuerySet):
    def get_eligibility_validated_lookup(self, siae=None):
        from itou.approvals.models import Approval
        from itou.eligibility.models import EligibilityDiagnosis

        return Exists(
            Approval.objects.filter(
                user=OuterRef("pk"),
            ).valid()
        ) | Exists(
            EligibilityDiagnosis.objects.for_job_seeker_and_siae(
                OuterRef("pk"),
                siae=siae,
            ).valid()
        )

    def eligibility_validated(self, siae=None):
        return self.filter(self.get_eligibility_validated_lookup(siae=siae))

    def eligibility_pending(self, siae=None):
        return self.exclude(self.get_eligibility_validated_lookup(siae=siae))

    def with_advisors_count(self, active=True):
        status_filter = Q()
        annotation_name = "advisors_nb"
        match active:
            case True:
                status_filter = Q(job_seeker_assignments__ended_at=None)
                annotation_name = "active_advisors_nb"
            case False:
                status_filter = ~Q(job_seeker_assignments__ended_at=None)
                annotation_name = "old_advisors_nb"

        return self.alias(
            known_advisors_nb=Count(
                "job_seeker_assignments__professional",
                distinct=True,
                filter=Q(job_seeker_assignments__assigned_to_unknown_advisor=False) & status_filter,
            ),
            unknown_advisors_nb=Count(
                "job_seeker_assignments__assigned_to_unknown_advisor",
                filter=Q(job_seeker_assignments__assigned_to_unknown_advisor=True) & status_filter,
            ),
        ).annotate(**{annotation_name: F("known_advisors_nb") + F("unknown_advisors_nb")})

    def contract_ending_soon_lookup(self, siae=None):
        today = timezone.localdate()
        time_window = (today, today + datetime.timedelta(days=IAE_CONTRACT_ENDING_SOON_DAYS))
        contract_subquery = Contract.objects.filter(job_seeker=OuterRef("pk"), end_date__range=time_window)
        if siae:
            contract_subquery = contract_subquery.filter(company=siae)
        return Exists(contract_subquery)

    def has_contract_ending_soon(self, siae=None):
        return self.filter(self.contract_ending_soon_lookup(siae))

    def with_contract_ending_soon(self, siae=None):
        return self.annotate(contract_ending_soon=self.contract_ending_soon_lookup(siae))

    def last_contract_pk_lookup(self, siae=None):
        contracts = Contract.objects.filter(job_seeker=OuterRef(OuterRef("pk")))
        if siae:
            contracts = contracts.filter(company=siae)
        return Subquery(contracts.order_by("-start_date", "-pk").values("pk")[:1])

    def last_contract_ended_with_valid_approval_lookup(self, siae=None):
        from itou.approvals.models import Approval

        # Looked up among all companies: an employee hired elsewhere since has found a solution.
        last_contract = Contract.objects.filter(pk=self.last_contract_pk_lookup(), end_date__lt=timezone.localdate())
        if siae:
            last_contract = last_contract.filter(company=siae)
        return Q(Exists(last_contract), Exists(Approval.objects.filter(user=OuterRef("pk")).valid()))

    def at_end_of_journey(self, siae=None):
        return self.filter(
            Q(self.contract_ending_soon_lookup(siae)) | self.last_contract_ended_with_valid_approval_lookup(siae)
        )

    def with_end_of_journey(self, siae=None):
        return self.with_contract_ending_soon(siae).annotate(
            last_contract_ended_with_valid_approval=self.last_contract_ended_with_valid_approval_lookup(siae),
        )

    def with_last_contract_end_date(self, siae):
        return self.annotate(
            last_contract_end_date=Subquery(
                Contract.objects.filter(pk=self.last_contract_pk_lookup(siae=siae)).values("end_date")
            )
        )

    def with_last_contract_has_pro_support_report(self, siae):
        return self.annotate(
            last_contract_has_pro_support_report=Exists(
                ProSupportReport.objects.filter(
                    contract=self.last_contract_pk_lookup(siae=siae)
                ).covering_contract_end_date()
            )
        )

    def with_last_contract_pro_support_report_public_id(self, siae):
        return self.annotate(
            last_contract_pro_support_report_public_id=Subquery(
                ProSupportReport.objects.filter(contract=self.last_contract_pk_lookup(siae=siae))
                .covering_contract_end_date()
                # Several reports cover a contract whose renewal was cancelled: the latest one is shown.
                .order_by("-contract_end_date")
                .values("public_id")[:1]
            )
        )

    def search_by_full_name(self, name):
        """
        Eficient search using PSQL full text search.

        All words in the name query are searched as a word prefix in the user
        full name.
        """
        # Lexeme("&") runs psql_escape("&"), which returns None and cannot be dumped in the query.
        # Traceback on Django 6.0.9:
        # File ~/dev/django/django/contrib/postgres/search.py:23, in UTF8Dumper.dump(self, obj)
        # def dump(self, obj):
        #    return bytes(obj, "utf-8")
        # TypeError: encoding without a string argument
        #
        # Fixed in Django 6.2+.
        lexemes = []
        for word in name.split():
            escaped = psql_escape(word)
            if escaped is not None and escaped.strip():
                lexemes.append(Lexeme(word, prefix=True))
        if not lexemes:
            return self.none()
        search_query = SearchQuery(reduce(Lexeme.__and__, lexemes), config="simple_unaccent", search_type="raw")
        users_qs = self.filter(full_name_search_vector=search_query)
        users_qs = users_qs.annotate(rank=SearchRank("full_name_search_vector", search_query)).order_by("-rank")
        return users_qs


class ItouUserManager(UserManager.from_queryset(UserQuerySet)):
    @classmethod
    def normalize_email(cls, email):
        if email is None:
            return None
        return super().normalize_email(email)

    def get_duplicated_pole_emploi_ids(self):
        """
        Returns an array of `pole_emploi_id` used more than once:

            ['6666666A', '7777777B', '8888888C', '...']

        Performs this kind of SQL (with extra filters):

            select pole_emploi_id, count(*)
            from users_user
            group by pole_emploi_id, birthdate
            having count(*) > 1

        Used in the `deduplicate_job_seekers` management command.
        Implemented as a manager method to make unit testing easier.
        """
        return (
            self.values("jobseeker_profile__pole_emploi_id")
            .filter(kind=UserKind.JOB_SEEKER)
            # Skip empty `pole_emploi_id`.
            .exclude(jobseeker_profile__pole_emploi_id="")
            # Skip 31 cases where `00000000` was used as the `pole_emploi_id`.
            .exclude(jobseeker_profile__pole_emploi_id="00000000")
            # Group by.
            .values("jobseeker_profile__pole_emploi_id")
            .annotate(num_of_duplications=Count("jobseeker_profile__pole_emploi_id"))
            .filter(num_of_duplications__gt=1)
            .values_list("jobseeker_profile__pole_emploi_id", flat=True)
        )

    def get_duplicates_by_pole_emploi_id(self, prefetch_related_lookups=None):
        """
        Find duplicates with the same `pole_emploi_id` and `birthdate`
        and returns a dict:

            {
                '5589555S': [<User: a>, <User: b>],
                '7744222A': [<User: x>, <User: y>, <User: z>],
                ...
            }

        Used in the `deduplicate_job_seekers` management command.
        Implemented as a manager method to make unit testing easier.
        """
        users = self.select_related("jobseeker_profile").filter(
            jobseeker_profile__pole_emploi_id__in=self.get_duplicated_pole_emploi_ids()
        )
        if prefetch_related_lookups:
            users = users.prefetch_related(*prefetch_related_lookups)

        result = dict()
        for user in users:
            result.setdefault(user.jobseeker_profile.pole_emploi_id, []).append(user)

        pe_id_to_remove = []

        for pe_id, duplicates in result.items():
            same_birthdate = all(
                user.jobseeker_profile.birthdate == duplicates[0].jobseeker_profile.birthdate for user in duplicates
            )

            if not same_birthdate:
                # Two users with the same `pole_emploi_id` but a different
                # `birthdate` are not guaranteed to be duplicates.
                if len(duplicates) == 2:
                    pe_id_to_remove.append(pe_id)
                    continue

                # Keep only users with the same most common birthdate.
                list_of_birthdates = [u.jobseeker_profile.birthdate for u in duplicates]
                c = Counter(list_of_birthdates)
                most_common_birthdate = c.most_common(1)[0][0]

                duplicates_with_same_birthdate = [
                    u for u in duplicates if u.jobseeker_profile.birthdate == most_common_birthdate
                ]

                if len(duplicates_with_same_birthdate) == 1:
                    # We stop if there is only one user left.
                    pe_id_to_remove.append(pe_id)
                else:
                    result[pe_id] = duplicates_with_same_birthdate

        for pe_id in pe_id_to_remove:
            del result[pe_id]

        return result

    def assigned_job_seeker_ids(self, user, organization, from_all_coworkers=False, stalled=None, archived=None):
        """
        Return the ids of job seekers that appear in the user's job seekers list view, using
        JobSeekerAssignment objects.

        With from_all_coworkers=False :
        - job seekers assigned to the user with the given organization
        - job seekers assigned to the user with no organization

        With from_all_coworkers=True:
        - all the previous
        - job seekers created by a member of the given organization
        """

        assignments_qs = JobSeekerAssignment.objects.assigned_to(user, organization, from_all_coworkers, archived)

        if stalled is not None:
            assignments_qs = assignments_qs.filter(
                JobSeekerProfileQuerySet.is_considered_stalled_condition(stalled, "job_seeker__jobseeker_profile__")
            )

        return self.filter(Exists(assignments_qs.filter(job_seeker=OuterRef("pk")))).values_list("pk", flat=True)


class User(AbstractUser, AddressMixin, AbstractFieldsHistoryModel):
    """
    Custom user model.

    Default fields are listed here:
    https://github.com/django/django/blob/f3901b5899d746dc5b754115d94ce9a045b4db0a/django/contrib/auth/models.py#L321

    Auth is managed with django-allauth.

    To retrieve SIAEs this user belongs to:
        self.company_set.all()
        self.companymembership_set.all()

    To retrieve prescribers this user belongs to:
        self.prescriberorganization_set.all()
        self.prescribermembership_set.all()


    The User model has a "companion" model in the `external_data` app,
    for third-party APIs data import concerns (class `JobSeekerExternalData`).

    At the moment, only users (job seekers) connected via FT Connect
    have external data stored.

    More details in `itou.external_data.models` module
    """

    # Configuration for AbstractHistoryModel
    FIELDS_HISTORY_TRIGGER_NAME = "user_fields_history"
    FIELDS_HISTORY_TRIGGER_FIELDS = [
        "first_name",
        "last_name",
        "title",
        "email",
        "phone",
        "address_line_1",
        "address_line_2",
        "post_code",
        "city",
        "email_tracking_consent",
        "email_tracking_consent_updated_at",
    ]

    ERROR_EMAIL_ALREADY_EXISTS = "Cet e-mail existe déjà."

    title = models.CharField(
        max_length=3,
        verbose_name="civilité",
        blank=True,
        default="",
        choices=Title.choices,
    )
    full_name_search_vector = models.GeneratedField(
        expression=SearchVector("first_name", "last_name", config="simple_unaccent"),
        output_field=SearchVectorField(),
        verbose_name="nom complet utilisé pour rechercher un utilisateur",
        db_persist=True,
    )

    email = CIEmailField(
        "adresse e-mail",
        db_index=True,
        # Empty values are stored as NULL if both `null=True` and `unique=True` are set.
        # This avoids unique constraint violations when saving multiple objects with blank values.
        null=True,
        unique=True,
    )
    phone = models.CharField(verbose_name="téléphone", max_length=20, blank=True)

    kind = models.CharField(verbose_name="type", choices=UserKind.choices, blank=False)

    identity_provider = models.CharField(
        max_length=20,
        verbose_name="fournisseur d'identité (SSO)",
        default=IdentityProvider.DJANGO,
        choices=IdentityProvider.choices,
    )

    has_completed_welcoming_tour = models.BooleanField(verbose_name="parcours de bienvenue effectué", default=False)

    created_by = models.ForeignKey(
        "self",
        verbose_name="créé par",
        on_delete=models.RESTRICT,  # For traceability and accountability
        null=True,
        blank=True,
    )
    external_data_source_history = models.JSONField(
        verbose_name="information sur la source des champs",
        blank=True,
        null=True,
        encoder=DjangoJSONEncoder,
    )

    last_checked_at = models.DateTimeField(verbose_name="date de dernière vérification", default=timezone.now)

    terms_accepted_at = models.DateTimeField(
        editable=False,
        verbose_name="date de dernière acceptation des CGU",
        null=True,
        blank=True,
    )

    email_tracking_consent = models.BooleanField(
        verbose_name="consentement au suivi de l’ouverture des e-mails",
        db_default=False,
        default=False,
    )
    email_tracking_consent_updated_at = models.DateTimeField(
        editable=False,
        verbose_name="date du choix de suivi de l’ouverture des e-mails",
        help_text="Vide si l’utilisateur n’a jamais été interrogé",
        null=True,
        blank=True,
    )

    public_id = models.UUIDField(
        verbose_name="identifiant public",
        help_text="identifiant opaque, pour les API et les URLs publiques",
        default=uuid.uuid4,
        unique=True,
    )

    address_filled_at = models.DateTimeField(
        verbose_name="date de dernier remplissage de l'adresse",
        null=True,
        help_text="Mise à jour par autocomplétion de l'utilisateur",
    )

    # for first connections prior to 2024-06-01 the first_login is set to date_joined
    first_login = models.DateTimeField(verbose_name="date de première connexion", null=True, blank=True)

    upcoming_deletion_notified_at = models.DateTimeField(
        verbose_name="date de notification de l'anonymisation à venir", null=True, blank=True
    )

    allow_next_sso_sub_update = models.BooleanField(
        verbose_name="mise à jour SSO",
        help_text="Autoriser la mise à jour du sub à la prochaine connexion",
        db_default=False,
    )

    objects = ItouUserManager()

    class Meta(AbstractUser.Meta):
        indexes = [
            models.Index(
                OpClass(Upper("email"), name="text_pattern_ops"),
                name="users_user_email_upper",
            ),
            GinIndex("full_name_search_vector", name="users_user_full_name_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                name="staff_and_superusers",
                violation_error_message="Seul un utilisateur ITOU_STAFF peut avoir is_staff ou is_superuser de vrai.",
                condition=models.Q(~models.Q(kind=UserKind.ITOU_STAFF) & models.Q(is_staff=False, is_superuser=False))
                | models.Q(kind=UserKind.ITOU_STAFF, is_staff=True),
            ),
            models.CheckConstraint(
                name="has_kind",
                violation_error_message="Le type d’utilisateur est incorrect.",
                condition=(
                    models.Q(kind=UserKind.ITOU_STAFF)
                    | models.Q(kind=UserKind.JOB_SEEKER)
                    | models.Q(kind=UserKind.PROFESSIONAL)
                ),
            ),
            models.CheckConstraint(
                name="identity_provider_kind",
                violation_error_message="Le type SSO n'est pas compatible avec ce type d’utilisateur.",
                condition=(
                    models.Q(identity_provider=IdentityProvider.DJANGO)
                    | models.Q(identity_provider=IdentityProvider.FRANCE_CONNECT, kind=UserKind.JOB_SEEKER)
                    | models.Q(identity_provider=IdentityProvider.FT_CONNECT, kind=UserKind.JOB_SEEKER)
                    | models.Q(identity_provider=IdentityProvider.PRO_CONNECT, kind=UserKind.PROFESSIONAL)
                    | models.Q(identity_provider=IdentityProvider.PRO_CONNECT, kind=UserKind.ITOU_STAFF)
                ),
            ),
            models.CheckConstraint(
                name="inclusion_staff",
                violation_error_message="Cette adresse email n’est pas autorisée pour les administrateurs.",
                condition=models.Q(
                    ~models.Q(is_staff=True, is_active=True) | models.Q(email__endswith="@inclusion.gouv.fr")
                ),
            ),
            models.CheckConstraint(
                name="no_empty_string_email",
                violation_error_message="L’email ne doit pas être vide.",
                condition=~models.Q(email=""),
            ),
        ]
        permissions = [
            ("hijack", "Can impersonate (hijack) other accounts"),
            ("export_cta", "Can export CTA file"),
            ("merge_users", "Can merge users"),
            ("disable_password_auth", "Can disable password authentication"),
        ]

    def __init__(self, *args, _auto_create_job_seeker_profile=True, **kwargs):
        super().__init__(*args, **kwargs)
        self._auto_create_job_seeker_profile = _auto_create_job_seeker_profile
        self.set_old_values()

    def __str__(self):
        return f"{self.kind} — pk={self.pk}"

    @property
    def display_with_pii(self):
        return f"{self.get_full_name()} — {self.email}"

    def set_old_values(self):
        self._old_values = self.__dict__.copy()

    def has_data_changed(self, fields):
        if hasattr(self, "_old_values"):
            for field in fields:
                if getattr(self, field) != self._old_values[field]:
                    return True
        return False

    def save(self, *args, **kwargs):
        must_create_profile = self._state.adding and self._auto_create_job_seeker_profile

        # Update department from postal code (if possible).
        self.department = department_from_postcode(self.post_code)
        self.validate_unique()

        # Update is_staff with kind
        if self.kind == UserKind.ITOU_STAFF:
            self.is_staff = True
        elif self.kind in UserKind:
            # Any other user kind isn't staff
            self.is_staff = False

        self.validate_constraints()

        # Capture Django update_last_login signal
        if self.first_login is None and self.last_login is not None:
            self.first_login = self.last_login
            if "update_fields" in kwargs and "last_login" in kwargs["update_fields"]:
                kwargs["update_fields"].append("first_login")

        super().save(*args, **kwargs)

        if self.is_job_seeker:
            if must_create_profile:
                JobSeekerProfile.objects.create(user=self)

            if not self._state.adding:
                profile_update_fields = set()
                if self.has_data_changed(["last_name", "first_name"]):
                    self.jobseeker_profile.pe_obfuscated_nir = None
                    self.jobseeker_profile.pe_last_certification_attempt_at = None
                    profile_update_fields |= {"pe_obfuscated_nir", "pe_last_certification_attempt_at"}
                    self.jobseeker_profile.identity_certifications.filter(
                        certifier=IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE
                    ).delete()
                if self.has_data_changed(["last_name", "first_name", "title"]):
                    self.jobseeker_profile.reset_rsa_certification()
                    profile_update_fields |= set(RSA_CERTIFICATION_FIELDS)
                if profile_update_fields:
                    self.jobseeker_profile.save(update_fields=profile_update_fields)

        self.set_old_values()

    def get_full_name(self):
        """
        Return the first_name plus the last_name, with a space in between.
        """
        full_name = f"{self.first_name.strip().title()} {self.last_name.upper()}"
        return full_name.strip()

    def get_inverted_full_name(self):
        """
        Return the last_name plus the first_name, with a space in between.
        """
        full_name = f"{self.last_name.upper()} {self.first_name.strip().title()}"
        return full_name.strip()

    def get_truncated_full_name(self):
        """
        Return first name but display only last name's first letter for privacy.
        """
        name = self.first_name.strip().title()
        if name and self.last_name:
            name = f"{name} {self.last_name[0].upper()}."
        return name

    def get_redacted_full_name(self):
        """
        Return full name in redacted form for privacy, e.g. J** H***h
        """

        def get_mask_for_part(part):
            visible_chars = 1 if len(part) <= 3 else 2
            last_char = part[-1] if visible_chars > 1 else ""
            return part[0] + "*" * (min(len(part) - visible_chars, 10)) + last_char

        # we don't use get_full_name here to limit the transformations applied to the user's names in this context
        return mask_unless(f"{self.first_name.title()} {self.last_name.title()}", False, get_mask_for_part)

    @property
    def is_job_seeker(self):
        return self.kind == UserKind.JOB_SEEKER

    @property
    def is_professional(self):
        return self.kind == UserKind.PROFESSIONAL

    @property
    def show_upcoming_mfa_activation_banner(self):
        if not settings.SHOW_UPCOMING_MFA_FOR_PROS_BANNER:
            return False
        if not (settings.REQUIRE_MFA_FOR_PROS and self.is_professional):
            return False
        # Do not show if user already authenticaed with internal or external MFA.
        if self.is_verified():
            return False
        # Do not show if user has already enrolled a device: we may be
        # displaying the "Verify OTP" form, no need to show the
        # banner there.
        return not ItouTOTPDevice.objects.filter(user=self, disabled_at=None).exists()

    @property
    def is_itou_staff(self):
        return self.kind == UserKind.ITOU_STAFF

    @property
    def is_itou_admin(self):
        return self.is_superuser or self.is_staff and self.groups.filter(name="itou-admin").exists()

    @property
    def job_seeker_department(self):
        if self.department:
            return self.department
        if self.is_job_seeker:
            return department_from_postcode(self.jobseeker_profile.hexa_post_code)
        return ""

    @property
    def prefix_deactivated_username(self):
        return f"old_{self.pk}"

    @property
    def deactivated_username(self):
        # `username` can hold the SSO `sub`.
        # When we deactivate a user, we want to free the identifier so the user can create a new account.
        # The `pk` makes the value unique avoiding conflict
        # if a new account with the freed `sub` is deactivated in turn.
        return f"{self.prefix_deactivated_username}_{self.username}"

    def is_created_by(self, user):
        return bool(self.created_by_id and self.created_by_id == user.pk)

    @property
    def has_sso_provider(self):
        return self.identity_provider != IdentityProvider.DJANGO

    @cached_property
    def has_verified_email(self):
        return self.emailaddress_set.filter(email=self.email, verified=True).exists()

    @cached_property
    def latest_approval(self):
        if not self.is_job_seeker:
            return None

        approvals = self.approvals.all()

        if not approvals:
            return None
        valid_approvals = [approval for approval in approvals if approval.is_valid]
        if valid_approvals:
            return valid_approvals[0]

        approval = sorted(
            approvals,
            key=lambda x: (
                -time.mktime(x.end_at.timetuple()),
                time.mktime(x.start_at.timetuple()),
            ),
        )[0]
        if approval.waiting_period_has_elapsed:
            return None
        return approval

    @property
    def has_valid_approval(self):
        return self.latest_approval and self.latest_approval.is_valid

    @property
    def has_latest_approval_in_waiting_period(self):
        return self.latest_approval and not self.latest_approval.is_valid

    def new_approval_blocked_by_waiting_period(self, siae, sender_prescriber_organization):
        """
        Don’t create approvals for users whose approval recently ended,
        unless an authorized prescriber asks for it, or the structure isn’t an SIAE.
        """
        is_sent_by_authorized_prescriber = (
            sender_prescriber_organization is not None and sender_prescriber_organization.is_authorized
        )

        # Only diagnoses made by authorized prescribers are taken into account.
        has_valid_diagnosis = self.has_valid_diagnosis()
        return (
            self.has_latest_approval_in_waiting_period
            and siae.is_subject_to_iae_rules
            and not (is_sent_by_authorized_prescriber or has_valid_diagnosis)
        )

    @property
    def is_handled_by_proxy(self):
        return bool(self.is_job_seeker and self.created_by_id and not self.last_login)

    @cached_property
    def is_prescriber_with_authorized_org_memberships(self):
        return (
            self.is_professional
            and self.prescribermembership_set.filter(
                organization__authorization_status=PrescriberAuthorizationStatus.VALIDATED
            ).exists()
        )

    @property
    def has_external_data(self):
        return self.is_job_seeker and hasattr(self, "jobseekerexternaldata")

    @property
    def has_jobseeker_profile(self):
        return self.is_job_seeker and hasattr(self, "jobseeker_profile")

    def has_valid_diagnosis(self, for_siae=None):
        return self.eligibility_diagnoses.has_considered_valid(job_seeker=self, for_siae=for_siae)

    def active_or_in_grace_period_company_memberships(self):
        """
        Return the company memberships accessible to the employer, which means either active
        or in grace period, with a minimum of database queries.
        """
        # Unfortunately we need two queries here, no solution was found to combine both
        # `company_set.active_or_in_grace_period()` and `companymembership_set` in a single query.
        user_company_set_pks = self.company_set.active_or_in_grace_period().values_list("pk", flat=True)
        memberships = (
            self.companymembership_set.select_related("company").filter(company__pk__in=user_company_set_pks).all()
        )
        return memberships

    def update_external_data_source_history_field(self, provider, field, value) -> bool:
        """
        Attempts to update the history json data for a field inside
        `external_data_source_history`, and returns a boolean if the user data was modified,
        so that the database save() can be performed later on

        We store a history of the various data sources for the user information
        inside `external_data_source_history`. It can look like:
        Since we only append data, they should all be chronologically sorted
        [
            {"field_name": "first_name", "source": "FC", "created_at": "…", "value": "Jean-Michel"},
            {"field_name": "birth_date", "source": "PC", "created_at": "…", "value": "…"},
            …

        """
        now = timezone.now()

        if not self.external_data_source_history:
            self.external_data_source_history = []

        try:
            field_history = list(
                filter(
                    lambda d: d["field_name"] == field,
                    self.external_data_source_history,
                )
            )
            current_value = field_history[-1]["value"]
        except IndexError:
            current_value = None
        if current_value == value:
            return False

        if field in ["last_name", "first_name"]:
            if current_value and current_value.casefold() == value.casefold():
                return False

        self.external_data_source_history.append(
            {
                "field_name": field,
                "source": provider.value,
                "created_at": now,
                "value": value,
            }
        )
        return True

    @classmethod
    def create_job_seeker_by_proxy(cls, proxy_user, acting_organization=None, **fields):
        """
        Used when a "prescriber" user creates another user of kind "job seeker".

        Minimum required keys in `fields` are:
            {
                "email": "foo@foo.com",
                "first_name": "Foo",
                "last_name": "Foo",
            }

        :param acting_organization: the organization on behalf of which the proxy_user is acting
        """
        username = cls.generate_unique_username()
        fields["kind"] = UserKind.JOB_SEEKER
        fields["created_by"] = proxy_user
        user = cls.objects.create_user(username, email=fields.pop("email"), **fields)
        JobSeekerCreatedByProxyNotification(
            user,
            job_seeker=user,
            creator=proxy_user,
            creator_org=acting_organization,
            account_activation_link=get_absolute_url(
                reverse(
                    "account_reset_password_from_key",
                    kwargs={"uidb36": user_pk_to_url_str(user), "key": default_token_generator.make_token(user)},
                )
            ),
        ).send()
        return user

    @classmethod
    def generate_unique_username(cls):
        """
        `AbstractUser.username` is a required field. It is not used in Itou but
         it is still required in places like `User.objects.create_user()` etc.

        We used to rely on `allauth.utils.generate_unique_username` to populate
        it with a random username but it often failed causing errors in Sentry.

        We now use a UUID4.
        """
        return uuid.uuid4().hex

    def get_kind_display(self):
        return UserKind(self.kind).label

    @property
    def must_accept_terms(self):
        if not self.is_professional:
            return False
        if self.terms_accepted_at is None:
            return True
        return self.terms_accepted_at < get_latest_terms_datetime()

    @property
    def can_answer_email_tracking_consent(self):
        return self.is_job_seeker or self.is_professional

    @property
    def must_answer_email_tracking_consent(self):
        return self.can_answer_email_tracking_consent and self.email_tracking_consent_updated_at is None

    def set_email_tracking_consent(self, consent):
        """Record the user’s choice about email open tracking (tracking pixel), with its date as a proof.

        Repeating the recorded choice is not a new answer: its date still proves when it was made.

        Returns:
            Whether the choice was recorded.
        """
        if self.email_tracking_consent_updated_at is not None and self.email_tracking_consent == consent:
            return False
        self.email_tracking_consent = consent
        self.email_tracking_consent_updated_at = timezone.now()
        return True

    @cached_property
    def last_assignment(self):
        if "job_seeker_assignments" in getattr(self, "_prefetched_objects_cache", []):
            # The data was already prefetched, hopefully with the related data (users, organizations)
            assignments = self.job_seeker_assignments.all()
        else:
            assignments = self.job_seeker_assignments.select_related(
                "professional", "prescriber_organization", "company"
            )
        if assignments:
            last_assignment = sorted(assignments, key=lambda j: j.last_action_at, reverse=True)[0]
            return last_assignment
        return None


def get_allauth_account_user_display(user):
    return user.email


class JobSeekerProfileQuerySet(models.QuerySet):
    @staticmethod
    def is_considered_stalled_condition(value, prefix=""):
        return Q(**{f"{prefix}is_stalled": value}) & ~Q(**{f"{prefix}is_not_stalled_anymore": value})


class JobSeekerProfileManager(models.Manager.from_queryset(JobSeekerProfileQuerySet)):
    def get_queryset(self):
        return super().get_queryset().defer("fields_history")


class JobSeekerProfile(AbstractFieldsHistoryModel):
    """
    Specific information about the job seeker

    Instead of augmenting the 'User' model, additional data is collected in a "profile" object.

    This user profile has 2 main parts:

    1 - Job seeker "administrative" situation

    These fields are part of the mandatory fields for EmployeeRecord processing:
    - education level
    - various social allowances flags and durations

    2 - Job seeker address in HEXA address format:

    The SNA (Service National de l'Adresse) has several certification / validation
    norms to verify french addresses:
    - Hexacle: house number level
    - Hexaposte: zip code level
    - Hexavia: street level
    + many others...

    For the employee record domain, this means that the job seeker address has to be
    formatted in a very specific way to be accepted as valid by ASP backend.

    These conversions and formatting processes are almost automatic,
    but absolutely not 100% error-proof.

    Formatted addresses are stored in this model, avoiding multiple calls to the
    reverse geocoding API at processing time.

    This kind of address are at the moment only used by the employee_record app,
    but their usage could be extended to other domains should the need arise.

    Note that despite the name, addresses of this model are not fully compliant
    with Hexa norms (but compliant enough to be accepted by ASP backend).
    """

    # Configuration for AbstractFieldsHistoryModel
    FIELDS_HISTORY_TRIGGER_NAME = "job_seeker_profile_fields_history"
    FIELDS_HISTORY_TRIGGER_FIELDS = [
        "asp_uid",
        "birth_country",
        "birth_place",
        "birthdate",
        "is_not_stalled_anymore",
        "nir",
        "pole_emploi_id",
    ]

    ERROR_NOT_RESOURCELESS_IF_OETH_OR_RQTH = "La personne n'est pas considérée comme sans ressources si OETH ou RQTH"
    ERROR_UNEMPLOYED_BUT_RQTH_OR_OETH = (
        "La personne ne peut être considérée comme sans emploi si employée OETH ou RQTH"
    )

    ERROR_HEXA_LANE_TYPE = "Le type de voie est obligatoire"
    ERROR_HEXA_LANE_NAME = "Le nom de voie est obligatoire"
    ERROR_HEXA_POST_CODE = "Le code postal est obligatoire"
    ERROR_HEXA_COMMUNE = "La commune INSEE est obligatoire"

    ERROR_JOBSEEKER_BIRTH_COUNTRY = "Le pays de naissance est obligatoire"
    ERROR_JOBSEEKER_TITLE = "La civilité du demandeur d'emploi est obligatoire"
    ERROR_JOBSEEKER_EDUCATION_LEVEL = "Le niveau de formation du demandeur d'emploi est obligatoire"
    ERROR_JOBSEEKER_PE_FIELDS = "L'identifiant et la durée d'inscription à France Travail vont de pair"
    ERROR_JOBSEEKER_INCONSISTENT_NIR_TITLE = (
        "Une erreur a été détectée."
        " La civilité renseignée ne correspond pas au numéro de sécurité sociale%s enregistré."
    )
    ERROR_JOBSEEKER_INCONSISTENT_NIR_BIRTHDATE = (
        "Une erreur a été détectée."
        " La date de naissance renseignée ne correspond pas au numéro de sécurité sociale%s enregistré."
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        verbose_name="demandeur d'emploi",
        related_name="jobseeker_profile",
    )

    birthdate = models.DateField(
        verbose_name="date de naissance",
        null=True,
        blank=True,
        validators=[validate_birthdate],
        db_index=True,
    )
    birth_place = models.ForeignKey(
        "asp.Commune",
        verbose_name="commune de naissance",
        related_name="jobseeker_profiles_born_here",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
    )
    birth_country = models.ForeignKey(
        "asp.Country",
        verbose_name="pays de naissance",
        related_name="jobseeker_profiles_born_here",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
    )
    nationality = models.CharField(
        verbose_name="nationalité",
        max_length=10,
        choices=Nationality.choices,
        null=True,
        blank=True,
    )

    # Don’t need to specify db_index because unique implies the creation of an index.
    nir = models.CharField(
        verbose_name="NIR",
        max_length=15,
        validators=[validate_nir],
        blank=True,
    )

    lack_of_nir_reason = models.CharField(
        verbose_name="pas de NIR ?",
        help_text="Indiquez la raison de l'absence de NIR.",
        max_length=30,
        choices=LackOfNIRReason.choices,
        blank=True,
    )

    # The two following Pôle emploi fields are reserved for job seekers.
    # They are used in the process of delivering an approval.
    # They depend on each other: one or the other must be filled but not both.

    # Pôle emploi ID is not guaranteed to be unique.
    # At least, we haven't received any confirmation of its uniqueness.
    # It looks like it pre-dates the national merger and may be unique
    # by user and by region…
    pole_emploi_id = models.CharField(
        verbose_name="identifiant France Travail",
        help_text=(
            "L’identifiant doit respecter l’un des deux formats autorisés :  "
            "8 caractères (7 chiffres suivis d'une lettre ou d'un chiffre) ou 11 chiffres."
        ),
        max_length=11,
        validators=[validate_pole_emploi_id],
        blank=True,
    )
    lack_of_pole_emploi_id_reason = models.CharField(
        verbose_name="pas d'identifiant France Travail ?",
        help_text=mark_safe(
            "Indiquez la raison de l'absence d'identifiant France Travail.<br>"
            "Renseigner l'identifiant France Travail des usagers inscrits "
            "permet d'instruire instantanément votre demande.<br>"
            "Dans le cas contraire un délai de deux jours est nécessaire "
            "pour effectuer manuellement les vérifications d’usage."
        ),
        choices=LackOfPoleEmploiId.choices,
        blank=True,
    )

    asp_uid = models.TextField(
        verbose_name="ID unique envoyé à l'ASP",
        help_text="Si vide, une valeur sera assignée automatiquement.",
        max_length=30,
        blank=True,
        unique=True,
        validators=[
            RegexValidator(
                r"^[0-9a-f]{30}$",
                "L'ID unique envoyé à l'ASP doit être composé de 30 caractères hexadécimaux.",
            ),
        ],
    )

    education_level = models.CharField(
        max_length=2,
        verbose_name="niveau de formation (ASP)",
        blank=True,
        choices=EducationLevel.choices,
    )

    resourceless = models.BooleanField(verbose_name="sans ressources", default=False)

    rqth_employee = models.BooleanField(
        verbose_name="titulaire de la RQTH",
        help_text="Reconnaissance de la qualité de travailleur handicapé",
        default=False,
    )
    oeth_employee = models.BooleanField(
        verbose_name="bénéficiaire de la loi handicap (OETH)",
        help_text="L'obligation d’emploi des travailleurs handicapés",
        default=False,
    )

    pole_emploi_since = models.CharField(
        max_length=2,
        verbose_name="inscrit à France Travail depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    unemployed_since = models.CharField(
        max_length=2,
        verbose_name="sans emploi depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    # Despite the name of this field in the ASP model (salarieBenefRSA),
    # this field is not a boolean, but has 3 different options
    # See asp.models.RSAAllocation for details
    has_rsa_allocation = models.CharField(
        max_length=6,
        verbose_name="salarié bénéficiaire du RSA",
        choices=RSAAllocation.choices,
        default=RSAAllocation.NO,
    )

    rsa_allocation_since = models.CharField(
        max_length=2,
        verbose_name="bénéficiaire du RSA depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    # Those three fields are fed by API Particulier only, when orienting a job seeker.
    # They are deliberately kept apart from has_rsa_allocation and rsa_allocation_since, which are
    # declared by the user, sent to the ASP and used to prefill the IAE eligibility diagnosis.
    rsa_certified_beneficiary = models.BooleanField(
        verbose_name="droits RSA ouverts (API Particulier)",
        null=True,
    )
    rsa_certified_start_date = models.DateField(
        verbose_name="droits RSA ouverts depuis le (API Particulier)",
        null=True,
        blank=True,
    )
    rsa_certification_checked_at = models.DateTimeField(
        verbose_name="date de vérification des droits RSA",
        null=True,
        blank=True,
    )
    rsa_last_certification_attempt_at = models.DateTimeField(
        verbose_name="dernière tentative de récupération des droits RSA",
        null=True,
        blank=True,
        editable=False,
        help_text="Date à laquelle nous avons tenté pour la dernière fois de récupérer les droits RSA",
    )

    ass_allocation_since = models.CharField(
        max_length=2,
        verbose_name="bénéficiaire de l'ASS depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    aah_allocation_since = models.CharField(
        max_length=2,
        verbose_name="bénéficiaire de l'AAH depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    # Fields specifics to the EITI
    are_allocation_since = models.CharField(
        max_length=2,
        verbose_name="bénéficiaire de l'ARE depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    activity_bonus_since = models.CharField(
        max_length=2,
        verbose_name="bénéficiaire de la prime d'activité depuis",
        blank=True,
        choices=AllocationDuration.choices,
    )

    cape_freelance = models.BooleanField(
        verbose_name="bénéficiaire CAPE",
        default=False,
    )

    cesa_freelance = models.BooleanField(
        verbose_name="bénéficiaire CESA",
        default=False,
    )

    actor_met_for_business_creation = models.CharField(
        verbose_name="acteur rencontré",
        help_text="Nom de l’acteur de la création d’entreprise rencontré dans le cadre d'une convention de partenariat / hors convention de partenariat",  # noqa: E501
        blank=True,
        validators=[
            MaxLengthValidator(100),
            RegexValidator(
                "^[a-zA-Z -]*$", "Seuls les caractères alphabétiques, le tiret et l'espace sont autorisés."
            ),
        ],
    )

    mean_monthly_income_before_process = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="revenu net mensuel moyen",
        help_text="Revenu net mensuel moyen du travailleur indépendant sur l’année précédant son entrée en parcours",
    )

    eiti_contributions = models.CharField(
        max_length=2,
        verbose_name="taux de cotisation du travailleur indépendant",
        blank=True,
        choices=EITIContributions.choices,
    )

    ase_exit = models.BooleanField(
        verbose_name="sortant de l'ASE (Aide Sociale à l'Enfance)",
        db_default=False,
        default=False,
    )
    isolated_parent = models.BooleanField(
        verbose_name="parent isolé",
        db_default=False,
        default=False,
    )
    housing_issue = models.BooleanField(
        verbose_name="personne sans hébergement ou hébergée ou ayant un parcours de rue",
        db_default=False,
        default=False,
    )
    refugee = models.BooleanField(
        verbose_name="réfugié statutaire ou bénéficiaire de la protection subsidiaire",
        db_default=False,
        default=False,
    )
    detention_exit_or_ppsmj = models.BooleanField(
        verbose_name="sortant de détention ou personne placée sous main de justice",
        db_default=False,
        default=False,
    )
    low_level_in_french = models.BooleanField(
        verbose_name="maîtrise de la langue française inférieure au niveau A1",
        db_default=False,
        default=False,
    )
    mobility_issue = models.BooleanField(
        verbose_name="problème de mobilité",
        db_default=False,
        default=False,
    )

    # Jobseeker address in Hexa format

    hexa_lane_number = models.CharField(max_length=10, verbose_name="numéro de la voie", blank=True, default="")
    hexa_std_extension = models.CharField(
        max_length=1,
        verbose_name="extension de voie",
        blank=True,
        default="",
        choices=LaneExtension.choices,
    )
    # No need to set blank=True, this field is never used with a text choice
    hexa_non_std_extension = models.CharField(
        max_length=10,
        verbose_name="extension de voie (non-repertoriée)",
        blank=True,
        default="",
    )
    hexa_lane_type = models.CharField(
        max_length=4,
        verbose_name="type de voie",
        blank=True,
        choices=LaneType.choices,
    )
    hexa_lane_name = models.CharField(max_length=120, verbose_name="nom de la voie", blank=True)
    hexa_additional_address = models.CharField(max_length=32, verbose_name="complément d'adresse", blank=True)
    hexa_post_code = models.CharField(max_length=6, verbose_name="code postal", blank=True)
    hexa_commune = models.ForeignKey(
        Commune,
        verbose_name="commune (ref. ASP)",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
    )

    pe_obfuscated_nir = models.CharField(
        verbose_name="identifiant France Travail chiffré",
        null=True,
        blank=True,
        max_length=48,
        help_text=(
            "Identifiant France Travail chiffré, utilisé dans la communication à France Travail. "
            "Son existence implique que le nom, prénom, date de naissance et NIR de cet usager "
            "sont connus et valides du point de vue de France Travail."
        ),
    )

    pe_last_certification_attempt_at = models.DateTimeField(
        verbose_name="date de la dernière tentative de certification",
        null=True,
        help_text="Date à laquelle nous avons tenté pour la dernière fois de certifier cet usager",
    )

    is_stalled = models.BooleanField(
        verbose_name="usager sans solution",
        default=False,
        editable=False,
        help_text=(
            "Un usager est dans la file active de l'IAE depuis plus de 30 jours "
            "s'il a émis une candidature dans les 6 derniers mois, "
            "n'a pas de candidature acceptée, "
            "et a émis sa première candidature il y a plus de 30 jours."
        ),
    )
    is_not_stalled_anymore = models.BooleanField(null=True, blank=True, db_default=None)

    creation_source = models.CharField(
        verbose_name="parcours de création",
        choices=JobSeekerCreationSource.choices,
        blank=True,
        db_default="",
        help_text="Parcours par lequel un professionnel a créé le compte de l'usager",
    )

    objects = JobSeekerProfileManager()

    class Meta(AbstractFieldsHistoryModel.Meta):
        verbose_name = "profil demandeur d'emploi"
        verbose_name_plural = "profils demandeur d'emploi"

        constraints = [
            # Make sure that if you have a lack_of_nir_reason value, you cannot have a nir value
            # (but we'll have a lot of users lacking both nir & lack_of_nir_reason values)
            models.CheckConstraint(
                condition=Q(lack_of_nir_reason="") | Q(nir=""),
                name="jobseekerprofile_lack_of_nir_reason_or_nir",
                violation_error_message=(
                    "Un utilisateur ayant un NIR ne peut avoir un motif justifiant l'absence de son NIR."
                ),
            ),
            # We can't traverse relation in CHECK constraint so we need to use an hardcoded PK
            models.CheckConstraint(
                condition=(
                    Q(birth_country=None, birth_place=None)
                    | Q(birth_country__isnull=False, birth_country=Country.FRANCE_ID, birth_place__isnull=False)
                    | Q(
                        ~Q(birth_country__isnull=False, birth_country=Country.FRANCE_ID),
                        Q(birth_place__isnull=True),
                    )
                ),
                name="jobseekerprofile_birth_country_and_place",
                violation_error_message=(
                    "La commune de naissance doit être spécifiée si et seulement si le pays de naissance est la "
                    "France."
                ),
            ),
            models.CheckConstraint(
                condition=(
                    Q(has_rsa_allocation="", rsa_allocation_since="")
                    | Q(has_rsa_allocation=RSAAllocation.NO, rsa_allocation_since="")
                    | Q(
                        has_rsa_allocation__in=[RSAAllocation.YES_WITH_MARKUP, RSAAllocation.YES_WITHOUT_MARKUP],
                        rsa_allocation_since__in=AllocationDuration.values,
                    )
                ),
                name="jobseekerprofile_rsa_allocation_consistency",
                violation_error_message=(
                    "La durée d'allocation RSA doit être spécifiée si et seulement si le demandeur d'emploi est "
                    "bénéficiaire du RSA."
                ),
            ),
            models.CheckConstraint(
                condition=Q(asp_uid__regex=r"^[0-9a-f]{30}$"),
                name="jobseekerprofile_asp_uid_format",
                violation_error_message="L'ID unique envoyé à l'ASP doit être composé de 30 caractères hexadécimaux.",
            ),
            models.UniqueConstraint(
                "nir",
                name="jobseekerprofile_unique_nir_if_not_empty",
                condition=~Q(nir=""),
                violation_error_code=ERROR_UNIQUE_NIR_CODE,
                violation_error_message="Ce numéro de sécurité sociale est déjà associé à un autre utilisateur.",
            ),
        ]
        indexes = [
            models.Index(
                fields=["is_stalled", "is_not_stalled_anymore"],
                name="users_jobseeker_stalled_idx",
                condition=Q(is_stalled=True),
            ),
        ]

    def __str__(self):
        return f"JobSeekerProfile — pk={self.pk}"

    @property
    def display_with_pii(self):
        return self.user.display_with_pii

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_old_values()

    def set_old_values(self):
        self._old_values = self.__dict__.copy()

    def has_data_changed(self, fields):
        if hasattr(self, "_old_values"):
            for field in fields:
                if getattr(self, field) != self._old_values[field]:
                    return True
        return False

    def reset_rsa_certification(self):
        """
        The API Particulier query is built from the identity of the job seeker: when it changes,
        what we stored describes somebody else’s rights.
        """
        self.rsa_certified_beneficiary = None
        self.rsa_certified_start_date = None
        self.rsa_certification_checked_at = None
        self.rsa_last_certification_attempt_at = None

    def _default_asp_uid(self):
        return salted_hmac(key_salt="job_seeker.id", value=self.user_id, algorithm="sha1").hexdigest()[:30]

    def save(self, force_insert=False, force_update=False, using=None, update_fields=None):
        if not self.asp_uid:
            self.asp_uid = self._default_asp_uid()
            if update_fields is not None:
                update_fields = set(update_fields) | {"asp_uid"}
        if self.has_data_changed(["birthdate", "nir"]) and not self._state.adding:
            self.pe_obfuscated_nir = None
            self.pe_last_certification_attempt_at = None
            if update_fields is not None:
                update_fields = set(update_fields) | {"pe_obfuscated_nir", "pe_last_certification_attempt_at"}
            self.identity_certifications.filter(
                certifier=IdentityCertificationAuthorities.API_FT_RECHERCHE_INDIVIDU_CERTIFIE
            ).delete()
        if self.has_data_changed(["birthdate", "birth_country_id", "birth_place_id"]) and not self._state.adding:
            self.reset_rsa_certification()
            if update_fields is not None:
                update_fields = set(update_fields) | set(RSA_CERTIFICATION_FIELDS)
        super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields)

        self.set_old_values()

    @staticmethod
    def clean_pole_emploi_fields(cleaned_data):
        """
        Validate Pôle emploi fields that depend on each other.
        Only for users with kind == job_seeker.
        It must be used in forms and modelforms that manipulate job seekers.
        """
        pole_emploi_id = cleaned_data.get("pole_emploi_id")
        lack_of_pole_emploi_id_reason = cleaned_data.get("lack_of_pole_emploi_id_reason")
        # One or the other must be filled.
        if not pole_emploi_id and not lack_of_pole_emploi_id_reason:
            raise ValidationError("Renseignez soit un identifiant France Travail, soit la raison de son absence.")
        # If both are filled, `pole_emploi_id` takes precedence (Trello #1724).
        if pole_emploi_id and lack_of_pole_emploi_id_reason:
            # Take advantage of the fact that `cleaned_data` is passed by sharing:
            # the object is shared between the caller and the called routine.
            cleaned_data["lack_of_pole_emploi_id_reason"] = ""

    @staticmethod
    def clean_nir_title_birthdate_fields(cleaned_data, remind_nir_in_error=False):
        """
        Validate consistency between NIR, title and birthdate
        """
        if cleaned_nir := NIR(cleaned_data.get("nir")):
            if cleaned_title := cleaned_data.get("title"):
                if (cleaned_nir.sex is iso_standards.Sex.MALE and cleaned_title != Title.M) or (
                    cleaned_nir.sex is iso_standards.Sex.FEMALE and cleaned_title != Title.MME
                ):
                    raise ValidationError(
                        JobSeekerProfile.ERROR_JOBSEEKER_INCONSISTENT_NIR_TITLE
                        % (f" {cleaned_nir}" if remind_nir_in_error else "")
                    )
            if (cleaned_birthdate := cleaned_data.get("birthdate")) and cleaned_nir.value[0] in "12":
                nir_year_month = f"{cleaned_nir.birth_year:02d}{cleaned_nir.birth_month:02d}"
                birthdate_year_month = cleaned_birthdate.strftime("%y%m")
                birthdate_inconsistency = False
                if 1 <= int(nir_year_month[2:4]) <= 12:
                    birthdate_inconsistency = nir_year_month != birthdate_year_month
                else:
                    # NIR month may be between 20 and 42 or 50 and 99 ¯\_(ツ)_/¯
                    # https://fr.wikipedia.org/wiki/Num%C3%A9ro_de_s%C3%A9curit%C3%A9_sociale_en_France#cite_note-B
                    # just check for the year
                    birthdate_inconsistency = nir_year_month[:2] != birthdate_year_month[:2]
                if birthdate_inconsistency:
                    raise ValidationError(
                        JobSeekerProfile.ERROR_JOBSEEKER_INCONSISTENT_NIR_BIRTHDATE
                        % (f" {cleaned_nir}" if remind_nir_in_error else "")
                    )

    def _clean_job_seeker_details(self):
        # Title is not mandatory for User, but it is for ASP
        if not self.user.title:
            raise ValidationError(self.ERROR_JOBSEEKER_TITLE)

        if not self.education_level:
            raise ValidationError(self.ERROR_JOBSEEKER_EDUCATION_LEVEL)
        if not self.birth_country:
            raise ValidationError(self.ERROR_JOBSEEKER_BIRTH_COUNTRY)

    def _clean_job_seeker_hexa_address(self):
        # Check if any fields of the hexa address is filled
        if not any(
            [
                self.hexa_lane_number,
                self.hexa_std_extension,
                self.hexa_non_std_extension,
                self.hexa_lane_type,
                self.hexa_lane_name,
                self.hexa_additional_address,
                self.hexa_post_code,
                self.hexa_commune,
            ]
        ):
            # Nothing to check
            return

        # if any 'hexa' field is given, then check all mandatory fields
        # (all or nothing)
        if not self.hexa_lane_type:
            raise ValidationError(self.ERROR_HEXA_LANE_TYPE)

        if not self.hexa_lane_name:
            raise ValidationError(self.ERROR_HEXA_LANE_NAME)

        if not self.hexa_post_code:
            raise ValidationError(self.ERROR_HEXA_POST_CODE)

        if not self.hexa_commune:
            raise ValidationError(self.ERROR_HEXA_COMMUNE)

    #  This used to be the `clean` method for the global model validation
    #  when using forms.
    #  However, building forms with ModelForm objects and a *subset* of
    #  the model fields is really troublesome when using a global validator.
    #  (forms are calling model.clean() at every validation).
    #  This method is triggered manually.
    def clean_model(self):
        """
        Global model validation. Used to be the `clean` method.
        """
        # see partial validation methods above
        self._clean_job_seeker_details()
        self._clean_job_seeker_hexa_address()

    def update_hexa_address(self):
        """
        This method tries to fill the HEXA address fields based the current address of the job seeker (`User` model).
        """
        result, error = compute_hexa_address(self.user)

        if error:
            raise ValidationError(error)

        # Fill matching fields
        self.hexa_lane_type = result.get("lane_type")
        self.hexa_lane_number = result.get("number")
        self.hexa_std_extension = result.get("std_extension", "")
        self.hexa_non_std_extension = result.get("non_std_extension")
        self.hexa_lane_name = result.get("lane")
        self.hexa_post_code = result.get("post_code")
        self.hexa_additional_address = result.get("additional_address")

        # Special field: Commune object contains both city name and INSEE code
        insee_code = result.get("insee_code")

        try:
            self.hexa_commune = Commune.objects.by_insee_code(insee_code)
        except Commune.DoesNotExist:
            raise ValidationError(f"Le code INSEE {insee_code} n'est pas référencé par l'ASP")

        self.save()

        return self

    def clear_hexa_address(self):
        """
        Wipe hexa address fields and updates the profile in DB.

        Use with caution:
            clearing HEXA addresses of a job seeker can block employee record update notifications transfer.
        """
        self.hexa_lane_type = ""
        self.hexa_lane_number = ""
        self.hexa_std_extension = ""
        self.hexa_non_std_extension = ""
        self.hexa_lane_name = ""
        self.hexa_additional_address = ""
        self.hexa_post_code = ""
        self.hexa_commune = None

        self.save()

    @property
    def age(self):
        if self.birthdate:
            return relativedelta(timezone.localdate(), self.birthdate).years
        return None

    @property
    def is_employed(self):
        return not self.unemployed_since

    @property
    def is_born_in_france(self):
        return self.birth_country_id and self.birth_country.group == Country.Group.FRANCE

    @property
    def has_ass_allocation(self):
        return bool(self.ass_allocation_since)

    @property
    def has_aah_allocation(self):
        return bool(self.aah_allocation_since)

    @property
    def has_are_allocation(self):
        return bool(self.are_allocation_since)

    @property
    def has_activity_bonus(self):
        return bool(self.activity_bonus_since)

    @property
    def has_social_allowance(self):
        return bool(self.has_rsa_allocation != RSAAllocation.NO or self.has_ass_allocation or self.has_aah_allocation)

    @property
    def hexa_address_filled(self):
        return bool(self.hexa_lane_name and self.hexa_lane_type and self.hexa_post_code and self.hexa_commune)

    @property
    def hexa_address_display(self):
        if self.hexa_address_filled:
            result = ""
            if self.hexa_lane_number:
                result += f"{self.hexa_lane_number} "
            if self.hexa_std_extension:
                result += f"{self.hexa_std_extension} "
            elif self.hexa_non_std_extension:
                result += f"{self.hexa_non_std_extension} "
            if self.hexa_lane_type:
                result += f"{self.get_hexa_lane_type_display()} "

            result += f"{self.hexa_lane_name} - {self.hexa_post_code} {self.hexa_commune.name}"
            return result

        return "Adresse HEXA incomplète"

    def is_considered_stalled(self):
        return self.is_stalled and not self.is_not_stalled_anymore

    def readonly_pii_fields(self):
        blocked_fields = set()
        for certification in self.identity_certifications.all():
            match certification.certifier:
                case IdentityCertificationAuthorities.API_PARTICULIER:
                    blocked_fields.update(api_particulier.USER_REQUIRED_FIELDS)
                    blocked_fields.update(api_particulier.JOBSEEKER_PROFILE_REQUIRED_FIELDS)

                    # These fields can be empty even after the certification, generating an error
                    # when the form is validated. Hence we allow the edition of this field.
                    if (
                        self.birth_country_id is None
                        or self.birth_country_id == Country.FRANCE_ID
                        and self.birth_place_id is None
                    ):
                        blocked_fields.discard("birth_country")
                        blocked_fields.discard("birth_place")

                    # Block edition of the pole emploi id if not empty
                    if self.pole_emploi_id:
                        blocked_fields.add("pole_emploi_id")
        return blocked_fields


class NirModificationRequest(models.Model):
    MIN_RATIONALE_LENGTH = 10
    MAX_RATIONALE_LENGTH = 2_000

    jobseeker_profile = models.ForeignKey(
        JobSeekerProfile,
        verbose_name="profil demandeur d'emploi",
        related_name="+",
        on_delete=models.CASCADE,
    )
    nir = models.CharField(
        verbose_name="nouveau NIR",
        max_length=15,
        validators=[validate_nir],
        db_index=True,
    )
    requested_by = models.ForeignKey(
        User,
        verbose_name="auteur de la demande",
        related_name="+",
        on_delete=models.RESTRICT,
    )
    rationale = models.TextField(
        verbose_name="contexte de la demande",
        default="",
        blank=True,
        validators=[MaxLengthValidator(MAX_RATIONALE_LENGTH)],
    )
    created_at = models.DateTimeField("créée le", auto_now_add=True)
    processed_at = models.DateTimeField(verbose_name="traitée le", null=True)

    class Meta:
        verbose_name = "demande de régularisation NIR"
        verbose_name_plural = "demandes de régularisation NIR"

    def __str__(self):
        return f"Demande de régularisation NIR pour l’usager #{self.jobseeker_profile.pk}"

    def email_nir_modification_request_notification(self):
        to = [settings.ITOU_EMAIL_CONTACT]
        url = get_absolute_url(reverse("admin:users_nirmodificationrequest_change", args=[self.pk]))
        context = {"pk": self.pk, "request_url": url}
        subject = "users/emails/nir_modification_request_subject.txt"
        body = "users/emails/nir_modification_request_body.md"
        return get_email_message(to, context, subject, body)


class IdentityCertificationManager(models.Manager):
    def upsert_certifications(self, certifications):
        IdentityCertification.objects.bulk_create(
            certifications,
            update_conflicts=True,
            update_fields=["certified_at"],
            unique_fields=["certifier", "jobseeker_profile"],
        )


class IdentityCertification(models.Model):
    jobseeker_profile = models.ForeignKey(
        JobSeekerProfile,
        related_name="identity_certifications",
        on_delete=models.CASCADE,
    )
    certifier = models.CharField(
        max_length=32,
        choices=IdentityCertificationAuthorities,
        verbose_name="certificateur",
    )
    certified_at = models.DateTimeField(
        default=timezone.now,
        verbose_name="date de certification",
    )

    objects = IdentityCertificationManager()

    class Meta:
        constraints = [
            models.UniqueConstraint("jobseeker_profile", "certifier", name="uniq_jobseeker_profile_certifier"),
        ]


class JobSeekerAssignmentManager(models.Manager):
    def upsert_assignment(
        self, job_seeker, professional, organization, last_action_kind, assigned_to_unknown_advisor=False
    ):
        assert job_seeker is not None and job_seeker.is_job_seeker
        assert professional is not None
        if not professional.is_professional:
            # This should not happen but we don't want to block everything
            logger.error("We should not try to add a JobSeekerAssignment on user=%s", professional.pk)
            return

        # The provided organization can be a prescriber organization, a company, or None.
        prescriber_organization = organization if isinstance(organization, PrescriberOrganization) else None
        company = organization if isinstance(organization, Company) else None

        assignment = JobSeekerAssignment(
            job_seeker=job_seeker,
            professional=professional,
            prescriber_organization=prescriber_organization,
            company=company,
            last_action_kind=last_action_kind,
            last_action_at=timezone.now(),
            assigned_to_unknown_advisor=assigned_to_unknown_advisor,
            ended_at=None,
        )
        JobSeekerAssignment.objects.bulk_create(
            [assignment],
            update_conflicts=True,
            update_fields=["updated_at", "last_action_kind", "last_action_at", "assigned_to_unknown_advisor"],
            unique_fields=["job_seeker", "professional", "prescriber_organization", "company", "ended_at"],
        )

    def assigned_to(self, professional, organization, from_all_coworkers=False, archived=None):
        filters = [Q(professional=professional, prescriber_organization__isnull=True, company__isnull=True)]
        if organization:
            prescriber_organization = organization if isinstance(organization, PrescriberOrganization) else None
            company = organization if isinstance(organization, Company) else None
            if from_all_coworkers:
                filters.append(Q(prescriber_organization=prescriber_organization, company=company))
            else:
                filters.append(
                    Q(professional=professional, prescriber_organization=prescriber_organization, company=company)
                )

        qs = JobSeekerAssignment.objects.filter(or_queries(filters))

        match archived:
            case True:
                if from_all_coworkers:
                    # We only want assignments from job seekers who are no longer followed
                    # by anyone in the organization.
                    qs = qs.filter(~Exists(qs.filter(job_seeker=OuterRef("job_seeker")).filter(ended_at=None)))
                else:
                    qs = qs.exclude(ended_at=None)
            case False:
                qs = qs.filter(ended_at=None)
        return qs

    def get_authorized_prescriber_assignments(self, job_seeker_ids):
        """The assignment of the authorized prescriber to notify about each job seeker, by job seeker pk."""
        # Ended assignments included: the last authorized prescriber may have closed the follow-up.
        return (
            self.filter(
                # The default manager only keeps active members, whose user is active too.
                Exists(
                    PrescriberMembership.objects.filter(
                        user=OuterRef("professional"), organization=OuterRef("prescriber_organization")
                    )
                ),
                job_seeker__in=job_seeker_ids,
                prescriber_organization__authorization_status=PrescriberAuthorizationStatus.VALIDATED,
            )
            .select_related("professional", "prescriber_organization")
            .order_by("job_seeker_id", "-last_action_at")
            .distinct("job_seeker_id")
            .in_bulk(field_name="job_seeker_id")
        )


class JobSeekerAssignment(models.Model):
    """
    An assignment of a job seeker to a professional, with or without organization or company.
    """

    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)
    job_seeker = models.ForeignKey(
        User,
        verbose_name="usager",
        on_delete=models.CASCADE,
        related_name="job_seeker_assignments",
        limit_choices_to={"kind": UserKind.JOB_SEEKER},
    )
    professional = models.ForeignKey(
        User,
        verbose_name="accompagnateur",
        on_delete=models.RESTRICT,
        related_name="professional_assignments",
    )
    prescriber_organization = models.ForeignKey(
        PrescriberOrganization,
        verbose_name="organisation prescriptrice",
        null=True,
        on_delete=models.SET_NULL,
        related_name="organization_assignments",
    )
    company = models.ForeignKey(
        Company,
        verbose_name="entreprise",
        null=True,
        on_delete=models.SET_NULL,
        related_name="company_assignments",
    )
    last_action_kind = models.CharField(
        verbose_name="dernière action effectuée",
        choices=ActionKind.choices,
        default=ActionKind.CREATE,
    )
    last_action_at = models.DateTimeField(verbose_name="date de la dernière action", default=timezone.now)
    assigned_to_unknown_advisor = models.BooleanField(
        verbose_name="accompagnateur désigné inconnu",
        default=False,
    )

    reason = models.TextField(blank=True, verbose_name="motif d'accompagnement")
    ended_at = models.DateTimeField(verbose_name="date de fin d'accompagnement", null=True, blank=True)
    end_reason = models.CharField(
        verbose_name="motif de fin",
        null=True,
        blank=True,
        choices=AssignmentEndReason.choices,
    )

    objects = JobSeekerAssignmentManager()

    class Meta:
        verbose_name = "affectation usager"
        verbose_name_plural = "affectations usagers"
        ordering = ["-updated_at"]
        constraints = [
            # NB: the clean way would be to add condition=Q(ended_at=None) instead of
            # putting ended_at in fields, but this is not compatible with the bulk_create
            # used in upsert_assignments.
            # FIXME: Change the condition when https://code.djangoproject.com/ticket/34277 is available
            models.UniqueConstraint(
                name="unique_%(class)s_assignment_per_jobseeker",
                fields=["job_seeker", "professional", "prescriber_organization", "company", "ended_at"],
                nulls_distinct=False,
                violation_error_message=(
                    "Une affectation existe déjà entre l’usager, le prescripteur "
                    "et l'organisation prescriptrice ou l'entreprise."
                ),
            ),
            models.CheckConstraint(
                name="prescriber_organization_or_company_per_%(class)s",
                condition=~models.Q(company__isnull=False, prescriber_organization__isnull=False),
                violation_error_message=(
                    "Une affectation ne peut pas comporter une organisation prescriptrice et une entreprise."
                ),
            ),
            models.CheckConstraint(
                name="prescriber_organization_or_company_not_null_if_unknown_advisor",
                condition=~models.Q(
                    assigned_to_unknown_advisor=True, company__isnull=True, prescriber_organization__isnull=True
                ),
                violation_error_message=(
                    "Une affectation doit comporter une organisation prescriptrice ou une entreprise "
                    "si elle est liée à un accompagnateur non référencé sur le service."
                ),
            ),
            models.CheckConstraint(
                name="assignment_end_coherence",
                violation_error_message="Incohérence du champ motif de fin",
                condition=(
                    models.Q(ended_at=None, end_reason=None)
                    | models.Q(ended_at__isnull=False, end_reason__isnull=False)
                ),
            ),
        ]

    def __str__(self):
        return (
            f"Affectation de JobSeeker pk={self.job_seeker_id} à "
            f"professional={self.professional_id}, prescriber_organization={self.prescriber_organization_id}, "
            f"company={self.company_id}"
        )

    @property
    def organization(self):
        return self.company or self.prescriber_organization

    @property
    def advisor(self):
        if self.assigned_to_unknown_advisor:
            return None
        return self.professional

    @cached_property
    def is_still_member(self):
        # This property can be overridden in a query set by setting it directly (assignment.is_still_member = bool)
        if self.company:
            return CompanyMembership.objects.filter(
                user=self.professional,
                company=self.company,
            ).exists()
        if self.prescriber_organization:
            return PrescriberMembership.objects.filter(
                user=self.professional,
                organization=self.prescriber_organization,
            ).exists()
        return False

    @property
    def display_mode(self):
        if self.assigned_to_unknown_advisor:
            return JobSeekerAssignmentDisplayMode.UNKNOWN_ADVISOR
        if self.professional.is_active:
            if self.organization:
                if self.is_still_member:
                    return JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_AND_MEMBERSHIP
                return JobSeekerAssignmentDisplayMode.ACTIVE_WITH_ORG_NO_MEMBERSHIP
            return JobSeekerAssignmentDisplayMode.ACTIVE_NO_ORG
        if self.organization:
            return JobSeekerAssignmentDisplayMode.INACTIVE_WITH_ORG
        return JobSeekerAssignmentDisplayMode.INACTIVE_NO_ORG

    @property
    def is_active(self):
        return self.ended_at is None


class BarriersStatement(models.Model):
    """
    The peripheral barriers a professional identified for a job seeker, at a given moment of their journey.

    A history: each statement adds a row and the latest one prevails. An empty `barriers` means that the
    professional identified none; a skipped question leaves no row at all.
    """

    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    job_seeker = models.ForeignKey(
        User,
        verbose_name="usager",
        on_delete=models.CASCADE,
        related_name="barriers_statements",
        limit_choices_to={"kind": UserKind.JOB_SEEKER},
    )
    barriers = ArrayField(
        verbose_name="freins périphériques",
        base_field=models.CharField(choices=ProSupportReportBarrier.choices),
        blank=True,
    )
    # Cumulative: a barrier suggested once (then kept or unticked by the professional) is not pre-checked again.
    suggested_barriers = ArrayField(
        verbose_name="freins déjà proposés",
        base_field=models.CharField(choices=ProSupportReportBarrier.choices),
        blank=True,
        default=list,
        help_text="Freins déjà présélectionnés d’après la situation ou les critères d’éligibilité de l’usager.",
    )
    source = models.CharField(verbose_name="origine", choices=BarriersStatementSource.choices)
    author = models.ForeignKey(
        User,
        verbose_name="auteur",
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    author_prescriber_organization = models.ForeignKey(
        PrescriberOrganization,
        verbose_name="organisation prescriptrice de l’auteur",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    author_company = models.ForeignKey(
        Company,
        verbose_name="entreprise de l’auteur",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        verbose_name = "déclaration de freins périphériques"
        verbose_name_plural = "déclarations de freins périphériques"
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                name="barriers_statement_prescriber_organization_or_company",
                condition=~models.Q(author_company__isnull=False, author_prescriber_organization__isnull=False),
                violation_error_message=(
                    "Une déclaration de freins ne peut pas comporter une organisation prescriptrice et une entreprise."
                ),
            ),
        ]

    def __str__(self):
        return f"{self.job_seeker} – {self.created_at:%d/%m/%Y}"

    def get_barriers_display(self):
        return [ProSupportReportBarrier(barrier).label for barrier in self.barriers]
