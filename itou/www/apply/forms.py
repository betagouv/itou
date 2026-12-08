import datetime
import enum
import logging
import uuid
from functools import wraps
from operator import itemgetter

from dateutil.relativedelta import relativedelta
from django import forms
from django.db.models import Exists, OuterRef, Q, TextChoices
from django.db.models.fields import BLANK_CHOICE_DASH
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.html import format_html
from django_select2.forms import Select2MultipleWidget

from itou.approvals.models import Approval
from itou.common_apps.address.departments import DEPARTMENTS
from itou.common_apps.nir.forms import JobSeekerNIRUpdateMixin
from itou.companies.enums import CompanyKind, ContractType, JobDescriptionSource
from itou.companies.models import Company, CompanyMembership, JobDescription
from itou.eligibility.enums import AuthorKind
from itou.eligibility.models import AdministrativeCriteria
from itou.eligibility.models.iae import EligibilityDiagnosis
from itou.files.forms import ItouFileField
from itou.job_applications import enums as job_applications_enums
from itou.job_applications.models import JobApplication, JobApplicationComment, PriorAction
from itou.jobs.models import Appellation
from itou.prescribers.models import PrescriberMembership, PrescriberOrganization
from itou.users.enums import UserKind
from itou.users.forms import JobSeekerProfileFieldsMixin, PoleEmploiFieldsMixin
from itou.users.models import JobSeekerProfile, User
from itou.utils import constants as global_constants
from itou.utils.choices import get_choices_label
from itou.utils.perms.utils import can_view_personal_information
from itou.utils.templatetags.str_filters import mask_unless, pluralizefr
from itou.utils.types import InclusiveDateRange
from itou.utils.widgets import (
    DuetDatePickerWidget,
    RemoteAutocompleteSelect2MultipleWidget,
    RemoteAutocompleteSelect2Widget,
)
from itou.www.companies_views.forms import JobAppellationAndLocationMixin


logger = logging.getLogger(__name__)


class ApplicationJobsForm(forms.ModelForm):
    class Meta:
        model = JobApplication
        fields = ["selected_jobs"]
        widgets = {
            "selected_jobs": forms.CheckboxSelectMultiple,
        }

    def __init__(self, company, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["selected_jobs"].queryset = (
            company.job_description_through.active().with_annotation_is_unpopular().prefetch_related("appellation")
        )

        if company.is_open_to_spontaneous_applications:
            self.fields["spontaneous_application"] = forms.BooleanField(
                required=False,
                label="Candidature spontanée",
            )

            if not self.initial.get("selected_jobs"):
                self.initial["spontaneous_application"] = True

    def clean(self):
        super().clean()

        if not self.cleaned_data.get("selected_jobs") and not self.cleaned_data.get("spontaneous_application"):
            raise forms.ValidationError("Sélectionner au moins une option.")
        if self.cleaned_data.get("selected_jobs") and self.cleaned_data.get("spontaneous_application"):
            raise forms.ValidationError(
                f"Vous ne pouvez pas sélectionner des métiers et '{self.fields['spontaneous_application'].label}'."
            )

    @property
    def available_jobs(self):
        return self.fields.get("spontaneous_application") or self.fields["selected_jobs"].choices


def get_advisor_choice_field(user, job_seeker_name, queryset):
    field = forms.ModelChoiceField(
        label=f"Accompagnateur de {job_seeker_name} au sein de votre structure",
        help_text="Sélectionnez le professionnel qui accompagne l’usager",
        queryset=queryset,
        empty_label="Non référencé sur le service",
        initial=user,
        required=False,
    )
    choices = [(u.pk, u.get_inverted_full_name()) for u in queryset] + [("", field.empty_label)]
    field.choices = choices
    return field


class SubmitJobApplicationForm(forms.Form):
    """
    Submit a job application to a company.
    """

    resume = ItouFileField(
        label="Curriculum Vitae (CV)",
        required=False,
        content_type="application/pdf",
        max_upload_size=5 * global_constants.MB,
    )

    def __init__(
        self, company, user, auto_prescription_process, job_seeker_name, current_organization, *args, **kwargs
    ):
        self.company = company
        super().__init__(*args, **kwargs)
        self.fields.update(forms.fields_for_model(JobApplication, fields=["message"]))
        message = self.fields["message"]
        message.required = not auto_prescription_process
        message.widget.attrs["placeholder"] = ""
        if user.is_job_seeker:
            message.label = "Message à l’employeur"
            help_text = "Message obligatoire à destination de l’employeur et non modifiable après l’envoi."
        elif auto_prescription_process:
            message.label = "Message d’information"
            help_text = "Ce message ne sera plus modifiable après l’envoi et une copie sera transmise à l’usager."
        else:
            message.label = "Message à l’employeur (avec copie transmise à l’usager)"
            help_text = "Message obligatoire et non modifiable après l’envoi."
        message.help_text = help_text

        if user.is_professional:
            qs = User.objects.order_by("last_name", "first_name", "pk")
            if isinstance(current_organization, PrescriberOrganization):
                qs = qs.filter(
                    Exists(PrescriberMembership.objects.filter(user=OuterRef("pk"), organization=current_organization))
                )
            else:
                qs = qs.filter(
                    Exists(CompanyMembership.objects.filter(user=OuterRef("pk"), company=current_organization))
                )

            self.fields["advisor"] = get_advisor_choice_field(user, job_seeker_name, qs)


class TransferJobApplicationForm(SubmitJobApplicationForm):
    keep_original_resume = forms.NullBooleanField(
        widget=forms.RadioSelect(
            choices=(
                (True, "Oui, conserver le CV de la candidature d’origine."),
                (False, "Non. Ne pas conserver le CV de la candidature d’origine. Je peux joindre un nouveau CV."),
            )
        ),
        required=False,
    )

    def __init__(self, company, user, auto_prescription_process, *args, original_job_application, **kwargs):
        super().__init__(company, user, auto_prescription_process, *args, **kwargs)
        self.original_job_application = original_job_application
        if self.original_job_application.resume_id:
            self.fields["resume"].label = "Joindre un nouveau Curriculum Vitae (CV)"

    def clean_keep_original_resume(self):
        value = self.cleaned_data.get("keep_original_resume")
        if self.original_job_application.resume_id and value is None:
            raise forms.ValidationError("Ce champ est obligatoire.")
        return value

    def clean(self):
        super().clean()
        if self.cleaned_data.get("keep_original_resume") and self.cleaned_data.get("resume"):
            # Don't load the file since we won't keep it
            del self.cleaned_data["resume"]


def _get_orienter_and_prescriber_nb(job_applications):
    orienters = set()
    prescribers = set()
    for job_application in job_applications:
        if job_application.sender_kind == job_applications_enums.SenderKind.PRESCRIBER:
            if job_application.is_sent_by_authorized_prescriber:
                prescribers.add(job_application.sender_id)
            else:
                orienters.add(job_application.sender_id)
    return len(orienters), len(prescribers)


class JobApplicationRefusalReasonForm(forms.Form):
    refusal_reason_shared_with_job_seeker = forms.BooleanField(required=False)

    def __init__(self, job_applications, *args, **kwargs):
        super().__init__(*args, **kwargs)
        companies = set(job_application.to_company for job_application in job_applications)
        assert len(companies) == 1, f"Cannot handle batch of applications from different companies: {companies}"
        company = list(companies)[0]

        job_seeker_nb = len(set(job_application.job_seeker_id for job_application in job_applications))
        self.fields[
            "refusal_reason_shared_with_job_seeker"
        ].label = f"J’accepte d’envoyer le motif de refus {pluralizefr(job_seeker_nb, 'à l’usager,aux usagers')}"

        orienter_nb, prescriber_nb = _get_orienter_and_prescriber_nb(job_applications)
        if orienter_nb and not prescriber_nb:
            label = f"Choisir le motif de refus envoyé {pluralizefr(orienter_nb, 'à l’orienteur,aux orienteurs')}"
        elif prescriber_nb and not orienter_nb:
            label = (
                f"Choisir le motif de refus envoyé {pluralizefr(prescriber_nb, 'au prescripteur,aux prescripteurs')}"
            )
        elif prescriber_nb and orienter_nb:
            label = "Choisir le motif de refus envoyé aux prescripteurs/orienteurs"
        else:
            label = "Choisir le motif de refus"

        self.fields["refusal_reason"] = forms.ChoiceField(
            label=label,
            widget=forms.RadioSelect,
            choices=job_applications_enums.RefusalReason.displayed_choices(kind=company.kind),
        )


class JobApplicationRefusalJobSeekerAnswerForm(forms.Form):
    job_seeker_answer = forms.CharField(
        label="Commentaire envoyé à l’usager",
        widget=forms.Textarea(),
        strip=True,
    )

    def __init__(self, job_applications, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if len(set(job_application.job_seeker_id for job_application in job_applications)) > 1:
            self.fields["job_seeker_answer"].label = "Commentaire envoyé aux usagers"


class JobApplicationRefusalPrescriberAnswerForm(forms.Form):
    prescriber_answer = forms.CharField(
        widget=forms.Textarea(),
        strip=True,
    )

    def __init__(self, job_applications, *args, **kwargs):
        super().__init__(*args, **kwargs)
        orienter_nb, prescriber_nb = _get_orienter_and_prescriber_nb(job_applications)
        jobseeker_nb = len(set(job_application.job_seeker_id for job_application in job_applications))
        if orienter_nb and not prescriber_nb:
            label = f"Commentaire envoyé {pluralizefr(orienter_nb, 'à l’orienteur,aux orienteurs')}"
        elif prescriber_nb and not orienter_nb:
            label = f"Commentaire envoyé {pluralizefr(prescriber_nb, 'au prescripteur,aux prescripteurs')}"
        else:
            label = "Commentaire envoyé aux orienteurs/prescripteurs"
        label += f" (n’est pas communiqué {pluralizefr(jobseeker_nb, 'à l’usager,aux usagers')})"

        self.fields["prescriber_answer"].label = label


class AddToPoolForm(forms.Form):
    answer = forms.CharField(
        label="Commentaire envoyé à l’usager",
        widget=forms.Textarea(),
        help_text="Une copie sera envoyée au prescripteur ou à l’orienteur s’il y en a un.",
        strip=True,
        required=False,
    )


class AnswerForm(forms.Form):
    """
    Allow a company to add an answer message when postponing.
    """

    answer = forms.CharField(
        label="Réponse",
        widget=forms.Textarea(),
        help_text="Votre réponse sera visible par l’usager et le prescripteur",
        strip=True,
    )


class HiringStartAtErrorCode(enum.Enum):
    START_IN_FAR_FUTURE = enum.auto()
    AFTER_EMPLOYER_DIAGNOSIS_VALIDITY = enum.auto()
    OUTSIDE_APPROVAL_BOUNDS = enum.auto()

    def error_html(self, max_date: datetime.date, job_application_id: uuid.UUID | None):
        context = {"max_date_str": max_date.strftime("%d/%m/%Y")}
        match self:
            case self.START_IN_FAR_FUTURE:
                message = (
                    "Il n'est pas possible de faire commencer un contrat aussi loin dans le futur. "
                    "Indiquez une date plus proche (avant le {max_date_str})."
                )
            case self.AFTER_EMPLOYER_DIAGNOSIS_VALIDITY:
                if job_application_id:
                    postpone_suggestion = format_html(
                        '<br>Veuillez <a href="{}">mettre cette candidature en attente</a> pour la traiter '
                        "plus tard ou modifier la date de début de contrat.",
                        reverse("apply:postpone", kwargs={"job_application_id": job_application_id}),
                    )
                else:
                    postpone_suggestion = ""
                context["postpone_suggestion"] = postpone_suggestion
                message = """\
                    <p>
                        Il n’est pas possible de valider une embauche si la date de début de contrat est
                        prévue dans plus de 92 jours (après le {max_date_str}).{postpone_suggestion}
                    </p>"""
            case self.OUTSIDE_APPROVAL_BOUNDS:
                message = """\
                    <p>
                        La date de début de contrat prévue n’est pas couverte par la période de validité du
                        PASS IAE, par conséquent l’embauche n’est pas possible. Si la situation de l’usager le
                        nécessite vous pouvez faire appel à un prescripteur habilité afin qu’il valide
                        l’éligibilité de l’usager.
                        <br>
                        La validation de l’éligibilité doit être réalisée au plus tôt le lendemain de la date de
                        fin de validité du PASS IAE ({max_date_str}).
                    </p>"""
        return format_html(message, **context)

    def explanation(self, max_date: datetime.date):
        context = {"max_date_str": max_date.strftime("%d/%m/%Y")}
        match self:
            case self.START_IN_FAR_FUTURE:
                message = "Cette date doit être comprise dans les 6 prochains mois (avant le {max_date_str})."
            case self.AFTER_EMPLOYER_DIAGNOSIS_VALIDITY:
                message = (
                    "En l’absence d’un PASS IAE valide ou d’un diagnostic de prescripteur habilité, "
                    "un diagnostic employeur est nécessaire. Ce type de diagnostic ayant une durée de "
                    f"validité de {EligibilityDiagnosis.EMPLOYER_DIAGNOSIS_VALIDITY_TIMEDELTA.days} jours, "
                    "la date doit donc être inférieure au {max_date_str}."
                )
            case self.OUTSIDE_APPROVAL_BOUNDS:
                message = (
                    "L’usager disposant d’un PASS IAE en court de validité se terminant le {max_date_str}, "
                    "la date doit être comprise dans cette période et être inférieure au {max_date_str}."
                )
        return format_html(message, **context)


class AcceptForm(JobAppellationAndLocationMixin, forms.ModelForm):
    """
    Allow a company to accept a job application.
    If company is a GEIQ, add specific fields (contract type, number of hours per week)
    """

    SIAE_OPTIONAL_FIELDS = (
        "hired_job",
        "location",
        "appellation",
    )

    GEIQ_REQUIRED_FIELDS = (
        "contract_type",
        "contract_type_details",
        "nb_hours_per_week",
        "qualification_type",
        "qualification_level",
        "planned_training_hours",
        "inverted_vae_contract",
        "hired_job",
    )

    OTHER_HIRED_JOB = "other"

    # Choices are dynamically set on HTMX reload
    qualification_level = forms.ChoiceField(choices=[], label="Niveau de qualification")

    # Can't use a `ModelChoiceField`: choices are constrained (can't add custom value)
    hired_job = forms.ChoiceField(label="Poste retenu")

    class Meta:
        model = JobApplication
        fields = [
            "location",
            "contract_type",
            "contract_type_details",
            "nb_hours_per_week",
            "hiring_start_at",
            "qualification_level",
            "qualification_type",
            "planned_training_hours",
            "hiring_end_at",
            "answer",
            "inverted_vae_contract",
        ]
        help_texts = {
            "hiring_start_at": (
                "Au format JJ/MM/AAAA, par exemple {}.".format(timezone.localdate().strftime("%d/%m/%Y"))
            ),
            "hiring_end_at": "Au format JJ/MM/AAAA, par exemple {}.".format(
                (timezone.localdate() + datetime.timedelta(days=Approval.DEFAULT_APPROVAL_DAYS)).strftime("%d/%m/%Y")
            ),
            "contract_type_details": (
                "Si vous avez choisi un autre type de contrat, merci de bien vouloir fournir plus de précisions"
            ),
        }

    def __init__(
        self, *args, company, job_seeker, iae_eligibility_diagnosis, current_user=None, initial=None, **kwargs
    ):
        super().__init__(*args, initial=initial, **kwargs)
        self.company = company
        self.is_geiq = company.kind == CompanyKind.GEIQ
        self.job_seeker = job_seeker
        self.iae_eligibility_diagnosis = iae_eligibility_diagnosis
        attrs_min = {}
        self._today = timezone.localdate()  # Make sure the form stays consistent around midnight
        self.max_hiring_start_at_error_code, self.max_hiring_start_at = self.get_max_hiring_start_at_constraint()
        self.max_hiring_start_at_explanation = self.max_hiring_start_at_error_code.explanation(
            self.max_hiring_start_at
        )
        if not self.is_geiq:
            attrs_min["min"] = self._today.isoformat()
        attrs_max = {
            "max": self.max_hiring_start_at.isoformat(),
        }
        self.fields["hiring_start_at"].required = True
        self.fields["hiring_start_at"].widget = DuetDatePickerWidget(attrs=attrs_min | attrs_max)
        self.fields["hiring_end_at"].widget = DuetDatePickerWidget(attrs=attrs_min)
        # Job applications can be accepted twice if they have been cancelled.
        # They also can be accepted after a refusal.
        # That's why some fields are already filled in with obsolete data.
        # Erase them now to start from new.
        for field in ["answer", "hiring_start_at", "hiring_end_at", "contract_type", "contract_type_details"]:
            if initial is None or field not in initial:
                self.initial[field] = ""
        if initial is None or "nb_hours_per_week" not in initial:
            self.initial["nb_hours_per_week"] = None
        post_data = kwargs.get("data")

        # Remove or make GEIQ specific fields mandatory
        for geiq_field_name in self.GEIQ_REQUIRED_FIELDS:
            if self.is_geiq:
                # Contract type details are dynamic and not required all the time
                self.fields[geiq_field_name].required = geiq_field_name not in (
                    "contract_type_details",
                    "inverted_vae_contract",
                )
            else:
                if geiq_field_name not in self.SIAE_OPTIONAL_FIELDS:
                    self.fields.pop(geiq_field_name)

        if self.is_geiq:
            # Change default size (too large)
            self.fields["contract_type_details"].widget.attrs.update({"rows": 2})
            if initial is None or "planned_training_hours" not in initial:
                self.initial["planned_training_hours"] = 0
            # Dynamic selection of qualification level
            self.fields["qualification_type"].widget.attrs.update(
                {
                    "hx-trigger": "change",
                    "hx-post": reverse(
                        "apply:reload_qualification_fields",
                        kwargs={"company_pk": company.pk, "job_seeker_public_id": job_seeker.public_id},
                    ),
                    "hx-swap": "outerHTML",
                    "hx-select": "#geiq_qualification_fields_block",
                    "hx-target": "#geiq_qualification_fields_block",
                },
            )
            # Set dynamically in a custom form field,
            # otherwise choices values are overridden at every HTMX reload
            self.fields["qualification_level"].choices = (
                BLANK_CHOICE_DASH + job_applications_enums.QualificationLevel.choices
            )
            if (
                post_data
                and post_data.get("qualification_type") == job_applications_enums.QualificationType.STATE_DIPLOMA
            ):
                # Remove irrelevant option
                idx = 1 + job_applications_enums.QualificationLevel.values.index(
                    job_applications_enums.QualificationLevel.NOT_RELEVANT
                )
                self.fields["qualification_level"].choices.pop(idx)
                # Needed to trigger the property.setter
                self.fields["qualification_level"].choices = self.fields["qualification_level"].choices

            self.fields["inverted_vae_contract"].widget = forms.CheckboxInput()
            self.fields["inverted_vae_contract"].disabled = not (
                post_data and post_data.get("contract_type") == ContractType.PROFESSIONAL_TRAINING
            )
            self.fields["contract_type"].widget.attrs.update(
                {
                    "hx-trigger": "change",
                    "hx-post": reverse(
                        "apply:reload_contract_type_and_options",
                        kwargs={"company_pk": company.pk, "job_seeker_public_id": job_seeker.public_id},
                    ),
                    "hx-swap": "outerHTML",
                    "hx-select": "#geiq_contract_type_and_options_block",
                    "hx-target": "#geiq_contract_type_and_options_block",
                },
            )
        elif company.is_subject_to_iae_rules:
            self.fields[
                "hiring_end_at"
            ].help_text += " <b>Ne pas renseigner cette date dans le cadre d’un CDI Inclusion.</b>"

        # `hired_job` can't be used from model directly because of constrained choices
        # we must use a "simple" ChoiceField and update the value on cleaning
        self.fields["hired_job"].required = self.is_geiq

        def sorted_jobs_for_display(jobs):
            return sorted(
                [
                    (job_description.pk, f"{job_description.display_name} - {job_description.display_location}")
                    for job_description in jobs
                ],
                key=itemgetter(1),
            )

        choices = [("", "Sélectionnez un poste")]
        if (
            jobs := company.job_description_through.all()
            .select_related("appellation", "location")
            .order_by("custom_name", "is_active")
        ):
            if active_jobs := sorted_jobs_for_display(job for job in jobs if job.is_active):
                choices.append(("Postes ouverts au recrutement", active_jobs))
            if inactive_jobs := sorted_jobs_for_display(job for job in jobs if not job.is_active):
                choices.append(("Postes fermés au recrutement", inactive_jobs))
        choices.append(
            (
                "Métiers non présents dans ma structure",
                [(self.OTHER_HIRED_JOB, "Ajouter un poste lié à un nouveau métier")],
            )
        )
        self.fields["hired_job"].choices = choices
        self.fields["hired_job"].widget.attrs.update(
            {
                "hx-post": reverse(
                    "apply:reload_job_description_fields",
                    kwargs={"company_pk": company.pk, "job_seeker_public_id": job_seeker.public_id},
                ),
                "hx-swap": "outerHTML",
                "hx-select": "#job_description_fields_block",
                "hx-target": "#job_description_fields_block",
            }
        )

        self.fields["appellation"].label = "Préciser le nom du poste (code ROME)"
        self.fields["location"].label = "Localisation du poste"

        qs = User.objects.filter(pk__in=company.memberships.values_list("user", flat=True)).order_by(
            "last_name", "first_name", "pk"
        )
        self.fields["advisor"] = get_advisor_choice_field(current_user, job_seeker.get_inverted_full_name(), qs)

    def get_max_hiring_start_at_constraint(self):
        constraints = [(HiringStartAtErrorCode.START_IN_FAR_FUTURE, self._today + relativedelta(months=6))]

        if self.company.is_subject_to_iae_rules:
            if self.job_seeker.has_valid_approval:
                constraints.append(
                    (HiringStartAtErrorCode.OUTSIDE_APPROVAL_BOUNDS, self.job_seeker.latest_approval.end_at)
                )
            elif (
                self.iae_eligibility_diagnosis is None
                or self.iae_eligibility_diagnosis.author_kind == AuthorKind.EMPLOYER
            ):
                constraints.append(
                    (
                        HiringStartAtErrorCode.AFTER_EMPLOYER_DIAGNOSIS_VALIDITY,
                        self._today + EligibilityDiagnosis.EMPLOYER_DIAGNOSIS_VALIDITY_TIMEDELTA,
                    )
                )
        return min(constraints, key=itemgetter(1))

    def clean_hiring_start_at(self):
        hiring_start_at = self.cleaned_data["hiring_start_at"]

        # Hiring in the past is *temporarily* possible for GEIQ
        if hiring_start_at < self._today and not self.is_geiq:
            self.add_error("hiring_start_at", forms.ValidationError(JobApplication.ERROR_START_IN_PAST))
        elif hiring_start_at > self.max_hiring_start_at:
            self.add_error(
                "hiring_start_at",
                forms.ValidationError(
                    message=self.max_hiring_start_at_error_code.error_html(
                        max_date=self.max_hiring_start_at,
                        job_application_id=self.instance.pk if not self.instance._state.adding else None,
                    ),
                    code=self.max_hiring_start_at_error_code,
                ),
            )
        return hiring_start_at if not self.has_error("hiring_start_at") else None

    def has_error_on_date(self):
        return self.has_error("hiring_start_at") or self.has_error("hiring_end_at")

    def clean(self):
        super().clean()
        hiring_start_at = self.cleaned_data.get("hiring_start_at")
        hiring_end_at = self.cleaned_data.get("hiring_end_at")

        if hiring_end_at and hiring_start_at and hiring_end_at < hiring_start_at:
            raise forms.ValidationError(JobApplication.ERROR_END_IS_BEFORE_START)

        if self.is_geiq:
            # This validation is enforced by database constraints,
            # but we are nice enough to display a warning message to the user
            # (constraints violation message are generic)
            contract_type = self.cleaned_data.get("contract_type")
            contract_type_details = self.cleaned_data.get("contract_type_details")

            if contract_type == ContractType.OTHER and not contract_type_details:
                self.add_error("contract_type_details", "Les précisions sont nécessaires pour ce type de contrat")

            if contract_type == ContractType.PROFESSIONAL_TRAINING:
                self.cleaned_data["inverted_vae_contract"] = bool(self.cleaned_data.get("inverted_vae_contract"))

        location = self.cleaned_data.get("location")
        appellation = self.cleaned_data.get("appellation")

        if self.cleaned_data.get("hired_job") == self.OTHER_HIRED_JOB:
            if not appellation:
                self.add_error("appellation", forms.ValidationError("Un poste doit être saisi en cas de création"))
            elif not location:
                # location becomes mandatory in this case only:
                self.add_error(
                    "location",
                    forms.ValidationError("La localisation du poste est obligatoire en cas de création"),
                )

    def save(self, commit):
        # We might create a JobDescription here even with atomic==False
        # so we need to wrap the call to save in a atomic transaction
        instance = super().save(commit)
        location = self.cleaned_data.get("location")
        appellation = self.cleaned_data.get("appellation")

        if self.cleaned_data.get("hired_job") == self.OTHER_HIRED_JOB:
            # Check that the new job application is not a duplicate from the list
            if existing_job_description := JobDescription.objects.filter(
                company=self.company, location=location, appellation=appellation
            ).first():
                # Found one matching: reuse it and don't create a new one
                self.instance.hired_job = existing_job_description
            else:
                # If no job description in the list is matching, eventually create a new one:
                # - inactive
                # - marked as autogenerated
                # - associated to current job application
                new_job_description = JobDescription(
                    company=self.company,
                    appellation=appellation,
                    location=location,
                    is_active=False,
                    description="La structure n’a pas encore renseigné cette rubrique",
                    creation_source=JobDescriptionSource.HIRING,
                )
                new_job_description.save()
                instance.hired_job = new_job_description
        else:
            # A job description has been selected is the list: link it to current hiring
            instance.hired_job_id = self.cleaned_data.get("hired_job")

        instance.advisor = self.cleaned_data.get("advisor")

        return instance

    def get_display_for_choices(self):
        # Used to provide a nice representation of selected choices in the confirmation page
        displays = {}
        if not self.is_valid():
            return displays
        hired_job = self.cleaned_data.get("hired_job")
        if hired_job != self.OTHER_HIRED_JOB:
            displays["hired_job"] = get_choices_label(self.fields["hired_job"].choices, hired_job)
        if self.is_geiq:
            for field in ["contract_type", "qualification_type", "qualification_level"]:
                displays[field] = get_choices_label(self.fields[field].choices, self.cleaned_data[field])
        return displays


class PriorActionForm(forms.ModelForm):
    """
    Allows to add a new prior action or edit one
    """

    class Meta:
        model = PriorAction
        fields = [
            "action",
        ]

    def __init__(self, *args, action_only=False, **kwargs):
        super().__init__(*args, **kwargs)

        # Change empty label from "---------" to our value
        self.fields["action"].choices = [
            (k, v if k else "Ajouter une action") for k, v in self.fields["action"].choices
        ]
        self.action_only = action_only
        if not self.action_only:
            self.fields["start_at"] = forms.DateField(
                label="Date de début",
                widget=DuetDatePickerWidget(),
            )
            self.fields["end_at"] = forms.DateField(
                label="Date de fin prévisionnelle",
                widget=DuetDatePickerWidget(),
            )
            if self.instance.pk:
                self.initial["start_at"] = self.instance.dates.lower
                self.initial["end_at"] = self.instance.dates.upper

    def clean(self):
        super().clean()
        if not self.action_only:
            start_at = self.cleaned_data.get("start_at")
            end_at = self.cleaned_data.get("end_at")

            if end_at and start_at and end_at < start_at:
                raise forms.ValidationError("La date de fin prévisionnelle doit être postérieure à la date de début.")

    def save(self, commit=True):
        if self.cleaned_data.get("start_at") and self.cleaned_data.get("end_at"):
            self.instance.dates = InclusiveDateRange(self.cleaned_data["start_at"], self.cleaned_data["end_at"])
        return super().save()


class EditHiringDateForm(forms.ModelForm):
    """
    Allows a company to change contract date (if current one is in the future)
    """

    class Meta:
        model = JobApplication
        fields = ["hiring_start_at", "hiring_end_at"]
        help_texts = {
            "hiring_start_at": (
                "Il n'est pas possible d'antidater un contrat. "
                "Indiquez une date dans le futur. "
                "Cette date peut-être repoussée de 30 jours au plus, "
                "et avant la fin du PASS IAE éventuellement émis pour cette candidature."
            ),
            "hiring_end_at": (
                "Cette date sert uniquement à des fins d'informations et est sans conséquence"
                " sur les déclarations à faire dans l'extranet 2.0 de l'ASP. "
                "<b>Ne pas compléter cette date dans le cadre d’un CDI Inclusion</b>"
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["hiring_start_at"].required = True
        for field in ["hiring_start_at", "hiring_end_at"]:
            self.fields[field].widget = DuetDatePickerWidget()

    def clean_hiring_start_at(self):
        hiring_start_at = self.cleaned_data["hiring_start_at"]

        if hiring_start_at < timezone.localdate():
            raise forms.ValidationError(JobApplication.ERROR_START_IN_PAST)

        if hiring_start_at > timezone.localdate() + relativedelta(days=JobApplication.MAX_CONTRACT_POSTPONE_IN_DAYS):
            raise forms.ValidationError(JobApplication.ERROR_POSTPONE_TOO_FAR)

        return hiring_start_at

    def clean(self):
        cleaned_data = super().clean()

        if self.errors:
            return cleaned_data

        hiring_start_at = self.cleaned_data["hiring_start_at"]
        hiring_end_at = self.cleaned_data["hiring_end_at"]

        if hiring_end_at and hiring_end_at < hiring_start_at:
            raise forms.ValidationError(JobApplication.ERROR_END_IS_BEFORE_START)

        # Check if hiring date is before end of a possible "old" approval
        approval = self.instance.approval

        if approval and not approval.can_postpone_start_date:
            if hiring_start_at >= approval.end_at:
                raise forms.ValidationError(JobApplication.ERROR_START_AFTER_APPROVAL_END)

        return cleaned_data


class JobSeekerPersonalDataForm(
    JobSeekerNIRUpdateMixin, PoleEmploiFieldsMixin, JobSeekerProfileFieldsMixin, forms.ModelForm
):
    PROFILE_FIELDS = [
        "birth_name",
        "pole_emploi_id",
        "lack_of_pole_emploi_id_reason",
        "nir",
        "lack_of_nir_reason",
    ]

    class Meta:
        model = User
        fields = ["last_name"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.jobseeker_profile.birth_name:
            del self.fields["last_name"]
            del self.fields["birth_name"]
        else:
            self.fields["birth_name"].required = True
            self.fields["last_name"].label = "Nom d’usage"
            self.fields[
                "last_name"
            ].help_text = "À renseigner si différent du nom de naissance (Exemple : nom marital)"

        if self.instance.jobseeker_profile.nir:
            del self.fields["nir"]
            del self.fields["lack_of_nir"]
            del self.fields["lack_of_nir_reason"]

        if (
            self.instance.jobseeker_profile.pole_emploi_id
            or self.instance.jobseeker_profile.lack_of_pole_emploi_id_reason
        ):
            del self.fields["pole_emploi_id"]
            del self.fields["lack_of_pole_emploi_id_reason"]


class BirthDateForm(forms.ModelForm):
    class Meta:
        model = JobSeekerProfile
        fields = ["birthdate"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        birthdate = self.fields["birthdate"]
        birthdate.required = True
        birthdate.widget = DuetDatePickerWidget(
            attrs={
                "min": DuetDatePickerWidget.min_birthdate(),
                "max": DuetDatePickerWidget.max_birthdate(),
            }
        )
        birthdate.help_text = "Au format JJ/MM/AAAA, par exemple 20/12/1978."


def get_field_label_from_instance_funcs(field_name, request):
    # Keep both dictionaries in sync:
    # the fields_display function must match the qs_annotation one (insensitive case)
    fields_display = {
        "job_seeker": lambda job_seeker: job_seeker.get_inverted_full_name(),
        "sender": lambda sender: sender.get_inverted_full_name(),
        "sender_company": lambda company: company.display_name,
        "sender_prescriber_organization": lambda org: org.display_name,
        "to_company": lambda company: company.display_name,
    }
    qs_infos = {
        "job_seeker": {
            "fields": (
                "job_seeker__first_name",
                "job_seeker__last_name",
            ),
            "lookup": "unaccent__istartswith",
        },
        "sender": {
            "fields": (
                "sender__first_name",
                "sender__last_name",
            ),
            "lookup": "unaccent__istartswith",
        },
        "sender_company": {
            "fields": ("sender_company_display_name",),
            "lookup": "unaccent__icontains",
        },
        "sender_prescriber_organization": {
            "fields": ("sender_prescriber_organization__name",),
            "lookup": "unaccent__icontains",
        },
        "to_company": {
            "fields": ("to_company_display_name",),
            "lookup": "unaccent__icontains",
        },
    }
    if request.from_employer:
        return fields_display[field_name], qs_infos[field_name]
    elif request.from_prescriber:
        if field_name == "job_seeker":

            def field_display(job_seeker):
                return mask_unless(
                    job_seeker.get_inverted_full_name(), predicate=can_view_personal_information(request, job_seeker)
                )

            return field_display, qs_infos[field_name]
        return fields_display[field_name], qs_infos[field_name]
    raise ValueError("Unsupported user kind")


class FilterJobApplicationsForm(forms.Form):
    """
    Allow users to filter job applications based on specific fields.
    """

    states = forms.MultipleChoiceField(
        required=False,
        choices=job_applications_enums.JobApplicationState,
        widget=forms.CheckboxSelectMultiple,
    )
    start_date = forms.DateField(
        label="À partir du",
        required=False,
        widget=DuetDatePickerWidget(),
    )
    end_date = forms.DateField(
        label="Jusqu'au",
        required=False,
        widget=DuetDatePickerWidget(),
    )

    def clean_start_date(self):
        """
        When a start_date does not include time values,
        consider that it means "the whole day".
        Therefore, start_date time should be 0 am.
        """
        start_date = self.cleaned_data.get("start_date")
        if start_date:
            start_date = datetime.datetime.combine(start_date, datetime.time())
            start_date = timezone.make_aware(start_date)
        return start_date

    def clean_end_date(self):
        """
        When an end_date does not include time values,
        consider that it means "the whole day".
        Therefore, end_date time should be 23.59 pm.
        """
        end_date = self.cleaned_data.get("end_date")
        if end_date:
            end_date = datetime.datetime.combine(end_date, datetime.time(hour=23, minute=59, second=59))
            end_date = timezone.make_aware(end_date)
        return end_date

    def filter(self, queryset):
        filters = []
        data = self.cleaned_data

        if states := data.get("states"):
            filters.append(Q(state__in=states))

        approval_key_to_filter = {
            # Simplification of CommonApprovalQuerySet.valid_lookup()
            # The date is not enough to know if an approval is valid or not
            "approval_active": Q(approval__end_at__gte=timezone.localdate(), has_suspended_approval=False),
            # This is NOT what we want but how things work currently:
            # if you check approval_active, the value of approval_suspended is ignored
            # Filter on the `has_suspended_approval` annotation, which is set in `with_list_related_data()`.
            "approval_suspended": Q(has_suspended_approval=True),
            "approval_expired": Q(approval__end_at__lt=timezone.localdate()),
        }

        if any([data.get(key) for key in approval_key_to_filter.keys()]):
            if data.get("approval_active") or data.get("approval_suspended"):
                queryset = queryset.with_has_suspended_approval()
            approval_status_filter = Q()
            for key, filter in approval_key_to_filter.items():
                if data.get(key):
                    approval_status_filter |= filter
            filters.append(approval_status_filter)

        if start_date := data.get("start_date"):
            filters.append(Q(created_at__gte=start_date))
        if end_date := data.get("end_date"):
            filters.append(Q(created_at__lte=end_date))
        if departments := data.get("departments"):
            filters.append(Q(job_seeker__department__in=departments))
        if selected_jobs := data.get("selected_jobs"):
            filters.append(Q(selected_jobs__appellation__code__in=selected_jobs))
        if criteria := data.get("criteria"):
            # Filter on the `eligibility_diagnosis_criterion_{criterion}` annotation,
            # which is set in `with_list_related_data()`.
            for criterion in criteria:
                filters.append(Q(**{f"eligibility_diagnosis_criterion_{criterion}": True}))

        return queryset.filter(*filters)

    def get_qs_filters_counter(self):
        """
        Get number of filters selected.
        """
        return sum(bool(self.cleaned_data.get(field.name)) for field in self)


class ArchivedChoices(TextChoices):
    ACTIVE = "", "Candidatures actives (affichage par défaut)"
    ARCHIVED = "archived", "Candidatures archivées"
    ALL = "all", "Toutes les candidatures"


def cancel_other_filters_if_filter_by_job_seeker(f):
    @wraps(f)
    def wrap(self, queryset):
        if job_seeker := self.cleaned_data.get("job_seeker"):
            return queryset.filter(job_seeker=job_seeker)
        return f(self, queryset)

    return wrap


class CompanyPrescriberFilterJobApplicationsForm(FilterJobApplicationsForm):
    """
    Job applications filters common to companies and Prescribers.
    """

    senders = forms.ModelMultipleChoiceField(
        queryset=User.objects,
        label="Nom de la personne",
        required=False,
        widget=RemoteAutocompleteSelect2MultipleWidget(
            attrs={
                "data-ajax--cache": "true",
                "data-ajax--delay": 250,
                "data-ajax--type": "GET",
                "data-minimum-input-length": 1,
                "data-dropdown-parent": "#offcanvasApplyFilters",
            }
        ),
    )
    job_seeker = forms.ModelChoiceField(
        queryset=User.objects.filter(kind=UserKind.JOB_SEEKER),
        label="Nom de l’usager",
        required=False,
        widget=RemoteAutocompleteSelect2Widget(
            attrs={
                "data-ajax--cache": "true",
                "data-ajax--delay": 250,
                "data-ajax--type": "GET",
                "data-minimum-input-length": 1,
                "data-placeholder": "Nom de l’usager",
            }
        ),
    )
    approval_suspended = forms.BooleanField(label="Suspendu", required=False)
    approval_active = forms.BooleanField(label="Actif", required=False)
    approval_expired = forms.BooleanField(label="Expiré", required=False)
    criteria = forms.MultipleChoiceField(required=False, label="", widget=Select2MultipleWidget)
    eligibility_validated = forms.BooleanField(label="Valide", required=False)
    eligibility_pending = forms.BooleanField(label="À valider", required=False)
    departments = forms.MultipleChoiceField(
        required=False,
        label="Départements",
        widget=forms.CheckboxSelectMultiple(),
    )
    selected_jobs = forms.MultipleChoiceField(
        required=False,
        label="Fiches de poste",
        widget=forms.CheckboxSelectMultiple(),
    )
    archived = forms.ChoiceField(
        choices=ArchivedChoices,
        widget=forms.RadioSelect,
        label="",  # Labeled by the fieldset.
        required=False,
    )

    def _configure_autocomplete_field(self, form_field_name, model_field_name, request, autocomplete_view_name=None):
        self.fields[form_field_name].widget.label_from_instance = get_field_label_from_instance_funcs(
            model_field_name, request
        )[0]
        self.fields[form_field_name].queryset = self.fields[form_field_name].queryset.filter(
            pk__in=self.job_applications_qs.get_unique_fk_qs(model_field_name).values_list(
                f"{model_field_name}_id", flat=True
            )
        )
        if autocomplete_view_name:
            self.fields[form_field_name].widget.attrs["data-ajax--url"] = reverse(
                autocomplete_view_name, kwargs={"field_name": model_field_name}
            )

    def __init__(self, job_applications_qs, *args, list_kind, request, **kwargs):
        self.job_applications_qs = job_applications_qs
        super().__init__(*args, **kwargs)
        autocomplete_view_name = {
            list_kind.RECEIVED: "apply:list_for_siae_autocomplete",
            list_kind.SENT: "apply:list_prescriptions_autocomplete",
        }[list_kind]

        self._configure_autocomplete_field("senders", "sender", request, autocomplete_view_name=autocomplete_view_name)
        self._configure_autocomplete_field(
            "job_seeker", "job_seeker", request, autocomplete_view_name=autocomplete_view_name
        )

        self.fields["criteria"].choices = self._get_choices_for_administrativecriteria()
        self.fields["departments"].choices = self._get_choices_for_departments()
        self.fields["selected_jobs"].choices = self._get_choices_for_jobs()

    def _get_choices_for_administrativecriteria(self):
        return [(c.pk, c.name) for c in AdministrativeCriteria.objects.all()]

    def _get_choices_for_departments(self):
        departments = (
            self.job_applications_qs.order_by("job_seeker__department")
            .distinct("job_seeker__department")
            .values_list("job_seeker__department", flat=True)
        )
        departments = [
            (department, DEPARTMENTS[department]) for department in departments if department in DEPARTMENTS
        ]
        return sorted(departments, key=lambda dpts: dpts[1])

    def _get_choices_for_jobs(self):
        return (
            Appellation.objects.filter(jobdescription__jobapplication__in=self.job_applications_qs.all())
            .distinct()
            .order_by("name", "code")
            .values_list("code", "name")
        )

    def filter(self, queryset):
        queryset = super().filter(queryset)

        # If both or none of eligibility_validated and eligibility_pending are checked, no need to filter anything
        match (self.cleaned_data.get("eligibility_validated"), self.cleaned_data.get("eligibility_pending")):
            case (True, False):
                queryset = queryset.filter(
                    Exists(
                        User.objects.eligibility_validated(siae=OuterRef(OuterRef("to_company"))).filter(
                            pk=OuterRef(OuterRef("job_seeker"))
                        )
                    )
                )
            case (False, True):
                queryset = queryset.filter(
                    Exists(
                        User.objects.eligibility_pending(siae=OuterRef(OuterRef("to_company"))).filter(
                            pk=OuterRef(OuterRef("job_seeker"))
                        )
                    )
                )

        if senders := self.cleaned_data.get("senders"):
            # The queryset senders has been evaluated already: use the PKs from its cache directly
            queryset = queryset.filter(sender__in={sender.pk for sender in senders})

        match self.cleaned_data["archived"]:
            case ArchivedChoices.ACTIVE:
                queryset = queryset.filter(archived_at=None)
            case ArchivedChoices.ARCHIVED:
                queryset = queryset.exclude(archived_at=None)

        return queryset


class CompanyFilterJobApplicationsForm(CompanyPrescriberFilterJobApplicationsForm):
    """
    Job applications filters for companies only.
    """

    sender_prescriber_organizations = forms.ModelMultipleChoiceField(
        queryset=PrescriberOrganization.objects,
        label="Nom de l'organisme prescripteur",
        required=False,
        widget=RemoteAutocompleteSelect2MultipleWidget(
            attrs={
                "data-ajax--cache": "true",
                "data-ajax--delay": 250,
                "data-ajax--type": "GET",
                "data-ajax--url": reverse_lazy(
                    "apply:list_for_siae_autocomplete", kwargs={"field_name": "sender_prescriber_organization"}
                ),
                "data-minimum-input-length": 1,
                "data-dropdown-parent": "#offcanvasApplyFilters",
            }
        ),
    )

    sender_companies = forms.ModelMultipleChoiceField(
        queryset=Company.objects,
        label="Nom de l’employeur orienteur",
        required=False,
        widget=RemoteAutocompleteSelect2MultipleWidget(
            attrs={
                "data-ajax--cache": "true",
                "data-ajax--delay": 250,
                "data-ajax--type": "GET",
                "data-ajax--url": reverse_lazy(
                    "apply:list_for_siae_autocomplete", kwargs={"field_name": "sender_company"}
                ),
                "data-minimum-input-length": 1,
                "data-dropdown-parent": "#offcanvasApplyFilters",
            }
        ),
    )

    def __init__(self, job_applications_qs, company, *args, request, **kwargs):
        super().__init__(job_applications_qs, *args, request=request, **kwargs)

        self._configure_autocomplete_field(
            "sender_prescriber_organizations", "sender_prescriber_organization", request
        )
        self._configure_autocomplete_field("sender_companies", "sender_company", request)
        if company.kind not in CompanyKind.siae_kinds():
            del self.fields["criteria"]
            del self.fields["eligibility_validated"]
            del self.fields["eligibility_pending"]
            del self.fields["approval_active"]
            del self.fields["approval_suspended"]
            del self.fields["approval_expired"]

        if not company.can_have_prior_action:
            # Drop "pré-embauche" state from filter for non-GEIQ companies
            self.fields["states"].choices = [
                (k, v)
                for k, v in self.fields["states"].choices
                if k != job_applications_enums.JobApplicationState.PRIOR_TO_HIRE
            ]

    @cancel_other_filters_if_filter_by_job_seeker
    def filter(self, queryset):
        queryset = super().filter(queryset)
        if sender_prescriber_organizations := self.cleaned_data.get("sender_prescriber_organizations"):
            queryset = queryset.filter(sender_prescriber_organization__id__in=sender_prescriber_organizations)
        if sender_companies := self.cleaned_data.get("sender_companies"):
            queryset = queryset.filter(sender_company__id__in=sender_companies)
        return queryset


class PrescriberFilterJobApplicationsForm(CompanyPrescriberFilterJobApplicationsForm):
    """
    Job applications filters for Prescribers only.
    """

    to_companies = forms.ModelMultipleChoiceField(
        queryset=Company.objects,
        label="Organisation",
        required=False,
        widget=RemoteAutocompleteSelect2MultipleWidget(
            attrs={
                "data-ajax--cache": "true",
                "data-ajax--delay": 250,
                "data-ajax--type": "GET",
                "data-ajax--url": reverse_lazy(
                    "apply:list_prescriptions_autocomplete", kwargs={"field_name": "to_company"}
                ),
                "data-minimum-input-length": 1,
                "data-dropdown-parent": "#offcanvasApplyFilters",
            }
        ),
    )

    def __init__(self, job_applications_qs, *args, request, **kwargs):
        super().__init__(job_applications_qs, *args, request=request, **kwargs)
        self._configure_autocomplete_field("to_companies", "to_company", request)

    @cancel_other_filters_if_filter_by_job_seeker
    def filter(self, queryset):
        queryset = super().filter(queryset)
        if to_companies := self.cleaned_data.get("to_companies"):
            queryset = queryset.filter(to_company__id__in=to_companies)
        return queryset


class CheckJobSeekerGEIQEligibilityForm(forms.Form):
    choice = forms.BooleanField(required=False, widget=forms.RadioSelect(choices=((True, "Oui"), (False, "Non"))))

    def __init__(self, hx_post_url, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["choice"].widget.attrs.update({"hx-trigger": "change", "hx-post": hx_post_url})


class BatchAddToPoolForm(forms.Form):
    answer = forms.CharField(
        label="Commentaire envoyé aux usagers",
        widget=forms.Textarea(),
        help_text="Une copie sera envoyée aux prescripteurs/orienteurs.",
        required=False,
        strip=True,
    )

    def __init__(self, *args, job_seeker_nb=None, prescriber_nb=None, **kwargs):
        super().__init__(*args, **kwargs)
        if job_seeker_nb is not None:
            self.fields["answer"].label = (
                f"Commentaire envoyé aux {job_seeker_nb} usagers"
                if job_seeker_nb > 1
                else "Commentaire envoyé à l’usager"
            )
        if prescriber_nb == 0:
            self.fields["answer"].help_text = ""
        elif prescriber_nb == 1:
            self.fields["answer"].help_text = "Une copie sera envoyée au prescripteur/orienteur."


class BatchPostponeForm(AnswerForm):
    def __init__(self, *args, job_seeker_nb, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["answer"].widget.attrs["placeholder"] = (
            "Votre réponse sera visible par les usagers et les prescripteurs/orienteurs"
        )
        if job_seeker_nb is not None:
            self.fields["answer"].label = (
                f"Commentaire à envoyer aux {job_seeker_nb} usagers"
                if job_seeker_nb > 1
                else "Commentaire à envoyer à l’usager"
            )


class JobApplicationInternalTransferForm(forms.Form):
    target_company_id = forms.ChoiceField(label="Sélectionnez la structure")

    def __init__(self, request, *args, job_app_count=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target_company_id"].choices = [("", "Sélectionnez une structure")] + [
            (org.pk, f"{org.kind} - {org.display_name}")
            for org in request.organizations
            if org != request.current_organization
        ]
        if job_app_count is not None:
            label = "Sélectionnez la structure vers laquelle vous souhaitez transférer "
            if job_app_count == 1:
                label += "la candidature."
            elif job_app_count > 1:
                label += f"les {job_app_count} candidatures."
            self.fields["target_company_id"].label = label


class JobApplicationAddCommentForCompanyForm(forms.ModelForm):
    """
    Allows members of a company to add a comment on the job application detail page.
    These comments are seen by all active members of the company.
    """

    message = forms.CharField(
        label="Ajouter un commentaire",
        required=True,
        widget=forms.Textarea(attrs={"data-it-expandable": "true"}),
        strip=True,
        max_length=JobApplicationComment.MAX_LENGTH,
        help_text="Les commentaires ne sont visibles que par les membres de votre structure.",
    )

    class Meta:
        model = JobApplicationComment
        fields = ["message"]

    def __init__(self, *args, job_application, created_by, **kwargs):
        self.job_application = job_application
        self.created_by = created_by
        super().__init__(*args, **kwargs)

    def save(self, *args, **kwargs):
        self.instance.job_application = self.job_application
        self.instance.created_by = self.created_by
        self.instance.company = self.job_application.to_company
        return super().save()
