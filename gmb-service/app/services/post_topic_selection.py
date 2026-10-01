"""GMB-10B-2: deterministic GMB post topic selection.

Priority: explicit owner topic > least-recently-used eligible Google
service item (from GMB-10B-1's persisted `GmbLocation.service_items`
snapshot) > no topic at all.

GMB-11C: the Google primary category is NO LONGER a topic tier. A
business's category says what kind of business it is (it still reaches
generation as LOCATION context), not what a post is about — used as a
topic it produced the same generic "about the salon" post every time
(production audit: every AUTO Skyra draft had topic "Beauty Parlour").
An owner who genuinely wants a post about their category can still type
it as a manual topic. `TOPIC_KIND_GOOGLE_PRIMARY_CATEGORY` stays defined
only because historical attempt rows carry it; it is never produced.

No Google API calls happen anywhere in this module — every function here
is a pure, synchronous transformation of already-persisted data
(`service_items`, synced by the existing GMB-10B-1 profile-sync
pipeline) plus one already-queried topic-
history map the caller supplies. See
`GmbPostGenerationService._resolve_selected_topic` for the one call site,
and `GmbPostGenerationAttemptRepository.get_last_used_at_for_topic_keys`
for the one bounded DB lookup this needs.

GMB-11G: the service pool is Google services PLUS the owner's own active
services (`gmb_owner_services`), merged in memory by
`merged_service_candidates`: an exact case-insensitive name match is ONE
candidate (Google's key kept, the owner key as an alias, the owner's
description preferred), never two. The same least-recently-used selector
runs over the merged pool; manual topic still wins; no service at all still
means no topic.

Never invents a service, a display name, or a category — an ineligible
structured item (an unresolved `serviceTypeId` — GMB-10B-1 already marks
these `resolved: False`) is simply excluded from selection, never passed
to generation as an opaque id and never assigned a guessed name.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

TOPIC_KIND_MANUAL = "MANUAL"
TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED = "GOOGLE_SERVICE_STRUCTURED"
TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM = "GOOGLE_SERVICE_FREE_FORM"
# Historical only (pre-GMB-11C rows) — never produced any more.
TOPIC_KIND_GOOGLE_PRIMARY_CATEGORY = "GOOGLE_PRIMARY_CATEGORY"
# GMB-11G: an owner-entered service (no matching Google service).
TOPIC_KIND_OWNER_SERVICE = "OWNER_SERVICE"
OWNER_TOPIC_KEY_PREFIX = "owner:"

# GMB-11G: where a service in the merged pool comes from (computed, never stored).
SERVICE_SOURCE_GOOGLE = "GOOGLE"
SERVICE_SOURCE_OWNER = "OWNER"
SERVICE_SOURCE_BOTH = "BOTH"
TOPIC_KIND_NONE = "NONE"

# ASCII Unit Separator — never legitimately typed into a Google category
# id or a business-owner-authored service label, so this cannot collide
# the way a printable delimiter (e.g. "::") theoretically could.
_FREE_FORM_KEY_SEP = "\x1f"

# Sorts before every real, tz-aware `created_at` a Postgres timestamptz
# column can hold — used so a candidate that has NEVER been used at this
# location sorts first in the least-recently-used comparison, without a
# separate "never used" branch in the sort key.
_NEVER_USED = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class SelectedTopic:
    """The result of one topic-selection decision — everything
    `GmbPostGenerationService` needs to both drive generation (`text`)
    and persist a reproducible identity record (`kind`/`key`/`label`) on
    the resulting `GmbPostGenerationAttempt` row."""

    text: str | None
    kind: str
    key: str | None
    label: str | None


@dataclass(frozen=True)
class ServiceCandidate:
    """One eligible Google service item, reduced to exactly what
    selection needs: a stable rotation identity (`key`), a human-readable
    label to actually use as the topic (`label`), and which `topic_kind`
    it represents. `description` is the owner's own Google service
    description when GMB-10B-1 persisted one (GMB-11C: passed to
    generation as a grounded business fact, never used for selection)."""

    key: str
    label: str
    kind: str
    description: str | None = None
    # GMB-11G: extra rotation identities of the SAME logical service (the owner
    # key of a Google service the owner also entered) and where it comes from.
    alias_keys: tuple[str, ...] = ()
    source: str = SERVICE_SOURCE_GOOGLE

    @property
    def all_keys(self) -> tuple[str, ...]:
        return (self.key, *self.alias_keys)


@dataclass(frozen=True)
class OwnerServiceItem:
    """GMB-11G: one ACTIVE owner service as topic selection sees it — its
    already-normalised name and optional description only (no ids)."""

    name: str
    description: str | None = None


def owner_topic_key(name: str) -> str:
    """Stable rotation identity of an owner service: its normalised name,
    casefolded. A rename is a new identity; delete + re-add keeps history."""
    return f"{OWNER_TOPIC_KEY_PREFIX}{name.casefold()}"


def free_form_topic_key(category: str, display_name: str) -> str:
    """A free-form Google service item has no stable id of its own
    (unlike `structuredServiceItem.serviceTypeId`) — this reuses the
    exact `(category, display_name)` identity GMB-10B-1's own dedup
    already treats as "this service's identity"
    (`location_service._parse_service_items`'s `dedup_key`), so rotation
    history stays correctly attributed across re-syncs that return the
    same service."""
    return f"{category}{_FREE_FORM_KEY_SEP}{display_name}"


def eligible_service_candidates(service_items: list[dict] | None) -> list[ServiceCandidate]:
    """Reads ONLY the shape GMB-10B-1 actually persists on
    `GmbLocation.service_items` — never re-derives anything from raw
    Google data, never calls Google.

    A `"structured"` item is eligible only when GMB-10B-1 already
    resolved it (`resolved: True` with a non-empty `display_name`) — an
    unresolved `serviceTypeId` is never passed to generation as a topic,
    and its opaque id is never used as a fake display name.

    A `"free_form"` item is eligible whenever it has both a
    `display_name` and a `category` (GMB-10B-1 never persists a
    free-form item without a usable label — see
    `location_service._parse_service_items` — this is a defensive
    re-check, not a new rule).

    Order mirrors `service_items`' own persisted order (itself
    deterministic per sync) — the caller uses this as the final,
    never-used tie-breaker, never randomness.
    """
    candidates: list[ServiceCandidate] = []
    for item in service_items or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        display_name = item.get("display_name")
        if kind == "structured":
            service_type_id = item.get("service_type_id")
            if item.get("resolved") is True and display_name and service_type_id:
                candidates.append(
                    ServiceCandidate(
                        key=service_type_id, label=display_name, kind=TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED,
                        description=_description(item),
                    )
                )
        elif kind == "free_form":
            category = item.get("category")
            if display_name and category:
                candidates.append(
                    ServiceCandidate(
                        key=free_form_topic_key(category, display_name),
                        label=display_name,
                        kind=TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM,
                        description=_description(item),
                    )
                )
        # else: missing/unknown "kind", or a malformed entry -> ignored.
        # Never a fabricated candidate.
    return candidates


def _description(item: dict) -> str | None:
    value = item.get("description")
    return (value.strip() or None) if isinstance(value, str) else None


def select_least_recently_used_service(
    candidates: list[ServiceCandidate], last_used_at: dict[str, datetime]
) -> ServiceCandidate | None:
    """Deterministic least-recently-used selection: the candidate used
    longest ago wins; a candidate never used at all sorts before every
    used one (treated as used at the beginning of time — `_NEVER_USED`).
    Ties (including "multiple candidates never used") break on the
    candidate's own stable `key`, in the order `eligible_service_candidates`
    already returned (itself `service_items`' own persisted order) —
    never randomness, never a model choice, never an SEO/relevance score.
    """
    if not candidates:
        return None
    return min(candidates, key=lambda c: (_effective_last_used(c, last_used_at), c.key))


def _effective_last_used(candidate: ServiceCandidate, last_used_at: dict[str, datetime]) -> datetime:
    """GMB-11G: the LATEST use across every identity of one logical service."""
    return max(last_used_at.get(k, _NEVER_USED) for k in candidate.all_keys)


def merged_service_candidates(
    service_items: list[dict] | None, owner_services: list[OwnerServiceItem] | None
) -> list[ServiceCandidate]:
    """GMB-11G: the one eligible pool — Google candidates (unchanged keys, in
    their persisted order) followed by owner-only candidates (in the given
    order). An owner service whose name equals a Google candidate's label
    case-insensitively merges into that candidate (`BOTH`): Google's key stays
    primary (its history continues), the owner key becomes an alias, and the
    owner's description is preferred. Exact matching only — "Hair Colour" and
    "Hair Coloring" stay two services."""
    google = eligible_service_candidates(service_items)
    by_name: dict[str, int] = {}
    for i, c in enumerate(google):
        by_name.setdefault(c.label.casefold(), i)
    owner_only: list[ServiceCandidate] = []
    seen_owner: set[str] = set()
    for item in owner_services or []:
        folded = item.name.casefold()
        if folded in seen_owner:
            continue
        seen_owner.add(folded)
        if folded in by_name:
            i = by_name[folded]
            g = google[i]
            google[i] = ServiceCandidate(
                key=g.key, label=g.label, kind=g.kind, description=item.description or g.description,
                alias_keys=(*g.alias_keys, owner_topic_key(item.name)), source=SERVICE_SOURCE_BOTH,
            )
        else:
            owner_only.append(ServiceCandidate(
                key=owner_topic_key(item.name), label=item.name, kind=TOPIC_KIND_OWNER_SERVICE,
                description=item.description, source=SERVICE_SOURCE_OWNER,
            ))
    return google + owner_only


def resolve_selected_topic(
    *,
    manual_topic: str | None,
    service_items: list[dict] | None,
    last_used_at: dict[str, datetime],
    owner_services: list[OwnerServiceItem] | None = None,
) -> SelectedTopic:
    """The full 3-tier priority chain, pure and synchronous:

    1. An explicit owner-supplied topic (whitespace-only counts as
       absent — matches this exact function's/`generate()`'s own
       `.strip()` convention for `offer_details`/`event_details`).
       Automatic service/category selection does not run at all.
    2. The least-recently-used eligible service from the merged Google +
       owner pool (GMB-11G, `merged_service_candidates`).
    3. No topic (`TOPIC_KIND_NONE`) — never the business category and
       never a fabricated service/location/offer/promotion (GMB-11C).
       Whether a post may be generated without a topic is the caller's
       decision (`GmbPostGenerationService.generate`), not this function's.
    """
    stripped_manual = (manual_topic or "").strip()
    if stripped_manual:
        return SelectedTopic(text=stripped_manual, kind=TOPIC_KIND_MANUAL, key=None, label=stripped_manual)

    candidates = merged_service_candidates(service_items, owner_services)
    chosen = select_least_recently_used_service(candidates, last_used_at)
    if chosen is not None:
        return SelectedTopic(text=chosen.label, kind=chosen.kind, key=chosen.key, label=chosen.label)

    return SelectedTopic(text=None, kind=TOPIC_KIND_NONE, key=None, label=None)
