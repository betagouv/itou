import datetime

from django import forms
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Exists, OuterRef, Q, Subquery, TextChoices, Value
from django.forms import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django_select2.forms import Select2MultipleWidget, Select2Widget

from itou.approvals.constants import APPROVAL_ENDING_SOON_DAYS
from itou.approvals.models import Approval
from itou.asp import models as asp_models
from itou.asp.forms import BirthPlaceWithoutBirthdateModelForm
from itou.common_apps.address.forms import JobSeekerAddressForm
from itou.common_apps.nir.forms import JobSeekerNIRUpdateMixin
from itou.companies.constants import IAE_CONTRACT_ENDING_SOON_DAYS
from itou.companies.enums import (
    ProSupportReportAutonomy,
    ProSupportReportBarrier,
    ProSupportReportOrientation,
    ProSupportReportRecipientSource,
    ProSupportReportSolution,
)
from itou.companies.models import ProSupportReport
from itou.emails.utils import redact_email_address, validate_email_address
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.prescribers.models import PrescriberOrganization
from itou.users.enums import AssignmentEndReason, LackOfPoleEmploiId, UserKind
from itou.users.forms import JobSeekerProfileFieldsMixin, JobSeekerProfileModelForm
from itou.users.models import (
    JobSeekerAssignment,
    JobSeekerProfile,
    JobSeekerProfileQuerySet,
    NirModificationRequest,
    User,
)
from itou.utils import constants as global_constants
from itou.utils.brand import product_name
from itou.utils.perms.utils import can_view_personal_information
from itou.utils.templatetags.str_filters import mask_unless
from itou.utils.validators import validate_nir
from itou.utils.widgets import DuetDatePickerWidget, RadioSelectWithHelpTexts


class AssignmentsChoices(TextChoices):
    ACTIVE = "", "Usagers accompagnés"
    ARCHIVED = "archived", "Usagers archivés"
    ALL = "all", "Tous les usagers"


class FilterForm(forms.Form):
    job_seeker = forms.ChoiceField(
        required=False,
        label="Nom de l’usager",
        widget=Select2Widget(
            attrs={
                "data-placeholder": "Nom de l’usager",
            }
        ),
    )

    # IAE-specific fields are only created for IAE actors
    eligibility_validated = None
    eligibility_pending = None
    approval_active = None
    approval_expired = None
    no_approval = None

    is_stalled = forms.BooleanField(label="N’afficher que les usagers sans solution", required=False)

    organization_members = forms.MultipleChoiceField(
        label="Nom de la personne", required=False, widget=Select2MultipleWidget
    )

    # Fields only for authorized prescribers and IAE employers, set in __init__
    approval_ending_soon = None
    contract_ending_soon = None
    end_of_journey = None

    assignments = forms.ChoiceField(
        label="Statut des accompagnements",
        choices=AssignmentsChoices.choices,
        widget=RadioSelectWithHelpTexts,
        required=False,
    )

    def __init__(self, job_seeker_qs, data, *args, request, from_all_coworkers, **kwargs):
        super().__init__(data, *args, **kwargs)
        self.professional = request.user
        self.organization = request.current_organization
        self.from_all_coworkers = from_all_coworkers
        self.fields["job_seeker"].choices = self._get_choices_for_job_seeker(job_seeker_qs, request)
        if request.current_organization:
            self.fields["organization_members"].choices = self._get_choices_for_organization_members(
                job_seeker_qs, request.current_organization
            )
        if request.from_iae_actor:
            self.fields["eligibility_validated"] = forms.BooleanField(label="Valide", required=False)
            self.fields["eligibility_pending"] = forms.BooleanField(label="À valider", required=False)
            self.fields["approval_active"] = forms.BooleanField(label="Valide", required=False)
            self.fields["approval_expired"] = forms.BooleanField(label="Expiré", required=False)
            self.fields["no_approval"] = forms.BooleanField(label="Aucun", required=False)
        # A SIAE only looks at its own contracts; a prescriber keeps the job seeker global view (company=None).
        self.company = (
            request.current_organization
            if request.from_employer and request.current_organization.is_subject_to_iae_rules
            else None
        )
        if request.from_authorized_prescriber or self.company:
            self.fields["approval_ending_soon"] = forms.BooleanField(
                label="PASS IAE bientôt expiré",
                required=False,
                help_text=f"Dans les {APPROVAL_ENDING_SOON_DAYS} prochains jours",
            )
            self.fields["contract_ending_soon"] = forms.BooleanField(
                label="Contrat IAE bientôt terminé",
                required=False,
                help_text=f"Dans les {IAE_CONTRACT_ENDING_SOON_DAYS} prochains jours",
            )
            # Reached from links only, it has no checkbox.
            self.fields["end_of_journey"] = forms.BooleanField(required=False, widget=forms.HiddenInput)

        if from_all_coworkers:
            self.fields["assignments"].widget.help_texts = {
                AssignmentsChoices.ARCHIVED: "Votre structure n'accompagne plus cet usager."
            }
        else:
            self.fields["assignments"].widget.help_texts = {
                AssignmentsChoices.ARCHIVED: "Vous n'accompagnez plus cet usager."
            }

    def _get_choices_for_job_seeker(self, job_seeker_qs, request):
        return [
            (
                job_seeker.pk,
                mask_unless(
                    job_seeker.get_inverted_full_name(), predicate=can_view_personal_information(request, job_seeker)
                ),
            )
            for job_seeker in job_seeker_qs.order_by("last_name", "first_name")
            if job_seeker.get_inverted_full_name()
        ]

    def _get_choices_for_organization_members(self, job_seeker_qs, request_organization):
        """
        Get members of the current user's organization, present or past,
        that created or applied for a job seeker.
        """
        professionals_ids = job_seeker_qs.values_list("job_seeker_assignments__professional", flat=True)
        past_and_present_members = request_organization.members.filter(pk__in=professionals_ids)

        users = [
            (user.id, user_full_name) for user in past_and_present_members if (user_full_name := user.get_full_name())
        ]
        return sorted(users, key=lambda user: user[1])

    def get_filters_counter(self):
        return sum(bool(self.cleaned_data.get(field.name)) for field in self)

    def filter(self, queryset):
        filters = []

        if job_seeker_id := self.cleaned_data.get("job_seeker"):
            filters.append(Q(pk=job_seeker_id))

        # Eligibility status (all checkboxes checked = all cases, so do not filter out results)
        if self.cleaned_data.get("eligibility_validated") and not self.cleaned_data.get("eligibility_pending"):
            queryset = queryset.eligibility_validated()
        elif self.cleaned_data.get("eligibility_pending") and not self.cleaned_data.get("eligibility_validated"):
            queryset = queryset.eligibility_pending()

        today = timezone.localdate()

        # There are 2 filters using the user approval :
        # - The  status
        # - The upcoming approval end

        # Approval status (all checkboxes checked = all cases, so do not filter out results).
        approval_status_filters = [
            self.cleaned_data.get(key) for key in ("approval_active", "approval_expired", "no_approval")
        ]
        use_approval_status = any(approval_status_filters) and not all(approval_status_filters)

        # The "end of IAE journey" filters exist only for authorized prescribers and IAE employers.
        approval_ending_soon = self.cleaned_data.get("approval_ending_soon")

        if use_approval_status or approval_ending_soon:
            queryset = queryset.annotate(
                last_approval_end_at=Subquery(
                    Approval.objects.filter(user=OuterRef("pk")).order_by("-end_at").values("end_at")[:1]
                )
            )

        if use_approval_status:
            approval_status_filter = Q()
            if self.cleaned_data.get("approval_active"):
                approval_status_filter |= Q(last_approval_end_at__gte=today)
            if self.cleaned_data.get("approval_expired"):
                approval_status_filter |= Q(last_approval_end_at__lt=today)
            if self.cleaned_data.get("no_approval"):
                approval_status_filter |= Q(last_approval_end_at__isnull=True)
            filters.append(approval_status_filter)

        # Upcoming end of IAE journey (authorized prescribers only): the two conditions are combined
        # with AND when both are checked. approval ending soon is reliable; IAE contract end dates come
        # from ASP data that is partial and delayed by a few days.
        contract_ending_soon = self.cleaned_data.get("contract_ending_soon")
        if approval_ending_soon or contract_ending_soon:
            end_of_journey_filter = Q()
            if approval_ending_soon:
                approval_window = (today, today + datetime.timedelta(days=APPROVAL_ENDING_SOON_DAYS))
                end_of_journey_filter &= Q(last_approval_end_at__range=approval_window)
            if contract_ending_soon:
                queryset = queryset.has_contract_ending_soon(siae=self.company)
            filters.append(end_of_journey_filter)

        if self.cleaned_data.get("end_of_journey"):
            queryset = queryset.at_end_of_journey(siae=self.company)

        if self.cleaned_data.get("is_stalled"):
            queryset = queryset.filter(
                JobSeekerProfileQuerySet.is_considered_stalled_condition(True, "jobseeker_profile__")
            )

        # Assignments (active, archived or all)
        ARCHIVED_ASSIGNMENTS = {
            AssignmentsChoices.ACTIVE: False,
            AssignmentsChoices.ARCHIVED: True,
        }
        assignments_filter = self.cleaned_data.get("assignments", AssignmentsChoices.ACTIVE)
        assigned_to_kwargs = {
            "professional": self.professional,
            "organization": self.organization,
            "from_all_coworkers": self.from_all_coworkers,
            "archived": ARCHIVED_ASSIGNMENTS.get(assignments_filter),
        }
        assignments = JobSeekerAssignment.objects.assigned_to(**assigned_to_kwargs)
        queryset = queryset.filter(pk__in=assignments.values_list("job_seeker_id", flat=True)).annotate(
            advisors=ArrayAgg(
                "job_seeker_assignments__professional",
                distinct=True,
            ),
            archived=(
                Value(True)
                if assignments_filter == AssignmentsChoices.ARCHIVED
                else ~Exists(assignments.filter(job_seeker=OuterRef("pk")).filter(ended_at=None))
            ),
        )

        # Organization members
        if organization_members := self.cleaned_data.get("organization_members"):
            organization_members_filter = Q()
            for user in organization_members:
                organization_members_filter |= Q(advisors__contains=[user])
            filters.append(organization_members_filter)

        return queryset.filter(*filters)


class CheckJobSeekerNirForm(forms.Form):
    nir = forms.CharField(
        label="Numéro de sécurité sociale",
        max_length=21,  # 15 + 6 white spaces
        required=True,
        strip=True,
        validators=[validate_nir],
        help_text="Numéro à 15 chiffres. Les numéros d'identification d'attente sont acceptés.",
        widget=forms.TextInput(
            attrs={
                "placeholder": "2 69 05 49 588 157 80",
            }
        ),
    )

    def __init__(self, *args, job_seeker=None, **kwargs):
        self.job_seeker = job_seeker
        super().__init__(*args, **kwargs)
        if self.job_seeker:
            self.fields["nir"].label = "Votre numéro de sécurité sociale"
        else:
            self.fields["nir"].label = "Numéro de sécurité sociale de l’usager"

    def clean_nir(self):
        nir = self.cleaned_data["nir"].upper()
        nir = nir.replace(" ", "")
        existing_account = User.objects.filter(jobseeker_profile__nir=nir).first()

        # Job application sent by autonomous job seeker.
        if self.job_seeker:
            if existing_account:
                error_message = (
                    "Ce numéro de sécurité sociale est déjà utilisé par un autre compte. Merci de vous "
                    "reconnecter avec l'adresse e-mail <b>{}</b>. "
                    "Si vous ne vous souvenez plus de votre mot de passe, vous pourrez "
                    "cliquer sur « mot de passe oublié ». "
                    'En cas de souci, vous pouvez <a href="{}" rel="noopener" '
                    'target="_blank" aria-label="Ouverture dans un nouvel onglet">nous contacter</a>.'
                )
                raise forms.ValidationError(
                    format_html(
                        error_message,
                        redact_email_address(existing_account.email),
                        global_constants.ITOU_HELP_CENTER_URL,
                    )
                )
        else:
            # For the moment, consider NIR to be unique among users.
            self.job_seeker = existing_account
        return nir

    def clean(self):
        super().clean()
        if self.job_seeker and self.job_seeker.kind != UserKind.JOB_SEEKER:
            error_message = (
                "Vous ne pouvez postuler pour cet utilisateur car ce numéro de sécurité sociale "
                "n'est pas associé à un compte usager."
            )
            raise forms.ValidationError(error_message)

    def get_job_seeker(self):
        return self.job_seeker


class JobSeekerExistsForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = None

    email = forms.EmailField(
        label="Adresse e-mail personnelle de l’usager",
        help_text="Par exemple : julie@example.com",
        widget=forms.EmailInput(attrs={"autocomplete": "off"}),
    )

    def clean_email(self):
        email = self.cleaned_data["email"]
        if email.endswith(global_constants.POLE_EMPLOI_EMAIL_SUFFIX):
            raise ValidationError("Vous ne pouvez pas utiliser un e-mail Pôle emploi pour un usager.")
        if email.endswith(global_constants.FRANCE_TRAVAIL_EMAIL_SUFFIX):
            raise ValidationError("Vous ne pouvez pas utiliser un e-mail France Travail pour un usager.")
        validate_email_address(email)
        self.user = User.objects.filter(email__iexact=email).first()
        if self.user:
            if not self.user.is_active:
                error = "Vous ne pouvez pas postuler pour cet utilisateur car son compte a été désactivé."
                raise forms.ValidationError(error)
            if not self.user.is_job_seeker:
                error = (
                    "Vous ne pouvez pas postuler pour cet utilisateur car "
                    "cet e-mail est déjà rattaché à un prescripteur ou à un employeur."
                )
                raise forms.ValidationError(error)
        return email

    def get_user(self):
        return self.user


class CreateOrUpdateJobSeekerStep1Form(JobSeekerNIRUpdateMixin, JobSeekerProfileModelForm):
    PROFILE_FIELDS = ["nationality", "birth_country", "birthdate", "birth_place", "nir", "lack_of_nir_reason"]

    class Meta(JobSeekerProfileModelForm.Meta):
        pass

    def clean(self):
        super().clean()
        JobSeekerProfile.clean_nir_title_birthdate_fields(self.cleaned_data)


class CreateOrUpdateJobSeekerStep2Form(JobSeekerAddressForm, forms.ModelForm):
    class Meta(JobSeekerAddressForm.Meta):
        fields = JobSeekerAddressForm.Meta.fields + ["phone"]
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}


class CreateJobSeekerForOrientationStep1Form(JobSeekerProfileModelForm):
    PROFILE_FIELDS = ["birthdate"]
    REQUIRED_FIELDS = ["first_name", "last_name", "birthdate"]

    class Meta(JobSeekerProfileModelForm.Meta):
        fields = ["first_name", "last_name"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["birth_place"]
        del self.fields["birth_country"]


class CreateJobSeekerForOrientationStep2Form(
    JobSeekerProfileFieldsMixin, JobSeekerAddressForm, BirthPlaceWithoutBirthdateModelForm
):
    PROFILE_FIELDS = ["birth_place", "birth_country", "pole_emploi_id"]
    require_birth_country = False

    class Meta:
        model = User
        fields = ["title", "phone", *JobSeekerAddressForm.Meta.fields]
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["address_for_autocomplete"].required = False


class CreateOrUpdateJobSeekerStep3Form(forms.ModelForm):
    # A set of transient checkboxes used to collapse optional blocks
    pole_emploi = forms.BooleanField(required=False, label="Inscrit à France Travail")
    unemployed = forms.BooleanField(required=False, label="Sans emploi")
    rsa_allocation = forms.BooleanField(required=False, label="Bénéficiaire du RSA")
    ass_allocation = forms.BooleanField(required=False, label="Bénéficiaire de l'ASS")
    aah_allocation = forms.BooleanField(required=False, label="Bénéficiaire de l'AAH")

    pole_emploi_id_forgotten = forms.BooleanField(required=False, label="Identifiant France Travail oublié")

    # This field is a subset of the possible choices of `has_rsa_allocation` model field
    has_rsa_allocation = forms.ChoiceField(
        required=False,
        label="Majoration du RSA",
        choices=asp_models.RSAAllocation.choices[1:],
    )

    class Meta:
        model = JobSeekerProfile
        fields = [
            "education_level",
            "resourceless",
            "pole_emploi_id",
            "pole_emploi_since",
            "unemployed_since",
            "rqth_employee",
            "oeth_employee",
            "has_rsa_allocation",
            "rsa_allocation_since",
            "ass_allocation_since",
            "aah_allocation_since",
            "ase_exit",
            "isolated_parent",
            "housing_issue",
            "refugee",
            "detention_exit_or_ppsmj",
            "low_level_in_french",
            "mobility_issue",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["education_level"].required = True
        self.fields["education_level"].label = "Niveau de formation"

        if self.instance:
            # if an instance is provided, make sure the initial values for non-model fields are consistent
            for field in [
                "pole_emploi",
                "unemployed",
                "rsa_allocation",
                "ass_allocation",
                "aah_allocation",
            ]:
                if field not in self.initial:
                    self.initial[field] = bool(getattr(self.instance, f"{field}_since"))

    def clean(self):
        super().clean()

        # Handle the 'since' fields, which is most of them.
        collapsible_errors = {
            "pole_emploi": "La durée d'inscription à France Travail est obligatoire",
            "unemployed": "La période sans emploi est obligatoire",
            "rsa_allocation": "La durée d'allocation du RSA est obligatoire",
            "ass_allocation": "La durée d'allocation de l'ASS est obligatoire",
            "aah_allocation": "La durée d'allocation de l'AAH est obligatoire",
        }

        for collapsible_field, error_message in collapsible_errors.items():
            inner_field_name = collapsible_field + "_since"
            if self.cleaned_data[collapsible_field]:
                if not self.cleaned_data[inner_field_name]:
                    self.add_error(inner_field_name, forms.ValidationError(error_message))
            else:
                # Reset "inner" model fields, if non-model field unchecked
                self.cleaned_data[inner_field_name] = ""

        # Handle Pole Emploi extra fields
        if self.cleaned_data["pole_emploi"]:
            if self.cleaned_data["pole_emploi_id_forgotten"]:
                self.cleaned_data["lack_of_pole_emploi_id_reason"] = LackOfPoleEmploiId.REASON_FORGOTTEN
                self.cleaned_data["pole_emploi_id"] = ""
            elif self.cleaned_data.get("pole_emploi_id"):
                self.cleaned_data["lack_of_pole_emploi_id_reason"] = ""
            elif not self.cleaned_data.get("pole_emploi_id") and not self.has_error("pole_emploi_id"):
                # The 'pole_emploi_id' field is missing when its validation fails,
                # also don't stack a 'missing field' error if an error already exists ('wrong format' in this case)
                self.add_error(
                    "pole_emploi_id",
                    forms.ValidationError("L'identifiant France Travail est obligatoire"),
                )
        else:
            self.cleaned_data["pole_emploi_id_forgotten"] = ""
            self.cleaned_data["pole_emploi_id"] = ""
            self.cleaned_data["lack_of_pole_emploi_id_reason"] = LackOfPoleEmploiId.REASON_NOT_REGISTERED

        # Handle RSA extra fields
        if self.cleaned_data["rsa_allocation"]:
            if not self.cleaned_data["has_rsa_allocation"]:
                self.add_error(
                    "has_rsa_allocation",
                    forms.ValidationError("La majoration RSA est obligatoire"),
                )
        else:
            self.cleaned_data["has_rsa_allocation"] = asp_models.RSAAllocation.NO


class CheckJobSeekerInfoForm(JobSeekerProfileFieldsMixin, forms.ModelForm):
    PROFILE_FIELDS = ["birthdate", "pole_emploi_id", "lack_of_pole_emploi_id_reason"]

    class Meta:
        model = User
        fields = [
            "phone",
        ]
        help_texts = {
            "birthdate": "Au format JJ/MM/AAAA, par exemple 20/12/1978.",
        }
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Don't display fields if already set
        if self.instance.jobseeker_profile.birthdate:
            del self.fields["birthdate"]
        else:
            self.fields["birthdate"].required = True
            self.fields["birthdate"].widget = DuetDatePickerWidget(
                {
                    "min": DuetDatePickerWidget.min_birthdate(),
                    "max": DuetDatePickerWidget.max_birthdate(),
                }
            )
        if self.instance.jobseeker_profile.pole_emploi_id:
            del self.fields["pole_emploi_id"]
            del self.fields["lack_of_pole_emploi_id_reason"]

        if self.instance.phone:
            del self.fields["phone"]

    def clean(self):
        super().clean()
        if "pole_emploi_id" in self.cleaned_data:
            JobSeekerProfile.clean_pole_emploi_fields(self.cleaned_data)
        if "birthdate" in self.cleaned_data:
            JobSeekerProfile.clean_nir_title_birthdate_fields(
                self.cleaned_data | {"nir": self.instance.jobseeker_profile.nir}, remind_nir_in_error=True
            )


class SwitchStalledStatusForm(forms.ModelForm):
    is_not_stalled_anymore = forms.BooleanField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = JobSeekerProfile
        fields = ["is_not_stalled_anymore"]


class NirModificationRequestForm(forms.ModelForm):
    nir = forms.CharField(
        label="Nouveau numéro de sécurité sociale",
        max_length=21,  # 15 + 6 white spaces
        required=True,
        strip=True,
        validators=[validate_nir],
        help_text="Par exemple : 2 69 05 49 588 157 80",
    )

    rationale = forms.CharField(
        label="Donnez-nous quelques explications sur la demande de modification",
        required=True,
        min_length=NirModificationRequest.MIN_RATIONALE_LENGTH,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 4}),
        error_messages={
            "min_length": (
                f"Veuillez fournir des détails (au moins {NirModificationRequest.MIN_RATIONALE_LENGTH} caractères)."
            ),
        },
    )

    class Meta:
        model = NirModificationRequest
        fields = ["nir", "rationale"]

    def __init__(self, *args, job_seeker, requested_by, **kwargs):
        self.job_seeker = job_seeker
        self.requested_by = requested_by
        super().__init__(*args, **kwargs)
        if requested_by == job_seeker:
            self.fields["nir"].label = "Votre nouveau numéro de sécurité sociale"

    def clean_nir(self):
        nir = self.cleaned_data["nir"].replace(" ", "")
        previous_nir = self.job_seeker.jobseeker_profile.nir
        if nir == previous_nir:
            error = forms.ValidationError("Le nouveau numéro de sécurité sociale est identique au précédent.")
            self.add_error("nir", error)
        return nir

    def clean(self):
        super().clean()
        ongoing_requests = NirModificationRequest.objects.filter(
            jobseeker_profile=self.job_seeker.jobseeker_profile, processed_at__isnull=True
        )
        if ongoing_requests.exists():
            message = (
                "Une demande est déjà en cours de traitement"
                f"{' pour cet usager' if self.job_seeker != self.requested_by else ''}."
            )
            error = forms.ValidationError(message)
            self.add_error(None, error)

    def save(self, *args, **kwargs):
        nir_modification_request = super().save(commit=False)
        nir_modification_request.jobseeker_profile = self.job_seeker.jobseeker_profile
        nir_modification_request.requested_by = self.requested_by
        nir_modification_request.save()
        return nir_modification_request


class JobSeekerAssignmentForm(forms.ModelForm):
    ONGOING_CHOICES = (("True", "En cours"), ("False", "Terminé"))
    reason = forms.CharField(
        required=False,
        label="Motif de l'accompagnement",
        help_text="Raison de l’accompagnement et/ou actions menées avec l’usager.",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    class Meta:
        model = JobSeekerAssignment
        fields = ["reason"]

    def __init__(self, active_assignment_exists, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.instance.assigned_to_unknown_advisor:
            self.fields["is_ongoing"] = forms.ChoiceField(
                label="Accompagnement",
                required=False,
                initial=self.instance.ended_at is None,
                disabled=active_assignment_exists,
                widget=forms.RadioSelect,
                choices=self.ONGOING_CHOICES,
            )

    def save(self, commit=False):
        assignment = super().save(commit)
        # We need to change the ownership of the assignment in case it was previously assigned to an unknown advisor.
        assignment.assigned_to_unknown_advisor = False
        if self.fields.get("is_ongoing"):
            if self.instance.ended_at is None and self.cleaned_data["is_ongoing"] == "False":
                assignment.ended_at = timezone.now()
                assignment.end_reason = AssignmentEndReason.MANUAL
            elif self.instance.ended_at and self.cleaned_data["is_ongoing"] == "True":
                assignment.ended_at = None
                assignment.end_reason = None
        assignment.save()


class ProSupportReportForm(forms.ModelForm):
    barriers = forms.MultipleChoiceField(
        label="Le salarié a-t-il des freins périphériques identifiés ?",
        help_text="Ne cochez rien si aucun frein n’a été identifié.",
        choices=ProSupportReportBarrier.choices,
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    autonomy = forms.TypedChoiceField(
        label="Ce salarié est-il autonome dans ses démarches de recherche d’emploi ?",
        choices=[(autonomy.value, f"{autonomy.value} : {autonomy.label}") for autonomy in ProSupportReportAutonomy],
        coerce=int,
        widget=forms.RadioSelect,
    )
    has_solution = forms.ChoiceField(
        label="Une solution est-elle déjà prévue pour le salarié après la fin de son contrat ?",
        help_text=(
            "Il s’agit de la suite du parcours une fois le contrat terminé : emploi, formation, renouvellement… "
            "Répondez « Non » si rien n’est encore prévu."
        ),
        choices=(("True", "Oui, une solution est prévue"), ("False", "Non, rien n’est prévu à ce jour")),
        widget=forms.RadioSelect,
    )
    solution = forms.ChoiceField(
        label="Quelle solution est envisagée ?",
        choices=ProSupportReportSolution.choices,
        required=False,
        widget=forms.RadioSelect,
    )
    orientation = forms.ChoiceField(
        label="Quelle orientation serait la plus adaptée ?",
        choices=ProSupportReportOrientation.choices,
        required=False,
        widget=forms.RadioSelect,
    )
    prescriber_email = forms.EmailField(
        label="Adresse e-mail du prescripteur habilité",
        required=False,
    )
    # Only when the authorized prescriber is a member of several authorized organizations.
    prescriber_organization = None
    # Only when no authorized prescriber is suggested.
    no_known_prescriber = None
    # The suggested recipient the employer saw, nothing is sent if it changed since.
    # Hidden, so that its error is only displayed in the recipient block, not among the form errors.
    displayed_recipient = forms.ModelChoiceField(
        queryset=JobSeekerAssignment.objects.none(), required=False, widget=forms.HiddenInput
    )

    class Meta:
        model = ProSupportReport
        fields = ["barriers", "other_barrier", "autonomy", "solution", "orientation"]
        labels = {
            "other_barrier": "Autres freins identifiés",
        }
        help_texts = {
            "other_barrier": (
                "Ces informations seront visibles par les autres accompagnateurs. "
                "N’inscrivez aucune information médicale ni confidentielle dans ce champ."
            ),
        }
        widgets = {
            "other_barrier": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, hx_get_url, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only the question matching the answer is displayed.
        self.fields["solution"].required = self.data.get("has_solution") == "True"
        self.fields["orientation"].required = self.data.get("has_solution") == "False"
        self.fields["has_solution"].widget.attrs.update(
            {
                "hx-trigger": "change",
                "hx-get": hx_get_url,
                "hx-target": "#pro-support-report-next-step",
                "hx-select": "#pro-support-report-next-step",
                "hx-indicator": "#pro-support-report-next-step",
                "hx-swap": "outerHTML",
            }
        )

        self.suggested_recipient = self.instance.get_job_seeker_prescriber_assignment_to_notify()
        # Its prescriber is named to the employer if it changed: only one of the job seeker can be posted.
        self.fields["displayed_recipient"].queryset = JobSeekerAssignment.objects.filter(
            job_seeker_id=self.instance.job_seeker_id
        )
        self.previous_recipient = None
        job_seeker_name = self.instance.job_seeker.get_full_name()
        email_help_text = f"Celle du prescripteur qui accompagne {job_seeker_name}."
        if self.suggested_recipient:
            email_help_text += f" {self.suggested_recipient.professional.get_full_name()} ne recevra pas le bilan."
        self.fields["prescriber_email"].help_text = email_help_text
        if self.suggested_recipient is None:
            self.fields["no_known_prescriber"] = forms.BooleanField(
                label=f"Je ne connais pas le prescripteur qui accompagne {job_seeker_name}",
                help_text="Le bilan sera enregistré sans être envoyé.",
                required=False,
            )
            # The email is put aside, not cleared: unchecking the box by mistake gives it back.
            self.fields["prescriber_email"].widget.attrs["data-emplois-elements-visibility-on-selection"] = "disabled"
            if self["no_known_prescriber"].value():
                self.fields["prescriber_email"].widget.attrs["disabled"] = True

        # The organizations are looked up again on each POST: an employer cannot open the report to another one.
        self.prescriber_from_email = None
        self.organizations_from_email = PrescriberOrganization.objects.none()
        if email := self.data.get("prescriber_email"):
            self.organizations_from_email = PrescriberOrganization.objects.authorized_for_member_email(email)
            if self.organizations_from_email:
                self.prescriber_from_email = User.objects.get(email=email)
            if len(self.organizations_from_email) > 1:
                self.fields["prescriber_organization"] = forms.ModelChoiceField(
                    label=f"Organisation de {self.prescriber_from_email.get_full_name()} qui recevra le bilan",
                    queryset=self.organizations_from_email,
                )

    def clean(self):
        super().clean()
        if self.cleaned_data.get("has_solution") == "True":
            self.cleaned_data["orientation"] = ""
        else:
            self.cleaned_data["solution"] = ""

        if self.cleaned_data.get("no_known_prescriber"):
            # The box prevails: without JavaScript, the email field is not disabled when it is checked.
            self.cleaned_data["prescriber_email"] = ""
        prescriber = organization = None
        if self.cleaned_data.get("prescriber_email"):
            if self.prescriber_from_email is None:
                self.add_error(
                    "prescriber_email",
                    format_html(
                        "Cet utilisateur n’est pas inscrit en tant que prescripteur habilité sur {}, "
                        'vous pouvez <a href="{}" class="has-external-link" rel="noopener" target="_blank" '
                        'aria-label="Rechercher des prescripteurs (ouverture dans un nouvel onglet)">retrouver ici'
                        "</a> des prescripteurs habilités autour de chez vous.",
                        product_name(),
                        reverse("search:prescribers_home"),
                    ),
                )
            else:
                prescriber = self.prescriber_from_email
                if len(self.organizations_from_email) == 1:
                    [organization] = self.organizations_from_email
                else:
                    organization = self.cleaned_data.get("prescriber_organization")
        elif (displayed_recipient := self.cleaned_data.get("displayed_recipient")) != self.suggested_recipient:
            # Named to the employer: the error removes it from cleaned_data.
            self.previous_recipient = displayed_recipient
            self.add_error("displayed_recipient", "Le prescripteur à prévenir a changé entre-temps.")
        elif self.suggested_recipient:
            prescriber = self.suggested_recipient.professional
            organization = self.suggested_recipient.prescriber_organization
        elif not self.cleaned_data.get("no_known_prescriber"):
            self.add_error(
                "no_known_prescriber", "Indiquez l’adresse e-mail d’un prescripteur habilité ou cochez cette case."
            )

        if prescriber is None:
            source = ""
        elif self.suggested_recipient is None:
            source = ProSupportReportRecipientSource.ADDED
        elif (prescriber, organization) == (
            self.suggested_recipient.professional,
            self.suggested_recipient.prescriber_organization,
        ):
            source = ProSupportReportRecipientSource.SUGGESTED
        else:
            source = ProSupportReportRecipientSource.CHOSEN
        self.cleaned_data |= {"prescriber": prescriber, "organization": organization, "source": source}


class ProSupportReportIntroductionForm(forms.ModelForm):
    save_phone = forms.BooleanField(label="Enregistrer ce numéro dans mon profil", required=False, initial=True)

    class Meta:
        model = User
        fields = ["phone"]
        labels = {"phone": "Téléphone professionnel"}
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}


class ProSupportReportForwardForm(forms.Form):
    coworker = forms.ModelChoiceField(
        label="Nom de la personne",
        queryset=User.objects.none(),
        help_text="Seuls les membres de votre organisation apparaissent dans la liste.",
        widget=Select2Widget(
            attrs={
                "data-placeholder": "Nom de la personne",
                "data-dropdown-parent": "#pro-support-report-forward-modal",
            }
        ),
    )
    to_organization = None
    to_coworker = None

    def __init__(self, report, prescriber, organization, *args, **kwargs):
        super().__init__(*args, **kwargs)
        coworkers = organization.active_members.exclude(pk=prescriber.pk).order_by("last_name", "first_name")
        self.fields["coworker"].queryset = coworkers
        # The coworkers who follow the job seeker come first: the report most likely goes to one of them.
        advisor_ids = set(
            JobSeekerAssignment.objects.assigned_to(prescriber, organization, from_all_coworkers=True, archived=False)
            .filter(job_seeker_id=report.job_seeker_id)
            .values_list("professional_id", flat=True)
        )
        advisors, others = [], []
        for coworker in coworkers:
            (advisors if coworker.pk in advisor_ids else others).append((coworker.pk, coworker.get_full_name()))
        if advisors:
            groups = [
                (f"Accompagne déjà {report.job_seeker.get_full_name()}", advisors),
                (f"Autres membres de {organization.display_name}", others),
            ]
            self.fields["coworker"].choices = [("", ""), *((label, group) for label, group in groups if group)]
        else:
            self.fields["coworker"].choices = [("", ""), *others]
        self.fields["coworker"].error_messages["required"] = (
            f"Choisissez la personne qui accompagne {report.job_seeker.get_full_name()}."
        )
        if organization.kind == PrescriberOrganizationKind.FT and organization.email:
            self.fields["to_organization"] = forms.BooleanField(
                label=f"La boîte e-mail de l’agence {organization.display_name}, {organization.email}",
                required=False,
            )
            self.fields["to_coworker"] = forms.BooleanField(
                label=f"Un collègue de {organization.display_name}", required=False
            )
            self.fields["coworker"].required = False

    def clean(self):
        super().clean()
        if "to_organization" in self.fields:
            if not self.cleaned_data.get("to_coworker"):
                # Hidden once the box is unchecked: the coworker chosen before is ignored.
                self.cleaned_data["coworker"] = None
                if not self.cleaned_data.get("to_organization"):
                    self.add_error(None, "Choisissez à qui transmettre le bilan.")
            elif self.cleaned_data.get("coworker") is None and not self.has_error("coworker"):
                self.add_error("coworker", self.fields["coworker"].error_messages["required"])
