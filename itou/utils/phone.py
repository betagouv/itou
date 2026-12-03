import re

from django.core.exceptions import ValidationError


def normalize_phone_number(phone_number: str) -> str | None:
    if not phone_number:
        return None
    normalized = re.sub(r"[^\d+]", "", phone_number)
    if normalized.startswith("0033"):
        normalized = f"+33{normalized[4:]}"
    if normalized.startswith("+33"):
        rest = normalized[3:]
        if len(rest) == 10:
            # Handle the "+33 (0)6 …" notation
            rest = rest.removeprefix("0")
        normalized = f"0{rest}"
    if len(normalized) == 10 and normalized.startswith("0"):
        return normalized
    return None


def clean_phone_number(phone_number: str) -> str:
    """Form-cleaning helper: return the normalized phone number or raise a ValidationError."""
    if normalized := normalize_phone_number(phone_number):
        return normalized
    raise ValidationError("Saisissez un numéro de téléphone valide à 10 chiffres.")
