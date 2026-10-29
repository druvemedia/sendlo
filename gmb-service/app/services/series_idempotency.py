"""Idempotency for `POST /gmb/locations/{location_id}/post-series` (series creation).

Contract (see `docs/frontend-integration` and the create route):

* Header `Idempotency-Key`: a client-generated, cryptographically random value (a UUIDv4 is
  ideal) — 16 to 128 characters from `A-Z a-z 0-9 . _ : -`. Anything else is a 422. Optional:
  a request WITHOUT the header is processed exactly as before and has NO duplicate protection.
* Scope: (authenticated user, location, this create operation). The same key may be used
  by another user or for another location without effect on this one.
* Only the SHA-256 of the key is stored — never the key itself, and it is never logged.
* Fingerprint: SHA-256 of the canonical JSON of the VALIDATED request (Pydantic defaults
  included, so `approval_mode` and every template field count; weekdays sorted, since their
  order means nothing). Versioned (`v1:`) so a future change of the canonical form can never
  make an old key look like a mismatch silently.

Pure functions only: the storage and transaction rules live in `GmbPostSeriesService.create`.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sendlo_shared.exceptions import ConflictException, ValidationException

KEY_MIN, KEY_MAX = 16, 128
_KEY = re.compile(r"^[A-Za-z0-9._:-]+$")
FINGERPRINT_VERSION = "v1"


class IdempotencyKeyMismatch(ConflictException):
    """The key was already used, in this scope, for a DIFFERENT create request. The original
    attempt is left untouched; the client must use a new key for a new request."""

    error_code = "IDEMPOTENCY_KEY_MISMATCH"

    def __init__(self) -> None:
        super().__init__(
            "This Idempotency-Key was already used for a different series request; use a new key for a new request",
            errors=[{"code": self.error_code, "message": "Idempotency-Key reused with a different request body"}],
        )


def validate_key(raw: str | None) -> str | None:
    """The header as sent, or None when absent. Never echoes the value back in an error."""
    if raw is None:
        return None
    if not (KEY_MIN <= len(raw) <= KEY_MAX) or not _KEY.match(raw):
        raise ValidationException(
            f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of letters, digits, '.', '_', ':' or '-'",
            errors=[{"field": "Idempotency-Key", "code": "INVALID_IDEMPOTENCY_KEY", "message": "Invalid Idempotency-Key header"}],
        )
    return raw


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> Any:
    """JSON form of the non-JSON values a validated request holds: an enum by its value, a
    date by its ISO form — the same as `model_dump(mode="json")` gives."""
    if hasattr(value, "value"):
        return value.value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"not fingerprintable: {type(value).__name__}")


def request_fingerprint(validated: dict[str, Any]) -> str:
    """`validated` is `GmbPostSeriesCreateRequest.model_dump()` (Python or JSON mode — both give
    the same fingerprint)."""
    canonical = dict(validated)
    if isinstance(canonical.get("weekdays"), list):
        canonical["weekdays"] = sorted(set(canonical["weekdays"]))
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_canonical)
    return f"{FINGERPRINT_VERSION}:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
