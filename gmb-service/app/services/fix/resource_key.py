"""GMB-AUTOFIX M2.1: Google location identity and the resource-key keyring.

M2 (cross-account write safety) will coordinate fixes by the Google Business Profile they write to, not by Sendlo's
internal `gmb_locations` row: one Google profile can be reachable through several rows (two Sendlo accounts, two
Google identities, or a deletion and reconnect). This module provides the building blocks. Since M2.3 every new
proposal records its key (`key_columns`) and an existing proposal's stored key (`stored_resource_key`) is compared
with its location's current identity before any Google call; since M2.4 the executor's claims match fixes by these
keys under every accepted version, and lock the live canonical resource (`FixExecutor.claim_due`).

1. `canonical_location_resource(raw)` — the STRICT identity of a Google location, `locations/{numeric id}`. Unlike
   `location_service._bare_location_resource` (which builds request URLs and deliberately passes odd values through
   for Google to reject), it accepts exactly `locations/{id}` or `accounts/{id}/locations/{id}`, after trimming
   surrounding whitespace, and raises on anything else. Exact, case-sensitive, ASCII digits only.

2. `ResourceKeyring` — HMAC-SHA256(secret_for_version, "gmb-location:" + canonical) -> 64 lowercase hex characters,
   under a dedicated, versioned secret. The raw location id is Google Business Profile Content (cleared after 30
   days, owner decision D4), so a durable coordination key must be a keyed, non-reversible pseudonym.

Configuration (dedicated to this purpose; never `TOKEN_ENCRYPTION_KEY` or any other secret):
  GMB_FIX_RESOURCE_KEY_SECRETS = "<version>:<secret>[,<version>:<secret>...]"
      version: `v` followed by 1-4 digits, no leading zero (`v1`, `v2`, ... `v9999`); unique.
      secret:  URL-safe base64 (A-Z a-z 0-9 - _ ; `=` padding optional) decoding to at least 32 random bytes;
               unique across versions. Generate with:
               python -c "import secrets; print(secrets.token_urlsafe(32))"
  GMB_FIX_RESOURCE_KEY_CURRENT = "<version>"   the version new keys are derived with; must be listed above.
  Every version listed is ACCEPTED (matched); only the current one derives new keys. All instances must load the
  identical pair of values.

Rotation (two phases; retiring an old version is a separate, checked operational procedure):
  1. Add the new version to GMB_FIX_RESOURCE_KEY_SECRETS on EVERY instance, keeping GMB_FIX_RESOURCE_KEY_CURRENT on
     the old version; restart (settings are read once per process).
  2. Only once every instance accepts the new version, switch GMB_FIX_RESOURCE_KEY_CURRENT to it; restart.
  A version that a stored key needs but that is not loaded is an error (`require_versions`), never a fallback.

Fail closed: with GMB_FIX_ENABLED or GMB_SERVICES_FIX_ENABLED on, an incomplete or inconsistent configuration stops
API startup (`check_resource_key_config_at_startup`) and refuses proposal creation (existing `FIX_DISABLED` /
`SERVICES_FIX_DISABLED`). With both off, nothing is required. Secret values, derived keys and raw location
identifiers never appear in a log line, an exception message, a repr or an API response.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
from dataclasses import dataclass, field

_CANONICAL_RE = re.compile(r"(?:accounts/[0-9]+/)?(locations/[0-9]+)", re.ASCII)
_VERSION_RE = re.compile(r"v[1-9][0-9]{0,3}", re.ASCII)
_SECRET_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}", re.ASCII)
_DIGEST_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_DOMAIN = b"gmb-location:"
MIN_SECRET_BYTES = 32
_MAX_SECRET_CHARS = 512


class InvalidLocationResource(ValueError):
    """Not a valid Google location resource. The message never contains the rejected value."""

    def __init__(self) -> None:
        super().__init__("not a valid Google location resource")


def canonical_location_resource(raw: object) -> str:
    """`locations/{id}` for `locations/{id}` or `accounts/{id}/locations/{id}` (surrounding whitespace trimmed);
    raises `InvalidLocationResource` for anything else — never a best-effort guess."""
    if not isinstance(raw, str):
        raise InvalidLocationResource()
    match = _CANONICAL_RE.fullmatch(raw.strip())
    if match is None:
        raise InvalidLocationResource()
    return match.group(1)


class ResourceKeyConfigError(Exception):
    """Incomplete or inconsistent resource-key configuration. `code` is stable; the message names at most a
    version identifier or an entry position, never a secret."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"GMB fix resource-key configuration invalid ({code}): {detail}")
        self.code = code


@dataclass(frozen=True)
class ResourceKey:
    """A derived key: `version` and the 64-character lowercase hex `digest` (the digest is never in a repr)."""

    version: str
    digest: str = field(repr=False)


def digests_equal(a: object, b: object) -> bool:
    """Constant-time comparison of two digests; False for anything that is not a 64-char lowercase hex string."""
    if not isinstance(a, str) or not isinstance(b, str) or not _DIGEST_RE.fullmatch(a) or not _DIGEST_RE.fullmatch(b):
        return False
    return hmac.compare_digest(a.encode("ascii"), b.encode("ascii"))


def _decode_secret(position: int, version: str, value: str) -> bytes:
    if not value:
        raise ResourceKeyConfigError("secret_missing", f"version {version} has no secret")
    if len(value) > _MAX_SECRET_CHARS or not _SECRET_RE.fullmatch(value):
        raise ResourceKeyConfigError("secret_invalid_encoding",
                                     f"version {version} is not URL-safe base64 (entry {position})")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise ResourceKeyConfigError("secret_invalid_encoding",
                                     f"version {version} is not URL-safe base64 (entry {position})") from None
    if len(raw) < MIN_SECRET_BYTES:
        raise ResourceKeyConfigError("secret_too_weak",
                                     f"version {version} decodes to fewer than {MIN_SECRET_BYTES} bytes")
    return raw


def _secret_text(value: object) -> str:
    getter = getattr(value, "get_secret_value", None)
    return (getter() if getter is not None else (value or "")).strip()


class ResourceKeyring:
    """The accepted secret versions and the current one. Construct with `from_settings` (validated)."""

    __slots__ = ("_secrets", "_current")

    def __init__(self, secrets: dict[str, bytes], current: str) -> None:
        self._secrets = dict(secrets)
        self._current = current

    def __repr__(self) -> str:
        return f"ResourceKeyring(current={self._current!r}, accepted={sorted(self._secrets)!r})"

    @classmethod
    def from_settings(cls, settings) -> "ResourceKeyring":
        """Parses and validates `GMB_FIX_RESOURCE_KEY_SECRETS` / `_CURRENT`; raises `ResourceKeyConfigError`."""
        raw = _secret_text(getattr(settings, "gmb_fix_resource_key_secrets", ""))
        current = (getattr(settings, "gmb_fix_resource_key_current", "") or "").strip()
        if not raw:
            raise ResourceKeyConfigError("secrets_missing", "GMB_FIX_RESOURCE_KEY_SECRETS is not set")
        if not current:
            raise ResourceKeyConfigError("current_version_missing", "GMB_FIX_RESOURCE_KEY_CURRENT is not set")
        if not _VERSION_RE.fullmatch(current):
            raise ResourceKeyConfigError("current_version_invalid", "GMB_FIX_RESOURCE_KEY_CURRENT is not a version id")
        forbidden = {_secret_text(getattr(settings, name, "")) for name in ("token_encryption_key",)} - {""}
        secrets: dict[str, bytes] = {}
        seen: set[bytes] = set()
        for position, entry in enumerate(raw.split(","), start=1):
            version, sep, value = entry.strip().partition(":")
            version, value = version.strip(), value.strip()
            if not sep:
                raise ResourceKeyConfigError("entry_malformed", f"entry {position} is not <version>:<secret>")
            if not _VERSION_RE.fullmatch(version):
                raise ResourceKeyConfigError("version_invalid", f"entry {position} has an invalid version id")
            if version in secrets:
                raise ResourceKeyConfigError("version_duplicate", f"version {version} is listed twice")
            if value in forbidden:
                raise ResourceKeyConfigError("secret_reused", f"version {version} reuses another service secret")
            decoded = _decode_secret(position, version, value)
            if decoded in seen:
                raise ResourceKeyConfigError("secret_duplicate", f"version {version} repeats another version's secret")
            seen.add(decoded)
            secrets[version] = decoded
        if current not in secrets:
            raise ResourceKeyConfigError("current_version_not_accepted",
                                         f"current version {current} is not in GMB_FIX_RESOURCE_KEY_SECRETS")
        return cls(secrets, current)

    @property
    def current_version(self) -> str:
        return self._current

    @property
    def accepted_versions(self) -> tuple[str, ...]:
        """The current version first, then the others in a stable order."""
        return (self._current, *sorted(v for v in self._secrets if v != self._current))

    def require_versions(self, versions) -> None:
        """Every version a stored key was derived with must be loaded — never a fallback to another one."""
        missing = sorted({v for v in versions if v is not None} - set(self._secrets))
        if missing:
            raise ResourceKeyConfigError("accepted_version_missing",
                                         "stored keys need versions that are not loaded: " + ", ".join(missing))

    def key_for(self, version: str, raw_resource: object) -> ResourceKey:
        if version not in self._secrets:
            raise ResourceKeyConfigError("accepted_version_missing", f"version {version} is not loaded")
        canonical = canonical_location_resource(raw_resource)
        digest = hmac.new(self._secrets[version], _DOMAIN + canonical.encode("ascii"), hashlib.sha256).hexdigest()
        return ResourceKey(version=version, digest=digest)

    def current_key(self, raw_resource: object) -> ResourceKey:
        """The key a NEW record gets: the current version only."""
        return self.key_for(self._current, raw_resource)

    def candidate_keys(self, raw_resource: object) -> tuple[ResourceKey, ...]:
        """The resource's key under every accepted version (current first), for matching stored keys."""
        return tuple(self.key_for(v, raw_resource) for v in self.accepted_versions)

    def matches(self, raw_resource: object, stored: ResourceKey) -> bool:
        """Whether a stored key belongs to this resource (constant-time digest comparison)."""
        if stored.version not in self._secrets:
            raise ResourceKeyConfigError("accepted_version_missing", f"version {stored.version} is not loaded")
        return digests_equal(self.key_for(stored.version, raw_resource).digest, stored.digest)


def version_number(label: str) -> int:
    """`v12` -> 12, as stored in `gmb_audit_fixes.resource_key_version` (SMALLINT, 1..9999)."""
    if not isinstance(label, str) or not _VERSION_RE.fullmatch(label):
        raise ResourceKeyConfigError("version_invalid", "not a resource-key version id")
    return int(label[1:])


def version_label(number: object) -> str:
    """12 -> `v12` (the inverse of `version_number`)."""
    if not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= 9999:
        raise ResourceKeyConfigError("version_invalid", "not a stored resource-key version")
    return f"v{number}"


def key_columns(key: ResourceKey) -> dict:
    """The two `gmb_audit_fixes` columns for a derived key — always written together (a CHECK refuses one alone)."""
    if not _DIGEST_RE.fullmatch(key.digest or ""):
        raise ResourceKeyConfigError("digest_invalid", "a derived resource key is malformed")
    return {"resource_key": key.digest, "resource_key_version": version_number(key.version)}


def stored_resource_key(digest: object, number: object) -> ResourceKey | None:
    """The key a fix row records, or None for a fix created before keys existed (both columns NULL). One of the
    two without the other is refused (the database also refuses to store it)."""
    if digest is None and number is None:
        return None
    if digest is None or number is None or not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ResourceKeyConfigError("stored_key_incomplete", "a stored resource key is incomplete or malformed")
    return ResourceKey(version=version_label(number), digest=digest)


def fix_features_enabled(settings) -> bool:
    return getattr(settings, "gmb_fix_enabled", None) is True or getattr(settings, "gmb_services_fix_enabled", None) is True


def check_resource_key_config_at_startup(settings) -> ResourceKeyring | None:
    """With either fix flag on: the validated keyring, or `ResourceKeyConfigError` (the caller stops). With both
    off: None — nothing is required and nothing is checked."""
    if not fix_features_enabled(settings):
        return None
    return ResourceKeyring.from_settings(settings)
