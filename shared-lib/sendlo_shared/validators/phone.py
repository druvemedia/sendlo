"""Phone number normalization shared by auth-service (and anywhere else a
phone number is ever accepted) — E.164 via `phonenumbers` (Google's
libphonenumber port) rather than hand-rolled regex, since this goes to real
SMS delivery through MSG91.
"""

import phonenumbers
from phonenumbers import NumberParseException

from sendlo_shared.exceptions import ValidationException

# MSG91 is India-focused; a bare 10-digit number with no country code is
# assumed domestic rather than rejected outright.
_DEFAULT_REGION = "IN"


def normalize_phone(phone: str) -> str:
    """Normalize `phone` to E.164 (e.g. "+919876543210").

    Raises `ValidationException` for anything `phonenumbers` can't parse or
    doesn't consider a valid, assignable number.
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
