"""
https://docs.djangoproject.com/en/dev/howto/custom-template-tags/
"""

import decimal
import io
import re
from textwrap import wrap

from django import template
from django.template.defaultfilters import floatformat, stringfilter
from django.utils import formats
from django.utils.html import conditional_escape, format_html
from django.utils.safestring import mark_safe
from phonenumber_field.phonenumber import to_python

from itou.utils.phone import normalize_phone_number


register = template.Library()


@register.filter
@stringfilter
def format_phone(phone_number):
    """
    Usage:
        {% load format_filters %}
        {{ user.phone|format_phone }}

    French international (E.164) numbers (e.g. `+33...`) are shown in their national form (i.e. with a leading 0).
    Other international numbers (e.g. `+687...`) are shown in their international form.
    """
    if not phone_number:
        return ""
    phone_number = phone_number.strip()
    normalized = normalize_phone_number(phone_number)
    if not normalized and phone_number.startswith("+") and (number := to_python(phone_number)).is_valid():
        return number.as_international
    return " ".join(wrap(normalized or phone_number, 2))


@register.filter
@stringfilter
def format_siret(siret):
    """
    Format SIREN and SIRET
    Example: 12345678901234 => 123 456 789 00123
    """
    if len(siret) < 9:
        # Don't format invalid SIREN/SIRET
        return siret

    siren = f"{siret[0:3]} {siret[3:6]} {siret[6:9]}"
    if len(siret) == 9:
        return siren

    return f"{siren} {siret[9:]}"


@register.filter
@stringfilter
def format_nir(nir):
    nir_without_spaces = nir.replace(" ", "")
    nir_regex = r"^([123478])([0-9]{2})([0-9]{2})(2[AB]|[0-9]{2})([0-9]{3})([0-9]{3})([0-9]{2})$"
    match = re.match(nir_regex, nir_without_spaces)
    if match is not None:
        groups = match.groups()
        with io.StringIO() as formatted:
            formatted.write(f"<span>{groups[0]}</span>")
            for group in groups[1:]:
                formatted.write(f'<span class="ms-1">{group}</span>')
            return mark_safe(formatted.getvalue())
    else:
        # Some NIRs do not match the pattern (they can be NTT/NIA) so we can’t format them
        # When this happen, we should not crash but return the initial value
        return nir


@register.filter(needs_autoescape=True)
@stringfilter
def format_approval_number(number, autoescape=True):
    if not number:
        return ""
    group_indices = [[0, 5], [5, 7], [7, None]]
    escape = conditional_escape if autoescape else lambda text: text
    parts = [escape(number[start:end]) for start, end in group_indices]
    return mark_safe(
        f'<span>{parts[0]}</span><span class="ms-1">{parts[1]}</span><span class="ms-1">{parts[2]}</span>'
    )


@register.filter
@stringfilter
def remove_json_extension(filename):
    return filename.removesuffix(".json")


@register.filter(is_safe=True)
def formatfloat_with_unit(number, unit):
    if number == "":
        # Special case for missing label_rates values
        # XXX: should we handle this case when saving the value?
        number = None
    if number is not None:
        return f"{floatformat(number)} {unit}"
    return None


@register.filter(is_safe=True)
def format_int_euros(number):
    try:
        number = int(number)
    except TypeError, ValueError:
        return "-"
    number_str = f"{number:_}".replace("_", " ")
    return f"{number_str} €"


@register.filter(is_safe=True)
def format_decimal_euros(amount: decimal.Decimal | None, default="-"):
    if amount is None:
        return default
    return mark_safe(
        formats.number_format(
            amount,
            2,
            use_l10n=True,
            force_grouping=True,
        )
        + " €"
    )


@register.filter
def label_object_format(data):
    if data is None:
        return "-"
    elif not isinstance(data, dict):
        return data
    if "libelle" in data and "libelle_abr" in data:
        other_data = {
            "abr": data["libelle_abr"],
            **{k: v for k, v in data.items() if k not in ("libelle", "libelle_abr")},
        }
        other_data_str = ", ".join(f"{k}: {v}" for k, v in other_data.items())
        return f"{data['libelle']} | [{other_data_str}]"
    if "nom" in data:
        other_data = {k: v for k, v in data.items() if k != "nom"}
        other_data_str = ", ".join(f"{k}: {v}" for k, v in other_data.items())
        return f"{data['nom']} - [{other_data_str}]"
    return str(data)


@register.filter
def strong_or_disabled_non_filled(value, non_filled_text="Non renseigné"):
    # Handle "" or None as missing value but not the number 0
    if value == "":
        value = None
    if value is not None:
        return format_html("<strong>{}</strong>", value)
    else:
        return format_html('<i class="text-disabled">{}</i>', non_filled_text)
