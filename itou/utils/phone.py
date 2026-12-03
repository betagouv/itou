import re

from django.core.exceptions import ValidationError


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


def clean_phone_number(phone_number: str) -> str:
    """Form-cleaning helper: return the normalized phone number or raise a ValidationError."""
    if normalized := normalize_phone_number(phone_number):
        return normalized
    raise ValidationError("Saisissez un numéro de téléphone valide à 10 chiffres.")
