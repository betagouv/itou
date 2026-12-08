import re

import phonenumbers
from django import forms
from phonenumber_field.formfields import PrefixChoiceField, SplitPhoneNumberField
from phonenumber_field.phonenumber import PhoneNumber, to_python
from phonenumber_field.widgets import PhoneNumberPrefixWidget


def normalize_phone_number(phone_number: str) -> str | None:
    if not phone_number:
        return None
    normalized = phone_number.strip()
    if normalized.startswith("+33"):
        rest = re.sub(r"\D", "", normalized[3:])
        if rest:
            normalized = f"0{rest}"
    else:
        normalized = re.sub(r"\D", "", normalized)
        if normalized.startswith("0033"):
            normalized = f"0{normalized[4:]}"
    if len(normalized) == 10 and normalized.startswith("0"):
        return normalized
    return None


PHONE_PREFIX_CHOICES = [
    ("FR", "France métropolitaine (+33)"),
    ("GP", "Guadeloupe (+590)"),
    ("MQ", "Martinique (+596)"),
    ("GF", "Guyane (+594)"),
    ("RE", "La Réunion (+262)"),
    ("YT", "Mayotte (+262)"),
    ("BL", "Saint-Barthélemy (+590)"),
    ("MF", "Saint-Martin (+590)"),
    ("PM", "Saint-Pierre-et-Miquelon (+508)"),
    ("NC", "Nouvelle-Calédonie (+687)"),
    ("PF", "Polynésie française (+689)"),
    ("WF", "Wallis-et-Futuna (+681)"),
]
FRENCH_PHONE_REGIONS = [region for region, _label in PHONE_PREFIX_CHOICES]
DEFAULT_PHONE_REGION = "FR"

# Allowed short numbers at this point are France Travail hotlines, which their agents may want to give:
# 3949 for jobseekers, 3995 for employers.
ALLOWED_SHORT_PHONE_NUMBERS = {"3949", "3995"}


def parse_phone_number(value: str, region: str = DEFAULT_PHONE_REGION) -> PhoneNumber | str | None:
    """
    Return a valid PhoneNumber, an allowed short number (as a string of digits) or None.

    The given region is tried first, then the other French regions: DROM/overseas numbers are often typed in their
    national format (e.g. `0692...`) without changing the default prefix.
    """
    value = (value or "").strip()
    if not value:
        return None
    if not value.startswith("+") and (digits := re.sub(r"\D", "", value)) in ALLOWED_SHORT_PHONE_NUMBERS:
        return digits
    for candidate_region in [region, *FRENCH_PHONE_REGIONS]:
        number = to_python(value, region=candidate_region)
        if (
            number.is_valid()
            # Extensions (e.g. `#12`, `x12`) are not checked by `is_valid()` and would be lost when storing.
            and not number.extension
            and phonenumbers.region_code_for_number(number) in FRENCH_PHONE_REGIONS
        ):
            return number
    return None


def format_phone_number_for_db(number: PhoneNumber | str) -> str:
    """
    We store numbers like the already existing data: national format without spaces (0XXXXXXXXX) when the number has
    one (i.e. for Metropolitan France and DROM/overseas departments), international format (E.164) otherwise
    (e.g. New Caledonia).
    """
    if isinstance(number, str):
        return number
    return normalize_phone_number(number.as_national) or number.as_e164


class FrenchPhoneNumberPrefixWidget(PhoneNumberPrefixWidget):
    template_name = "utils/widgets/phone_number_prefix_widget.html"
    # Rendered with a label pointing to the number input, as it allows Django to set `aria-describedby`.
    use_fieldset = False

    def __init__(self, widgets, attrs=None):
        super().__init__(widgets, attrs)
        self.widgets[0].attrs.setdefault("aria-label", "Indicatif")

    def id_for_label(self, id_):
        # Label the number input (as the prefix select has its own `aria-label`).
        return f"{id_}_1" if id_ else id_

    def value_from_datadict(self, data, files, name):
        # Accept an already cleaned value under the field name: `WizardView.find_step_with_invalid_data_until_step()`
        # (itou/www/utils/wizard.py) re-validates the cleaned data stored in session by passing it as form data.
        if name in data and not any(f"{name}{suffix}" in data for suffix in self.widgets_names):
            return self.decompress(data[name])
        return super().value_from_datadict(data, files, name)

    def value_omitted_from_data(self, data, files, name):
        return name not in data and super().value_omitted_from_data(data, files, name)

    def decompress(self, value):
        # The initial value comes from a CharField holding data of varying quality.
        number = parse_phone_number(value) if isinstance(value, str) else value
        if isinstance(number, PhoneNumber):
            return [phonenumbers.region_code_for_number(number), number.as_national]
        # Allowed short number or unparsable legacy data: display it as is, so the user can fix it.
        return [DEFAULT_PHONE_REGION, value or None]


class FrenchSplitPhoneNumberField(SplitPhoneNumberField):
    """
    Phone number field with a French territories prefix select. Cleans to a string
    (cf. `format_phone_number_for_db`) so we can store it in a CharField.
    """

    widget = FrenchPhoneNumberPrefixWidget
    default_validators = []  # Validation is done in `compress()`.

    def __init__(self, *, max_length=None, **kwargs):
        # SplitPhoneNumberField checks for max_length on a PhoneNumber, but we clean to a string.
        self.db_max_length = max_length
        super().__init__(**kwargs)

    def prefix_field(self):
        return PrefixChoiceField(choices=PHONE_PREFIX_CHOICES)

    def number_field(self):
        number_field = super().number_field()
        number_field.widget.attrs["autocomplete"] = "tel-national"
        return number_field

    def invalid_error_message(self):
        return "Saisissez un numéro de téléphone valide (par exemple {example_number})."

    def compress(self, data_list):
        if not data_list:
            return self.empty_value
        region, value = data_list
        if value in self.empty_values:
            # The prefix always has a value: an optional field with an empty number is empty.
            return self.empty_value
        number = parse_phone_number(value, region)
        if number is None:
            raise forms.ValidationError(self.error_messages["invalid"], code="invalid")
        number = format_phone_number_for_db(number)
        if self.db_max_length is not None and len(number) > self.db_max_length:
            raise forms.ValidationError(
                "Ce numéro de téléphone ne peut pas être enregistré : il dépasse %(max_length)s caractères.",
                code="max_length",
                params={"max_length": self.db_max_length},
            )
        return number
