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

from app.models.gmb_audit_fix import FIX_KIND_DESCRIPTION, GmbAuditFix
from app.services.fix.description import FactsUnavailable, content_hash, normalize, validate_description, validation_facts
from app.services.google_client import GoogleBusinessProfileClient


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
    kind: str
    update_mask: str

    def enabled(self, settings) -> bool: ...

    def value_hash(self, value: str | None) -> str: ...

    async def read(self, google: GoogleBusinessProfileClient, *, access_token: str, location_resource: str) -> Any: ...

    def observe(self, raw: Any) -> Observation: ...

    def match(self, fix: GmbAuditFix, observation: Observation) -> Match: ...

    async def validate(self, fix: GmbAuditFix, raw: Any, *, location, context_repo, owner_service_repo) -> bool: ...

    async def write(self, google: GoogleBusinessProfileClient, *, access_token: str, location_resource: str,
                    fix: GmbAuditFix, validate_only: bool) -> Any: ...


class DescriptionFixKind:
    """P2: `profile.description`. Behaviour is exactly that of the P2 executor before P3.0."""

    kind = FIX_KIND_DESCRIPTION
    update_mask = GoogleBusinessProfileClient.DESCRIPTION_UPDATE_MASK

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

    async def validate(self, fix: GmbAuditFix, raw: Any, *, location, context_repo, owner_service_repo) -> bool:
        try:
            # The same facts as at edit and approval (audit M3): this fresh read + the recorded before-value.
            facts = validation_facts(raw, before_value=fix.before_value,
                                     context=await context_repo.get_by_location_id(location.id),
                                     owner_services=await owner_service_repo.list_active_for_location(location.id))
        except FactsUnavailable:
            raise InputsUnavailable from None
        return validate_description(fix.approved_value, facts).ok

    async def write(self, google, *, access_token: str, location_resource: str, fix: GmbAuditFix,
                    validate_only: bool) -> Any:
        return await google.patch_location_description(access_token=access_token, location_resource=location_resource,
                                                       description=fix.approved_value, validate_only=validate_only)


#: Every kind the worker can execute. Anything else fails closed before a Google call.
FIX_KINDS: dict[str, FixKind] = {FIX_KIND_DESCRIPTION: DescriptionFixKind()}
