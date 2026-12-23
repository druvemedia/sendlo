"""Refuses to start production with a secret that is published in this repository.

The `.env.example` files and the code defaults hold working values, so that a developer can start everything at once.
Anyone can read them, so in production they protect nothing.
"""

from pydantic_settings import BaseSettings

from sendlo_shared.enums import Environment

#: Every other example secret in the repository contains this text. `tests/test_example_secrets.py` checks that against
#: the `.env.example` files, so a new example that is not recognised here fails CI.
_EXAMPLE_MARKER = "change-me"

#: The example Fernet keys (they have to be valid keys, so they can't carry the marker). They differ per service, but
#: one service's example is just as public when used in another.
_EXAMPLE_ENCRYPTION_KEYS = frozenset(
    {
        "ELUxNYuFVg71P_NnwR0MifjvubYQyKJhJPCUmEeoNag=",  # instagram-service
        "V4zTm4hgeHbLOGT26eR2t2PMhig0fKjBZO-w0nz-w1o=",  # gmb-service
        "zG7fngzMLBI65kNF5tXLVNHZtJBABdzeoGJc_SiLax0=",  # whatsapp-service
        "E5R7hh6ImRMljz8iSEwSjJQ5WYby6A-Ffv7SruAwido=",  # auth-service (code default)
    }
)


def is_example_secret(value: str | None) -> bool:
    if value is None:
        return False
    value = value.strip()
    return value in _EXAMPLE_ENCRYPTION_KEYS or _EXAMPLE_MARKER in value.lower()


def reject_example_secrets(settings: BaseSettings, *field_names: str) -> None:
    """Call from a service's `model_validator(mode="after")`. In production, raises `ValueError` naming every one of
    `field_names` that holds an example value, by its environment variable and never with the value. Does nothing in
    the other environments. A variable that is not set counts too: its code default is an example value."""
    if getattr(settings, "environment", None) != Environment.PRODUCTION:
        return
    refused = [
        type(settings).model_fields[name].alias or name
        for name in field_names
        if is_example_secret(getattr(settings, name))
    ]
    if refused:
        raise ValueError(
            f"Production configuration error: {', '.join(refused)} must not use the example/default value from the "
            "repository in production. Set a value generated for this deployment."
        )
