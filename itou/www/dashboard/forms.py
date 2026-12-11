import logging

from allauth.account.fields import PasswordField
from allauth.account.models import EmailAddress
from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.text import slugify

from itou.asp.models import Country
from itou.common_apps.address.forms import JobSeekerAddressForm
from itou.common_apps.nir.forms import JobSeekerNIRUpdateMixin
from itou.communications import registry as notification_registry
from itou.communications.models import NotificationRecord, NotificationSettings
from itou.companies.models import CompanyMembership
from itou.directory.models import DirectoryProfile
from itou.emails.utils import validate_email_address
from itou.prescribers.models import PrescriberMembership
from itou.users.forms import JobSeekerProfileModelForm
from itou.users.models import JobSeekerProfile, User
from itou.utils.brand import product_name
from itou.utils.phone import clean_phone_number
from itou.utils.urls import get_zendesk_form_url


logger = logging.getLogger(__name__)

EMAIL_HELP_TEXT_CREATOR_ONLY = "Seule la structure qui a créé ce compte peut modifier cette adresse."
EMAIL_HELP_TEXT_JOB_SEEKER_ONLY = "Seul l’usager peut modifier cette adresse, car il gère lui-même son compte."


def email_tracking_consent_field():
    """Build the field asking users whether they consent to email open tracking (tracking pixel)."""
    return forms.TypedChoiceField(
        label=(
            f"Acceptez-vous que {product_name()} mesure l’ouverture de vos e-mails "
            "afin d’améliorer ses communications ?"
        ),
        choices=[(True, "J’accepte"), (False, "Je refuse")],
        coerce=lambda value: str(value) == "True",
        empty_value=None,
        widget=forms.RadioSelect,
    )


class EmailTrackingConsentForm(forms.Form):
    email_tracking_consent = email_tracking_consent_field()


class EmailTrackingConsentFieldMixin:
    """Let users change their own email tracking consent (tracking pixel) from a form editing their account.

    The field is only added with `with_email_tracking_consent=True`: a third party
    editing someone else’s account must never answer in their name.
    """

    def __init__(self, *args, with_email_tracking_consent=False, **kwargs):
        super().__init__(*args, **kwargs)
        if with_email_tracking_consent:
            self.fields["email_tracking_consent"] = self._build_email_tracking_consent_field()

    def _build_email_tracking_consent_field(self):
        field = email_tracking_consent_field()
        answered_at = self.instance.email_tracking_consent_updated_at
        # Without an answer, no choice is preselected
        field.initial = self.instance.email_tracking_consent if answered_at else None
        field.required = False
        # When editing their own account, the instance is request.user, which carries the hijack flag:
        # an admin impersonating a user must never answer in their name
        field.disabled = getattr(self.instance, "is_hijacked", False)
        help_texts = []
        if answered_at:
            help_texts.append(f"Choix enregistré le {timezone.localdate(answered_at):%d/%m/%Y}.")
        if field.disabled:
            help_texts.append("Seul l’utilisateur peut modifier ce choix.")
        else:
            # The change reaches Brevo with the next daily send_users_to_brevo run
            help_texts.append("Une modification peut prendre jusqu’à 48 heures pour être prise en compte.")
        field.help_text = " ".join(help_texts)
        return field

    @property
    def has_email_tracking_consent_field(self):
        return "email_tracking_consent" in self.fields

    def save(self, commit=True):
        # Saving the profile without an answer, or with the recorded one, must not count as an answer.
        # A disabled field cleans to its initial value: no answer, or the recorded one.
        consent = self.cleaned_data.get("email_tracking_consent")
        consent_changed = consent is not None and self.instance.set_email_tracking_consent(consent)
        saved = super().save(commit=commit)
        if consent_changed and commit:
            logger.info(
                "user=%d changed the email tracking consent: consent=%s",
                self.instance.pk,
                self.instance.email_tracking_consent,
            )
        return saved


class SSOReadonlyMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.has_sso_provider:
            # When users log in with a SSO, the fields populated by the provider should be
            # disabled (that’s a requirement on FranceConnect’s side).
            disabled_fields = ["first_name", "last_name", "email", "birthdate", "title"]
            for name in self.fields.keys():
                if name in disabled_fields:
                    self.fields[name].disabled = True


# SSOReadonlyMixin needs to be before JobSeekerProfileFieldsMixin here
# since it disables the birthdate field that is added by JobSeekerProfileFieldsMixin
class EditJobSeekerInfoForm(
    EmailTrackingConsentFieldMixin,
    JobSeekerNIRUpdateMixin,
    SSOReadonlyMixin,
    JobSeekerProfileModelForm,
    JobSeekerAddressForm,
):
    """
    Edit a job seeker profile.
    """

    PROFILE_FIELDS = [
        "birthdate",
        "birth_place",
        "birth_country",
        "pole_emploi_id",
        "lack_of_pole_emploi_id_reason",
        "nir",
        "lack_of_nir_reason",
        "nationality",
    ]

    email = forms.EmailField(
        label="Adresse électronique personnelle",
        disabled=True,
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    class Meta:
        model = User
        fields = [
            "email",
            *JobSeekerProfileModelForm.Meta.fields,
            "phone",
        ] + JobSeekerAddressForm.Meta.fields
        help_texts = {
            "birthdate": "Au format JJ/MM/AAAA, par exemple 20/12/1978",
            "phone": "L'ajout du numéro de téléphone permet à l'employeur de vous contacter plus facilement.",
        }
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}

    def __init__(self, *args, **kwargs):
        editor = kwargs.get("editor", None)
        organization = kwargs.pop("organization", None)
        super().__init__(*args, **kwargs)
        assert self.instance.is_job_seeker, self.instance

        # Nobody can edit their own email here: job seekers use the `edit_user_email` view, which verifies it
        if self.instance.has_sso_provider:
            # Point them to the modification process
            self.fields["email"].help_text = (
                "Si vous souhaitez modifier votre adresse e-mail merci de "
                f"<a href='{get_zendesk_form_url()}' target='_blank'>"
                "contacter notre support technique</a>"
            )
        elif editor and editor.can_edit_email(self.instance, organization):
            # Unlike the other personal information, the email is the job seeker's login, see can_edit_email()
            self.fields["email"].disabled = False
        elif editor and editor.pk != self.instance.pk:
            # Keep the field visible but disabled, so that professionals know who to ask
            if self.instance.is_handled_by_proxy and not self.instance.has_verified_email:
                help_text = EMAIL_HELP_TEXT_CREATOR_ONLY
            else:
                help_text = EMAIL_HELP_TEXT_JOB_SEEKER_ONLY
            self.fields["email"].help_text = help_text
        else:
            # Otherwise, hide the field
            self.fields["email"].widget = forms.HiddenInput()

    def clean(self):
        super().clean()
        JobSeekerProfile.clean_nir_title_birthdate_fields(self.cleaned_data)

    @cached_property
    def changed_data(self):
        changed_data = super().changed_data
        ignored_fields = ["address_for_autocomplete"]
        birth_country_is_france = self.instance.jobseeker_profile.birth_country_id == Country.FRANCE_ID
        if "birth_country" in changed_data and self.data.get("birth_country") is None and birth_country_is_france:
            ignored_fields.append("birth_country")

        return [field for field in changed_data if field not in ignored_fields]

    def save(self, commit=True):
        self.instance.last_checked_at = timezone.now()

        if self.instance.ban_api_resolved_address == "":
            self.instance.ban_api_resolved_address = None

        return super().save(commit=commit)


class ProfessionalPhoneMixin:
    """Make the phone required and valid for professionals (as we may give them calls to check their identity)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.is_professional:
            field = self.fields["phone"]
            field.label = "Votre numéro de téléphone"
            field.help_text = "Utilisé exclusivement afin de vous joindre en cas de problème d’accès à votre compte."
            field.required = True

    def clean_phone(self):
        phone = self.cleaned_data["phone"]
        return clean_phone_number(phone) if self.instance.is_professional else phone


class EditUserPhoneForm(ProfessionalPhoneMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ["phone"]
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}

    def save(self, commit=True):
        self.instance.last_checked_at = timezone.now()
        return super().save(commit=commit)


class EditUserInfoForm(EmailTrackingConsentFieldMixin, ProfessionalPhoneMixin, SSOReadonlyMixin, forms.ModelForm):
    is_directory_opted_out = forms.BooleanField(
        label="Je ne souhaite pas apparaître dans l’annuaire",
        help_text=(
            "Si vous cochez cette option, "
            "votre profil ne sera plus visible par les autres professionnels dans l’annuaire."
        ),
        required=False,
    )

    class Meta:
        model = User
        fields = [
            "first_name",
            "last_name",
            "phone",
        ]
        widgets = {"phone": forms.TextInput(attrs={"type": "tel"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        assert not self.instance.is_job_seeker, self.instance
        self.fields["is_directory_opted_out"].initial = DirectoryProfile.objects.filter(
            user=self.instance,
            is_opted_out=True,
        ).exists()

    def save(self, commit=True):
        self.instance.last_checked_at = timezone.now()
        user = super().save(commit=commit)
        if commit:
            DirectoryProfile.objects.update_or_create(
                user=user,
                defaults={"is_opted_out": self.cleaned_data["is_directory_opted_out"]},
            )
        return user


class EditCompanyFunctionForm(forms.ModelForm):
    class Meta:
        model = CompanyMembership
        fields = ["function"]
        widgets = {"function": forms.TextInput(attrs={"list": "membership-function-suggestions"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["function"].label = f"Fonction chez {self.instance.company.display_name}"


class EditPrescriberFunctionForm(forms.ModelForm):
    class Meta:
        model = PrescriberMembership
        fields = ["function"]
        widgets = {"function": forms.TextInput(attrs={"list": "membership-function-suggestions"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["function"].label = f"Fonction chez {self.instance.organization.display_name}"


CompanyMembershipsFormSet = forms.modelformset_factory(
    CompanyMembership,
    form=EditCompanyFunctionForm,
    extra=0,
    edit_only=True,
)

PrescriberMembershipsFormSet = forms.modelformset_factory(
    PrescriberMembership,
    form=EditPrescriberFunctionForm,
    extra=0,
    edit_only=True,
)


class EditUserEmailForm(forms.Form):
    email = forms.EmailField(
        label="Nouvelle adresse e-mail",
        widget=forms.EmailInput(attrs={"placeholder": "prenom.nom@example.com"}),
        required=True,
    )
    email_confirmation = forms.EmailField(
        label="Confirmation de l'adresse e-mail",
        widget=forms.EmailInput(attrs={"placeholder": "prenom.nom@example.com"}),
        required=True,
    )
    password = PasswordField(label="Mot de passe", autocomplete="current-password")

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean(self):
        super().clean()
        email = self.cleaned_data.get("email")
        email_confirmation = self.cleaned_data.get("email_confirmation")
        if email != email_confirmation:
            raise ValidationError("Les deux adresses sont différentes.")
        return self.cleaned_data

    def clean_email(self):
        email = self.cleaned_data["email"]
        if email == self.user.email:
            raise ValidationError("Veuillez indiquer une adresse différente de l'actuelle.")
        if EmailAddress.objects.filter(email=email).exclude(user=self.user).exists():
            raise ValidationError("Cette adresse est déjà utilisée par un autre utilisateur.")
        validate_email_address(email)
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        if self.user.check_password(password) is False:
            raise ValidationError("Le mot de passe est incorrect.")
        return password


class EditUserNotificationForm(forms.Form):
    def __init__(self, user, structure, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.structure = structure
        self.layout = {}

        notification_settings = self.user.notification_settings.for_structure(self.structure).first()
        if notification_settings:
            disabled_notifications = [
                disabled.notification_class for disabled in notification_settings.disabled_notifications.all()
            ]
        else:
            disabled_notifications = []

        previous_category = None
        for notification_class in notification_registry:
            notification = notification_class(self.user, self.structure)
            notification_class_name = notification_class.__name__
            category_slug = slugify(notification.category)

            if notification.is_manageable_by_user():
                if previous_category is None or previous_category != notification.category:
                    previous_category = notification.category
                    self.fields[f"category-{category_slug}-all"] = forms.BooleanField(
                        required=False,
                        label="Toutes les notifications",
                        initial=notification_class_name not in disabled_notifications,
                        widget=forms.CheckboxInput(
                            attrs={
                                "class": f"category-{category_slug} category-grouper",
                                "data-category-name": notification.category,
                                "data-category-slug": category_slug,
                            }
                        ),
                    )
                    self.layout[category_slug] = {"name": notification.category, "notifications": []}

                self.fields[notification_class_name] = forms.BooleanField(
                    required=False,
                    label=notification.name,
                    initial=notification_class_name not in disabled_notifications,
                    widget=forms.CheckboxInput(
                        attrs={
                            "class": f"category-{category_slug}",
                            "data-category-slug": category_slug,
                        }
                    ),
                )
                self.layout[category_slug]["notifications"].append(notification_class_name)

    def save(self):
        notification_settings, _ = NotificationSettings.get_or_create(self.user, self.structure)

        disabled_field_names = [
            field_name
            for field_name, value in self.cleaned_data.items()
            if not value and not field_name.startswith("category-")
        ]
        if disabled_field_names:
            disabled_notifications = list(
                NotificationRecord.objects.filter(notification_class__in=disabled_field_names)
            )
        else:
            disabled_notifications = []

        notification_settings.disabled_notifications.set(disabled_notifications)
