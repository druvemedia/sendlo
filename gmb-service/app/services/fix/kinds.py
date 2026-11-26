"""GMB-AUTOFIX P3.0: the per-kind side of the fix worker.

`FixExecutor` owns everything that is the same for every kind of fix: claiming, ownership / account / restriction /
verification re-checks, token refresh, the per-location edit budget, the commit before a write, the UNKNOWN /
pending reconciliation and the status machine. A `FixKind` owns only what differs between kinds:

- which feature flag allows it (`enabled`);
- the code-defined update mask it may write (`update_mask`);
- the integrity hash of an approved value (`value_hash`), checked against `approved_value_hash` before any call;
- how to read the current value from Google and interpret that read (`read`, `observe`);
- how an observation compares with the fix's before / approved values (`match`);
- the re-validation against fresh facts just before writing (`validate`);
- the write itself, dry run or real (`write`).

Only the kinds in `FIX_KINDS` can ever be executed; any other `fix_kind` fails closed before any Google call
(`fix_kind_unsupported`). P3.0 registers DESCRIPTION alone, with exactly the P2 behaviour. `SERVICE_ITEMS` is not
registered until its read-modify-write merge, validator and approval flow exist (P3.2 onwards).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any, Protocol

from datetime import timedelta

from app.models.gmb_audit_fix import FIX_KIND_DESCRIPTION, GmbAuditFix
from app.services.fix.description import FactsUnavailable, content_hash, normalize, validate_description, validation_facts
from app.services.google_client import (
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GoogleOAuthGrantInvalidError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)


class FixRequeue(Exception):
    """The fix can't proceed now; try again later (`consume_attempt=False`: this attempt doesn't count). Raised by
    the executor and, since P3.6, by a kind. Never follows a write Google may have applied."""

    def __init__(self, code: str, delay: timedelta, *, consume_attempt: bool = True) -> None:
        self.code, self.delay, self.consume_attempt = code, delay, consume_attempt


class FixFail(Exception):
    """The fix fails definitively with `code`. Raised by the executor and, since P3.6, by a kind."""

    def __init__(self, code: str, *, retryable: bool = False, google_code: str | None = None) -> None:
        self.code, self.retryable, self.google_code = code, retryable, google_code


def classify_google_error(exc: Exception) -> Exception:
    """Maps a Google error on a READ or a validateOnly call (nothing changed on Google) — the P2 mapping, shared."""
    if isinstance(exc, GoogleOAuthGrantInvalidError):
        return FixFail("google_auth_failed")
    if isinstance(exc, GooglePermissionDeniedError):
        return FixFail("permission_denied")
    if isinstance(exc, GoogleResourceNotFoundError):
        return FixFail("location_unavailable")
    if isinstance(exc, GoogleRateLimitedError):
        wait = max(60.0, exc.retry_after_seconds or 0.0)
        return FixRequeue("rate_limited", timedelta(seconds=wait))
    if isinstance(exc, GoogleInvalidRequestError):
        return FixFail("google_rejected", google_code=(exc.google_status or str(exc.status_code))[:48])
    return FixRequeue("google_unavailable", timedelta(minutes=2))


@dataclass
class Observation:
    """What Google currently shows for the field a fix writes. `value` is kind-specific (a normalised description
    string, a canonical services list, ...); `pending` is Google's `metadata.hasPendingEdits`."""

    value: Any
    pending: bool


class Match(enum.Enum):
    APPROVED = "approved"  # Google shows the approved value
    BEFORE = "before"  # Google still shows the value recorded when the fix was proposed
    OTHER = "other"  # anything else: someone changed it — never overwrite


class MalformedRead(Exception):
    """Google answered, but not with something this kind can interpret. Nothing is ever written on such a read."""


class InputsUnavailable(Exception):
    """The fresh facts needed to re-validate the approved value could not be established. Retry later."""


class FixKind(Protocol):
    """Optional attributes (P3.6; absent = the original P2 behaviour):

    - `consent_version`: the consent version an approval of this kind must carry (absent/None: any recorded one);
    - `rewrite_if_unchanged`: after a write, a read-back showing the original value requeues a new write (the
      original P2 rule; absent = True) — False means one potentially-applied write per approval: read-only
      reconciliation, never a resend. Both registered kinds set False (services P3.6, descriptions P3.7.4);
    - `unchanged_window`: with `rewrite_if_unchanged=False`, how long after the write started an unchanged
      read-back stays UNKNOWN before the fix fails `write_not_applied`;
    - `mismatch_fails`: after a write, a read-back matching neither value fails the fix (`readback_mismatch`)
      instead of marking it STALE;
    - `unverifiable(fix) -> str | None` (P3.7.1): a reason code when the fix's stored record can no longer judge
      a read-back (e.g. its content was cleared by the retention sweep). Reconciliation then reads nothing and
      ends the fix `outcome_unverifiable_<reason>`, recording that Google may have applied the write. A `FixFail`
      raised by `match` after a potentially-applied write is treated the same way, never as "not applied".
    - `base_verified_at_approval` (P3.7.2): approval re-reads Google and checks `before_hash`, so the fix's base
      was last observed at `approved_at`; absent/False: at `created_at` (P2 approval does not re-read).

    `validate` may return a truthy object instead of True; it is handed to `write` as `prepared`. It also receives
    `redis` and `read` (`await read(fn)` runs `fn(access_token)` with the executor's token handling)."""

    kind: str
    update_mask: str

    def enabled(self, settings) -> bool: ...

    def value_hash(self, value: str | None) -> str: ...

    async def read(self, google: GoogleBusinessProfileClient, *, access_token: str, location_resource: str) -> Any: ...

    def observe(self, raw: Any) -> Observation: ...

    def match(self, fix: GmbAuditFix, observation: Observation) -> Match: ...

    async def validate(self, fix: GmbAuditFix, raw: Any, *, location, context_repo, owner_service_repo,
                       **extra) -> Any: ...

    async def write(self, google: GoogleBusinessProfileClient, *, access_token: str, location_resource: str,
                    fix: GmbAuditFix, validate_only: bool, **extra) -> Any: ...


class DescriptionFixKind:
    """P2: `profile.description`. Behaviour is that of the P2 executor before P3.0, except P3.7.4 below."""

    kind = FIX_KIND_DESCRIPTION
    update_mask = GoogleBusinessProfileClient.DESCRIPTION_UPDATE_MASK
    # P3.7.4 (audit finding M1): one potentially-applied write per approval, as for services (decision B). Before,
    # an unchanged read-back after a write (a timeout, or even a 200 whose effect wasn't visible yet) requeued the
    # fix to APPROVED and cleared `google_request_started_at` — erasing the only durable evidence that its write may
    # still land, so another description fix of the location could be claimed and then be overwritten by it, and
    # the same write was sent again. Now the fix stays UNKNOWN (which blocks same-field claims, P3.7.2) with its
    # marker kept, is only ever READ, and ends APPLIED when the text appears or FAILED `write_not_applied` once it
    # hasn't appeared 24 h after the write started. Definitive rejections, 429s and pre-write requeues are unchanged.
    rewrite_if_unchanged = False
    unchanged_window = timedelta(hours=24)

    def enabled(self, settings) -> bool:
        return bool(settings.gmb_fix_enabled)

    def value_hash(self, value: str | None) -> str:
        return content_hash(value)

    async def read(self, google, *, access_token: str, location_resource: str) -> Any:
        return await google.get_location_profile(access_token=access_token, location_resource=location_resource)

    def observe(self, raw: Any) -> Observation:
        if not isinstance(raw, dict) or not raw.get("name"):
            # A malformed answer is never interpreted (an absent description would otherwise read as "changed"
            # or "applied").
            raise MalformedRead
        return Observation(value=normalize((raw.get("profile") or {}).get("description")),
                           pending=bool((raw.get("metadata") or {}).get("hasPendingEdits")))

    def match(self, fix: GmbAuditFix, observation: Observation) -> Match:
        h = content_hash(observation.value)
        if h == fix.approved_value_hash:
            return Match.APPROVED
        if h == fix.before_hash:
            return Match.BEFORE
        return Match.OTHER

    async def validate(self, fix: GmbAuditFix, raw: Any, *, location, context_repo, owner_service_repo, **_) -> bool:
        try:
            # The same facts as at edit and approval (audit M3): this fresh read + the recorded before-value.
            facts = validation_facts(raw, before_value=fix.before_value,
                                     context=await context_repo.get_by_location_id(location.id),
                                     owner_services=await owner_service_repo.list_active_for_location(location.id))
        except FactsUnavailable:
            raise InputsUnavailable from None
        return validate_description(fix.approved_value, facts).ok

    async def write(self, google, *, access_token: str, location_resource: str, fix: GmbAuditFix,
                    validate_only: bool, **_) -> Any:
        return await google.patch_location_description(access_token=access_token, location_resource=location_resource,
                                                       description=fix.approved_value, validate_only=validate_only)


#: The kinds the worker can execute. Anything else fails closed before a Google call (and is never claimed).
#: `app.services.fix.registry` adds SERVICE_ITEMS (P3.6) to this same dict; the executor imports it from there.
FIX_KINDS: dict[str, FixKind] = {FIX_KIND_DESCRIPTION: DescriptionFixKind()}
