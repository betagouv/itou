import logging
from base64 import b32encode

from django import forms
from django.utils.safestring import mark_safe

from itou.otp.utils import verify_token_for_user
from itou.www.otp_views.enums import DeviceType


logger = logging.getLogger(__name__)


class ConfirmTOTPDeviceForm(forms.Form):
    name = forms.CharField(
        label="Choisissez un nom pour votre appareil",
        help_text="Ce nom vous aidera à retrouver cet appareil dans vos paramètres de sécurité.",
    )
    otp_token = forms.CharField(label="")  # customized in `__init__()`
    key = forms.CharField(widget=forms.HiddenInput)
    device_type = forms.CharField(widget=forms.HiddenInput)

    otp_token.widget.attrs.update(
        {
            "maxlength": 6,
            "autocomplete": "one-time-code",
        }
    )

    def __init__(self, *args, device_type, device, **kwargs):
        super().__init__(*args, **kwargs)
        self.device = device
        self.fields["key"].initial = b32encode(device.bin_key).decode()
        self.fields["device_type"].initial = device_type
        self.fields["name"].widget.attrs.update(
            {"placeholder": "Téléphone pro" if device_type == DeviceType.SMARTPHONE else "Ordinateur pro"}
        )
        self.fields["otp_token"].label = mark_safe(
            "Une fois le service ajouté, un code à 6 chiffres s’affiche automatiquement "
            + (
                "dans votre application."
                if device_type == DeviceType.SMARTPHONE
                else "dans votre gestionnaire de mots de passe."
            )
            + "<br>Attention, ce code change toutes les 30 secondes : "
            "vérifiez que vous saisissez bien le code actuellement affiché."
        )

    def clean(self):
        cleaned_data = super().clean()

        if self.device.user.itou_totp_devices.filter(name=cleaned_data["name"], disabled_at=None).exists():
            self.add_error(
                "name", "Vous avez déjà enregistré un appareil sous le même nom. Veuillez choisir un nom différent."
            )

        if self.device.verify_token(cleaned_data["otp_token"]) is False:
            self.add_error(
                "otp_token",
                "Le code saisi est incorrect ou a expiré. "
                "Vérifiez le code à 6 chiffres affiché dans votre application et réessayez. "
                "Il change toutes les 30 secondes.",
            )

        return cleaned_data


class LoginWithBackupCodeForm(forms.Form):
    code = forms.CharField(label="Entrez le code de récupération")

    def __init__(self, *args, static_device, **kwargs):
        super().__init__(*args, **kwargs)
        self.static_device = static_device

    def clean(self):
        cleaned_data = super().clean()

        code = cleaned_data["code"]
        if not self.static_device.verify_token(code):
            self.add_error("code", "Le code de récupération n’est pas correct.")

        return cleaned_data


class SplitOTPTokenInput(forms.TextInput):
    """The token is typed in one input per digit, all of them sharing the same name."""

    def value_from_datadict(self, data, files, name):
        if hasattr(data, "getlist"):
            return "".join(value.strip() for value in data.getlist(name))
        return super().value_from_datadict(data, files, name)


class VerifyOTPForm(forms.Form):
    otp_token = forms.CharField(
        required=True,
        label="Code d’authentification",
        help_text="Le code est temporaire et change toutes les 30 secondes dans votre application.",
        widget=SplitOTPTokenInput,
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_otp_token(self):
        otp_token = self.cleaned_data.get("otp_token")

        device = verify_token_for_user(self.user, otp_token)
        if device is None:
            logger.info("User %s failed 2FA verification", self.user.id)
            raise forms.ValidationError(
                "Le code saisi est incorrect ou a expiré. "
                "Vérifiez le code à 6 chiffres affiché dans votre application et réessayez. "
                "Il change toutes les 30 secondes.",
            )
        self.user.otp_device = device
        logger.info("User %s authenticated with 2FA", self.user.id)
        return otp_token
