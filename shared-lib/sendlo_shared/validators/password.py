"""Password strength policy, shared so the rule lives in exactly one place
rather than being embedded in each endpoint that accepts a password.

Deliberately separate from `sendlo_shared.security.password` (which hashes/
verifies passwords): this module is an input-validation policy, that module
is cryptography. Keeping them apart means changing the strength policy never
risks touching the hashing code.
"""

from sendlo_shared.exceptions import ValidationException

MIN_PASSWORD_LENGTH = 8


def validate_password_strength(password: str) -> None:
    """Raise `ValidationException` if `password` doesn't meet the minimum policy.

    Policy: at least 8 characters, at least one letter and one digit. This is
    intentionally basic (NIST 800-63B favors length over complexity rules) —
    tighten here, not in individual endpoints, if requirements change.
    """
    errors: list[dict[str, str]] = []

    if len(password) < MIN_PASSWORD_LENGTH:
        errors.append(
            {"field": "password", "message": f"Must be at least {MIN_PASSWORD_LENGTH} characters"}
        )
    if not any(c.isalpha() for c in password):
        errors.append({"field": "password", "message": "Must contain at least one letter"})
    if not any(c.isdigit() for c in password):
        errors.append({"field": "password", "message": "Must contain at least one digit"})

    if errors:
        raise ValidationException("Password does not meet strength requirements", errors=errors)
