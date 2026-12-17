"""Phone number normalization shared by auth-service (and anywhere else a
phone number is ever accepted) — E.164 via `phonenumbers` (Google's
libphonenumber port) rather than hand-rolled regex, since this goes to real
SMS delivery through MSG91.

Sendlo supports Indian mobile numbers (+91) only, and this is where that is
enforced: the website and the app check it too, but only for convenience.
"""

import re

import phonenumbers
from phonenumbers import NumberParseException

from sendlo_shared.exceptions import ValidationException

# MSG91 is India-focused; a bare 10-digit number with no country code is
# assumed domestic rather than rejected outright.
_DEFAULT_REGION = "IN"

_INDIAN_MOBILE_RE = re.compile(r"\+91[6-9]\d{9}")
# `phonenumbers` reads letters as keypad digits and accepts extensions.
_PHONE_CHARACTERS_RE = re.compile(r"[0-9+\-.()\s]+")
# Some Indian landlines also start with 6-9 (Bengaluru's 080), so the first
# digit alone does not identify a mobile number.
_MOBILE_TYPES = (phonenumbers.PhoneNumberType.MOBILE, phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE)


def normalize_phone(phone: str) -> str:
    """Normalize an Indian mobile number to E.164 (e.g. "+919876543210").

    Raises `ValidationException` (422) for everything else: other countries,
    Indian landlines and anything that is not a valid number.
    """
    if not _PHONE_CHARACTERS_RE.fullmatch(phone):
        raise ValidationException(errors=[{"field": "phone", "message": "Invalid phone number"}])
    normalized = normalize_phone_any_country(phone)
    parsed = phonenumbers.parse(normalized)
    if not _INDIAN_MOBILE_RE.fullmatch(normalized) or phonenumbers.number_type(parsed) not in _MOBILE_TYPES:
        raise ValidationException(
            errors=[{"field": "phone", "message": "Only Indian mobile numbers (+91) are supported"}]
        )
    return normalized


def normalize_phone_any_country(phone: str) -> str:
    """Like `normalize_phone`, for any country's number.

    Only for finding accounts created before the +91 rule, never for accepting
    a new number.
    """
    try:
        parsed = phonenumbers.parse(phone, _DEFAULT_REGION)
    except NumberParseException as exc:
        raise ValidationException(
            errors=[{"field": "phone", "message": f"Invalid phone number: {exc}"}]
        ) from exc

    if not phonenumbers.is_valid_number(parsed):
        raise ValidationException(errors=[{"field": "phone", "message": "Invalid phone number"}])

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
