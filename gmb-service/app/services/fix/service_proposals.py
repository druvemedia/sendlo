"""GMB-AUTOFIX P3.4 / P3.5: services proposals — what the owner chose, AI descriptions, the stored proposal, the
options the owner chooses against, and the owner's approval.

No Google write, no worker: this module only READS Google (the services list, the profile for grounding facts,
the categories catalogue). It stores a PROPOSED fix row and, on approval (P3.5, routes in
`app/api/v1/service_fixes.py`), records consent only. Nothing executes it: execution is P3.6, the SERVICE_ITEMS
kind is not registered with the executor (it fails closed), and an approval is never scheduled.

Owner decisions (2026-11-25) this enforces:
- Candidates come only from the owner: catalogue services the owner selected (eligibility checked against the
  location's own categories — unknown means refused) and custom services the owner NAMED, each with a category the
  owner explicitly confirmed. AI never produces, rewrites or even sees a field it could use for a name: it returns
  descriptions keyed to the owner's items, and nothing else is read from its answer.
- AI writes descriptions only, from Google's and the owner's facts. Every candidate — AI, retried AI and the
  deterministic template fallback alike — passes the P3.3 validator before it is used; nothing bypasses it.
- One services proposal that asks for ANY AI description takes exactly one unit of the existing monthly AI quota
  (`gmb_fix_proposals_per_location_per_month`, shared with P2), reserved under the location row lock in the same
  transaction as the row and BEFORE the provider is called — the existing P2 policy, under which every provider
  call counts and a generation failure does not refund the unit. Requests refused before that point (flag off,
  ownership, eligibility, validation, changed Google list, quota full, no paid plan) never take a unit. A proposal
  whose descriptions are all owner-written takes none. Retries inside one proposal are part of that one unit.
- At most 10 additions (enforced here and again by the validator and the merge).
- The proposal is pinned to the full-list fingerprint of the Google list the owner was looking at: if Google's list
  differs when the proposal is created, nothing is proposed (the owner reloads); it is never silently rebased.
"""

from __future__ import annotations

import enum
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from app.models.gmb_audit_fix import (
    ACTOR_OWNER,
    ACTOR_SYSTEM,
    APPROVED,
    FAILED,
    FIX_KIND_SERVICE_ITEMS,
    GENERATING,
    PROPOSED,
    SOURCE_AI,
    SOURCE_OWNER,
    STALE,
    GmbAuditFix,
)
from app.services.audit.catalog import CATALOG_BY_ID
from app.services.fix.description import FactsUnavailable, normalize, validation_facts
from app.services.fix.entitlement import require_paid_plan
from app.services.fix.resource_key import ResourceKey, key_columns
from app.services.fix.service import FactsUnavailableException, _conflict
from app.services.fix.service_merge import (
    MAX_NEW_SERVICES,
    DescriptionFill,
    MergeRejected,
    NewCatalogueService,
    NewCustomService,
    Refusal,
    ServicesChange,
    WriteRefused,
    baseline,
    merge,
)
from app.services.fix.service_validation import (
    CUSTOM_DESCRIPTION_MAX,
    FREE_FORM,
    STRUCTURED,
    STRUCTURED_DESCRIPTION_MAX,
    ServicesFacts,
    catalogue_from_categories,
    existing_services,
    known_places_from,
    validate_services_change,
)
from app.services.google_client import GoogleAuthExpiredError, GoogleBusinessProfileClient
from app.services.location_service import _bare_location_resource
from sendlo_shared.exceptions import AppException, ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fix_services")

SERVICES_PROMPT_VERSION = "fix-services-1"
#: P3.5: the services consent (decision 5). Never satisfied by the P2 description consent.
SERVICES_CONSENT_TEXT_VERSION = "fix-services-consent-1"
SERVICES_CONSENT_TEXT = (
    "I approve these changes to my Google Business Profile services. Google replaces the whole services list "
    "whenever it is updated, so Sendlo will send back every service already on my profile exactly as it is, and "
    "add only the services and descriptions I approved here. Nothing is sent until Sendlo checks that my services "
    "on Google are still the ones shown here; if they changed, nothing is sent and I'll need to review a new "
    "proposal."
)
PAYLOAD_VERSION = 1
#: AI runs per proposal (each run may itself try the configured provider chain, bounded by its chain timeout).
MAX_AI_ATTEMPTS = 2
#: The Action Center checks whose fix is publishing services (the catalogue's own `GOOGLE_SERVICES_WRITE` marker).
SERVICES_CHECKS = frozenset(cid for cid, spec in CATALOG_BY_ID.items() if spec.sendlo_action == "GOOGLE_SERVICES_WRITE")


# =========================================================================================== the owner's selection
class Describe(enum.Enum):
    """`description=Describe.AI`: the owner asks Sendlo to write this description."""

    AI = "ai"


@dataclass(frozen=True)
class CatalogueChoice:
    service_type_id: str
    description: str | Describe | None = None  # owner text, AI, or none


@dataclass(frozen=True)
class CustomChoice:
    display_name: str  # typed by the owner — the only source of a custom name
    category: str
    category_confirmed: bool  # the owner explicitly confirmed the category (the primary is only a suggestion)
    description: str | Describe | None = None


@dataclass(frozen=True)
class FillChoice:
    index: int  # position in the list identified by `base_fingerprint`
    description: str | Describe  # a fill always has a description


@dataclass(frozen=True)
class ServicesSelection:
    base_fingerprint: str  # the full-list fingerprint of the Google list the owner was looking at
    catalogue: tuple[CatalogueChoice, ...] = ()
    custom: tuple[CustomChoice, ...] = ()
    fills: tuple[FillChoice, ...] = ()

    @property
    def wants_ai(self) -> bool:
        return any(c.description is Describe.AI for c in (*self.catalogue, *self.custom, *self.fills))


class ServicesChangeInvalidException(ValidationException):
    error_code = "SERVICES_CHANGE_INVALID"


# =========================================================================================== stored payload
def _source_of(description) -> str:
    return "ai" if description is Describe.AI else "owner" if isinstance(description, str) else "none"


def payload_to_change(payload: dict) -> ServicesChange:
    """The `ServicesChange` a stored proposal describes (what P3.5 approves and P3.6 merges)."""
    additions = []
    for a in payload["additions"]:
        if a["type"] == "catalogue":
            additions.append(NewCatalogueService(a["service_type_id"], a["description"]))
        else:
            additions.append(NewCustomService(a["category"], a["display_name"], a["description"], a.get("language_code")))
    fills = tuple(DescriptionFill(f["index"], f["description"]) for f in payload["fills"])
    return ServicesChange(additions=tuple(additions), fills=fills)


def _payload(*, base_fingerprint: str, change: ServicesChange, sources: dict[str, str], unfilled: list[dict],
             undescribed: list[int]) -> dict:
    additions = []
    for i, a in enumerate(change.additions):
        if isinstance(a, NewCatalogueService):
            additions.append({"type": "catalogue", "service_type_id": a.service_type_id, "description": a.description,
                              "description_source": sources.get(f"a{i}", "none")})
        else:
            additions.append({"type": "custom", "category": a.category, "display_name": a.display_name,
                              "description": a.description, "language_code": a.language_code,
                              "description_source": sources.get(f"a{i}", "none")})
    fills = [{"index": f.index, "description": f.description, "description_source": sources.get(f"f{j}", "owner")}
             for j, f in enumerate(change.fills)]
    return {"v": PAYLOAD_VERSION, "base_fingerprint": base_fingerprint, "additions": additions, "fills": fills,
            "unfilled": unfilled, "undescribed": undescribed}


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def proposal_hash(stored: str | None) -> str | None:
    """SHA-256 of a stored services payload exactly as stored — what the owner echoes back to approve that exact
    proposal, and what `approved_value_hash` records (P3.6's kind must hash `approved_value` the same way)."""
    return hashlib.sha256(stored.encode("utf-8")).hexdigest() if isinstance(stored, str) else None


# =========================================================================================== description generation
@dataclass(frozen=True)
class DescriptionRequest:
    """One description the owner asked Sendlo to write. `change` is the single-item change used to validate a
    candidate through the public P3.3 entry point (its description is replaced by the candidate)."""

    key: str
    kind: str  # STRUCTURED or FREE_FORM
    service_name: str | None
    max_characters: int
    change_for: object  # callable(text) -> ServicesChange


@dataclass
class DescriptionsOutcome:
    descriptions: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)  # key -> "ai" | "template"
    unresolved: list[str] = field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    ai_attempts: int = 0
    validation_codes: list[str] = field(default_factory=list)


SERVICE_DESCRIPTIONS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["descriptions"],
    "properties": {"descriptions": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["key", "description"],
        "properties": {"key": {"type": "string"}, "description": {"type": "string"}}}}},
}

_SYSTEM = (
    "You write short descriptions of services on a local business's Google Business Profile, in the business's own "
    "voice.\n"
    "Each item in `services` is a service the business already chose and named. Write a description for each one, "
    "returned under its `key`. Never rename a service, never suggest or add another service, and never include a "
    "service name that is not given to you.\n"
    "Use ONLY the facts in the JSON input. Never invent capabilities, credentials (licences, certifications, "
    "insurance, warranties, expertise, experience), years, numbers, prices, places, guarantees or claims. If a fact "
    "is not in the input, leave it out.\n"
    "Rules:\n"
    "1. Plain text, one or two short sentences, at most `max_characters` characters for that item.\n"
    "2. Say what the service is, for this business. Mention only places listed in `places`.\n"
    "3. No links, web addresses, phone numbers, email addresses, HTML or emoji. No requests to call, message or "
    "book.\n"
    "4. No promotions, prices, fees, discounts or offers. No superlatives ('best', 'finest', 'top quality', "
    "'unbeatable'), no claims about customers, no rankings, no guarantees.\n"
    "5. Write in the language given by `language` (default English). Follow `brand_tone` and `brand_instructions` "
    "when given; never mention anything in `forbidden_topics`.\n"
    'Reply with JSON only: {"descriptions": [{"key": "...", "description": "..."}]}'
)


def build_messages(requests: list[DescriptionRequest], facts: ServicesFacts) -> tuple[str, str]:
    g = facts.grounding
    payload = {
        "business_name": g.business_name,
        "categories": list(g.categories),
        "places": list(facts.known_places),
        "language": g.language or "en",
        "owner_context": {"category": g.context_category, "description": g.context_description,
                          "brand_tone": g.brand_tone, "brand_instructions": g.brand_instructions},
        "owner_services": list(g.owner_services),
        "forbidden_topics": list(g.forbidden_topics),
        "services": [{"key": r.key, "service": r.service_name, "max_characters": r.max_characters} for r in requests],
    }
    return _SYSTEM, json.dumps(payload, ensure_ascii=False)


def template_service_description(service_name: str | None, facts: ServicesFacts) -> str | None:
    """Deterministic fallback from approved facts only: the service, the business name, the locality. Still
    validated like any other candidate; None when there is no name to describe."""
    if not service_name:
        return None
    g = facts.grounding
    text = f"{service_name} from {g.business_name}" if g.business_name else service_name
    if g.locality:
        text += f" in {g.locality}"
    return text + "."


def description_issues(request: DescriptionRequest, text: str | None, facts: ServicesFacts) -> list[str]:
    """P3.3's verdict on one candidate description (only the description issues of its single-item change)."""
    if not isinstance(text, str):
        return ["invalid"]
    result = validate_services_change(request.change_for(text), facts)
    return [i.code for i in result.issues if i.field == "description"]


class ServiceDescriptionGenerator:
    """Writes the requested descriptions: AI (bounded retries for what fails), then the template for whatever is
    still missing. Every accepted text has passed P3.3. Never raises for a provider problem."""

    def __init__(self, *, settings, router_factory=None) -> None:
        self._settings = settings
        self._router_factory = router_factory

    async def _router(self):
        if self._router_factory is not None:
            return await self._router_factory()
        from app.services.ai.post_provider_config import build_router, has_usable_provider

        if not await has_usable_provider(self._settings):
            return None
        return await build_router(self._settings, per_provider_seconds=self._settings.gmb_fix_ai_provider_timeout_seconds,
                                  chain_seconds=self._settings.gmb_fix_ai_chain_timeout_seconds)

    def _accept(self, out: DescriptionsOutcome, request: DescriptionRequest, text, facts, source: str) -> bool:
        candidate = normalize(text) if isinstance(text, str) else None
        codes = description_issues(request, candidate, facts)
        if codes:
            out.validation_codes.extend(codes)
            return False
        out.descriptions[request.key], out.sources[request.key] = candidate, source
        return True

    async def generate(self, requests: list[DescriptionRequest], facts: ServicesFacts) -> DescriptionsOutcome:
        out = DescriptionsOutcome()
        remaining = list(requests)
        if self._settings.gmb_fix_ai_provider == "remote" and remaining:
            remaining = await self._ai(remaining, facts, out)
        for request in remaining:  # template fallback, validated like everything else
            text = template_service_description(request.service_name, facts)
            if text is None or not self._accept(out, request, text, facts, "template"):
                out.unresolved.append(request.key)
        if out.provider is None:
            out.provider, out.model = "template", "template"
        return out

    async def _ai(self, remaining: list[DescriptionRequest], facts: ServicesFacts, out: DescriptionsOutcome):
        try:
            router = await self._router()
        except Exception:  # noqa: BLE001 - provider config unavailable: fall back, never crash
            logger.warning("gmb_fix_services.ai_config_unavailable")
            return remaining
        if router is None:
            return remaining
        from sendlo_ai import AIOutputRejected, ProviderError

        def _well_formed(res) -> None:
            # Only the SHAPE is enforced here (so a malformed answer moves on to the next provider); each
            # description is judged by P3.3 afterwards, so one bad item never discards the good ones.
            if res.finish_reason == "length":
                raise AIOutputRejected(malformed=True, reason="truncated_output")
            parsed = res.parsed
            items = parsed.get("descriptions") if isinstance(parsed, dict) else None
            if not isinstance(items, list) or not all(isinstance(i, dict) and isinstance(i.get("key"), str)
                                                      and isinstance(i.get("description"), str) for i in items):
                raise AIOutputRejected(malformed=True, reason="malformed_output")

        while remaining and out.ai_attempts < MAX_AI_ATTEMPTS:
            out.ai_attempts += 1
            system, user = build_messages(remaining, facts)
            try:
                rr = await router.run(system=system, user=user, max_output_tokens=self._settings.gmb_fix_ai_max_output_tokens,
                                      json_schema=SERVICE_DESCRIPTIONS_SCHEMA, validate=_well_formed,
                                      log_context={"capability": "gmb_fix_services"})
            except ProviderError as exc:
                logger.warning("gmb_fix_services.ai_failed", extra={"reason": str(getattr(exc.kind, "value", exc.kind))})
                break
            except Exception:  # noqa: BLE001
                logger.exception("gmb_fix_services.ai_unexpected_error")
                break
            res = rr.result
            out.provider, out.model = rr.provider, res.model or rr.model
            out.prompt_tokens = (out.prompt_tokens or 0) + (res.prompt_tokens or 0)
            out.completion_tokens = (out.completion_tokens or 0) + (res.completion_tokens or 0)
            # Only descriptions for the keys we asked about, first answer per key; nothing else is read.
            answers: dict[str, str] = {}
            for item in res.parsed["descriptions"]:
                answers.setdefault(item["key"], item["description"])
            still = []
            for request in remaining:
                if not self._accept(out, request, answers.get(request.key), facts, "ai"):
                    still.append(request)
            remaining = still
        return remaining


def build_services_facts(*, profile, categories, state, typed_names: tuple[str, ...], context,
                         owner_services) -> ServicesFacts:
    """THE facts a services change is validated against — at proposal, at approval (P3.5) and immediately before
    the write (P3.6), so the same change gets the same verdict everywhere. `profile` is a fresh
    `get_location_profile` answer (raises `FactsUnavailable` when unusable); `categories` a fresh
    `get_categories` answer, or None when it couldn't be read (catalogue eligibility then fails closed);
    `typed_names` the custom names the owner typed for this proposal."""
    current = normalize(((profile or {}).get("profile") or {}).get("description") if isinstance(profile, dict) else "")
    grounding = validation_facts(profile, before_value=current, context=context, owner_services=owner_services)
    eligible, names = catalogue_from_categories(categories, state.category_names)
    owner_names = tuple(s.name for s in owner_services if getattr(s, "name", None))
    return ServicesFacts(location_categories=state.category_names, eligible_service_types=eligible,
                         service_type_names=names, owner_entered_names=owner_names + tuple(typed_names),
                         existing=existing_services(state.items, names), known_places=known_places_from(profile),
                         grounding=grounding)


# =========================================================================================== the proposal service
class GmbServicesFixService:
    """Creates services proposals. Composes the P2 fix service (`app.services.fix.service.GmbAuditFixService`) to
    reuse — unchanged — its ownership / eligibility / restriction checks, its Google profile read and its quota
    reservation (one location row lock for every kind of fix)."""

    def __init__(self, *, p2_service, generator: ServiceDescriptionGenerator | None = None) -> None:
        self._p2 = p2_service
        self._s = p2_service._settings
        self._generator = generator or ServiceDescriptionGenerator(settings=self._s)

    def _require_enabled(self) -> None:
        # Fails closed: only an explicit True enables services fixes; GMB_FIX_ENABLED never does.
        if getattr(self._s, "gmb_services_fix_enabled", None) is not True:
            raise _conflict("Fixing your Google services from Sendlo isn't switched on yet.", "SERVICES_FIX_DISABLED")

    async def _google_call(self, account, fn):
        token = await self._p2._oauth.get_valid_access_token(account)
        try:
            return await fn(token)
        except GoogleAuthExpiredError:
            return await fn(await self._p2._oauth.force_refresh_access_token(account))

    @staticmethod
    def _refused(refused: WriteRefused) -> AppException:
        if refused.reason is Refusal.NOT_EDITABLE:
            return _conflict("Google doesn't allow this profile's services to be changed.", "SERVICES_NOT_EDITABLE")
        if refused.reason is Refusal.EDITABILITY_UNKNOWN:
            return _conflict("Google didn't confirm that this profile's services can be changed. Try again later.",
                             "SERVICES_EDITABILITY_UNKNOWN")
        return FactsUnavailableException()

    def _check_selection(self, selection) -> None:
        if (not isinstance(selection, ServicesSelection) or not isinstance(selection.base_fingerprint, str)
                or not all(isinstance(c, CatalogueChoice) for c in selection.catalogue)
                or not all(isinstance(c, CustomChoice) for c in selection.custom)):
            raise ServicesChangeInvalidException("The services change could not be read.",
                                                 errors=[{"code": "change_invalid", "field": "change"}])
        if not (selection.catalogue or selection.custom or selection.fills):
            raise ServicesChangeInvalidException("Add at least one service or description.",
                                                 errors=[{"code": "change_empty", "field": "change"}])
        if len(selection.catalogue) + len(selection.custom) > MAX_NEW_SERVICES:
            raise ServicesChangeInvalidException(
                f"Add at most {MAX_NEW_SERVICES} new services at a time.",
                errors=[{"code": "too_many_additions", "field": "additions"}])
        unconfirmed = [i for i, c in enumerate(selection.custom)
                       if not isinstance(c, CustomChoice) or c.category_confirmed is not True]
        if unconfirmed:
            raise ServicesChangeInvalidException(
                "Confirm the category for each service you named.",
                errors=[{"code": "category_not_confirmed", "field": "category", "target": f"custom[{i}]"}
                        for i in unconfirmed])
        for fill in selection.fills:
            if not isinstance(fill, FillChoice) or fill.description is None:
                raise ServicesChangeInvalidException("Each description to add needs text or a request to write it.",
                                                     errors=[{"code": "fill_invalid", "field": "description"}])

    async def _facts(self, *, account, location, state, typed_names: tuple[str, ...]) -> ServicesFacts:
        profile = await self._p2._read_google(account=account, location=location)
        try:
            categories = await self._google_call(account, lambda t: self._p2._google.get_categories(
                access_token=t, category_names=list(state.category_names), language_code=state.language_code or "en"))
        except ExternalServiceException:
            categories = None  # eligibility unknown -> catalogue choices fail closed in the validator
        try:
            return build_services_facts(
                profile=profile, categories=categories, state=state, typed_names=typed_names,
                context=await self._p2._contexts.get_by_location_id(location.id),
                owner_services=await self._p2._owner_services.list_active_for_location(location.id))
        except FactsUnavailable:
            raise FactsUnavailableException() from None

    @staticmethod
    def _requests(selection: ServicesSelection, facts: ServicesFacts, language: str | None):
        """The change with owner texts (AI-requested descriptions left empty) and the AI requests."""
        additions, requests = [], []
        for c in selection.catalogue:
            additions.append(NewCatalogueService(c.service_type_id, c.description if isinstance(c.description, str) else None))
        for c in selection.custom:
            additions.append(NewCustomService(c.category, c.display_name,
                                              c.description if isinstance(c.description, str) else None, language))
        for i, choice in enumerate((*selection.catalogue, *selection.custom)):
            if choice.description is not Describe.AI:
                continue
            if isinstance(choice, CatalogueChoice):
                tid = choice.service_type_id
                requests.append(DescriptionRequest(
                    f"a{i}", STRUCTURED, facts.service_type_names.get(tid), STRUCTURED_DESCRIPTION_MAX,
                    lambda text, tid=tid: ServicesChange(additions=(NewCatalogueService(tid, text),))))
            else:
                requests.append(DescriptionRequest(
                    f"a{i}", FREE_FORM, choice.display_name, CUSTOM_DESCRIPTION_MAX,
                    lambda text, c=choice: ServicesChange(additions=(NewCustomService(c.category, c.display_name, text,
                                                                                      language),))))
        fills = []
        for j, f in enumerate(selection.fills):
            if f.description is Describe.AI:
                existing = facts.existing[f.index] if isinstance(f.index, int) and 0 <= f.index < len(facts.existing) else None
                kind = existing.kind if existing else None
                requests.append(DescriptionRequest(
                    f"f{j}", kind or STRUCTURED, existing.name if existing else None,
                    STRUCTURED_DESCRIPTION_MAX if kind == STRUCTURED else CUSTOM_DESCRIPTION_MAX,
                    lambda text, idx=f.index: ServicesChange(fills=(DescriptionFill(idx, text),))))
            fills.append(f)
        return additions, fills, requests

    async def propose(self, *, user_id: uuid.UUID, action_id: uuid.UUID, selection: ServicesSelection,
                      idempotency_key: str | None = None) -> GmbAuditFix:
        p2 = self._p2
        self._require_enabled()
        # GMB-AUTOFIX M2.1: no new proposal without a valid resource-key configuration (existing refusal code).
        disabled = {"code": "SERVICES_FIX_DISABLED",
                    "message": "Fixing your Google services from Sendlo isn't switched on yet."}
        keyring = p2._require_resource_keys(**disabled)
        self._check_selection(selection)
        action = await p2._actions.get_owned(action_id=action_id, user_id=user_id)
        if action is None:
            raise NotFoundException("Action not found")
        now = datetime.now(timezone.utc)
        location, account = await p2._eligible_location(user_id=user_id, location_id=action.gmb_location_id, now=now)
        resource_key = p2._location_key(keyring, location)  # M2.3: before any Google call
        if idempotency_key:
            existing = await p2._fixes.get_by_idempotency(user_id=user_id, key=idempotency_key)
            if existing is not None:
                if existing.action_id != action_id:
                    raise _conflict("This idempotency key was already used for another request.", "IDEMPOTENCY_KEY_REUSED")
                # M2.3: the original proposal, unchanged, and only while it describes the current Google profile.
                p2._require_same_identity(keyring, existing, location, **disabled)
                return await p2.get(user_id=user_id, fix_id=existing.id)
        if action.check_id not in SERVICES_CHECKS:
            raise _conflict("Sendlo can't fix this item's services.", "FIX_NOT_AVAILABLE")
        if action.verification == "VERIFIED_FIXED" or action.status == "DISMISSED":
            raise _conflict("This item is closed.", "FIX_NOT_AVAILABLE")
        await p2._require_not_restricted(user_id)
        if selection.wants_ai:
            if self._s.gmb_fix_ai_provider == "none":
                raise _conflict("AI descriptions are not available right now. You can write them yourself.",
                                "AI_UNAVAILABLE")
            await require_paid_plan(p2._redis, user_id)
        active = await p2._fixes.get_active_for_action(action.id)
        if active is not None:
            raise _conflict("A fix for this item is already in progress.", "FIX_ALREADY_ACTIVE", fix_id=str(active.id))

        bare = _bare_location_resource(location.google_location_resource)
        raw = await self._google_call(account, lambda t: p2._google.get_location_services(access_token=t,
                                                                                           location_resource=bare))
        try:
            base = baseline(raw)
        except WriteRefused as refused:
            raise self._refused(refused) from None
        if base.fingerprint != selection.base_fingerprint:
            # The owner chose against a different list: never rebase their choices silently.
            raise _conflict("Your services on Google changed since you opened this page. Reload and choose again.",
                            "SERVICES_CHANGED")
        typed = tuple(c.display_name for c in selection.custom if isinstance(c.display_name, str))
        facts = await self._facts(account=account, location=location, state=base.state, typed_names=typed)
        additions, fills, requests = self._requests(selection, facts, base.state.language_code)

        # Everything except the AI-requested texts is validated BEFORE any quota unit is taken. AI-requested fills
        # carry a placeholder so their target is checked; description issues of AI-requested items are ignored here.
        ai_keys = {r.key for r in requests}
        probe = ServicesChange(additions=tuple(additions), fills=tuple(
            DescriptionFill(f.index, "Placeholder." if f.description is Describe.AI else f.description) for f in fills))
        issues = [i for i in validate_services_change(probe, facts).issues
                  if not (i.field == "description" and _key_of(i.target) in ai_keys)]
        if issues:
            raise ServicesChangeInvalidException("Some services don't meet Google's or Sendlo's rules.",
                                                 errors=[{"code": i.code, "target": i.target, "field": i.field}
                                                         for i in issues])
        try:
            merge(base.state, probe)
        except MergeRejected as rejected:
            raise ServicesChangeInvalidException("These services can't be added to your profile as they are.",
                                                 errors=[{"code": rejected.code, "field": "change"}]) from None

        fix = self._new_fix(user_id=user_id, action=action, location_id=location.id, now=now,
                            source=SOURCE_AI if requests else SOURCE_OWNER, before_items=base.state.items,
                            fingerprint=base.fingerprint, idempotency_key=idempotency_key, resource_key=resource_key)
        if not requests:
            change = ServicesChange(additions=tuple(additions), fills=tuple(DescriptionFill(f.index, f.description)
                                                                            for f in fills))
            fix.proposed_value = _canonical(_payload(base_fingerprint=base.fingerprint, change=change,
                                                     sources={}, unfilled=[], undescribed=[]))
            await p2._insert(fix, actor=ACTOR_OWNER, code="owner_services")
            await p2._db.commit()
            return fix

        await p2._reserve_and_insert(fix, location_id=location.id, now=now)  # quota: atomic, one unit
        await p2._db.commit()  # the unit is spent from here on, whatever the provider does (P2 policy)
        outcome = await self._generator.generate(requests, facts)
        await self._finish_generation(fix, outcome, additions=additions, fills=fills, base=base, facts=facts)
        return fix

    def _new_fix(self, *, user_id, action, location_id, now, source, before_items, fingerprint, idempotency_key,
                 resource_key: ResourceKey):
        s = self._s
        return GmbAuditFix(
            **key_columns(resource_key),  # M2.3: key + version, together, from the row's creation on
            id=uuid.uuid4(), user_id=user_id, gmb_location_id=location_id, action_id=action.id,
            source_audit_id=action.last_audit_id, check_id=action.check_id, fix_kind=FIX_KIND_SERVICE_ITEMS,
            status=GENERATING if source == SOURCE_AI else PROPOSED, version=1, proposal_source=source,
            ai_requested_at=now if source == SOURCE_AI else None,
            prompt_version=SERVICES_PROMPT_VERSION if source == SOURCE_AI else None,
            update_mask=GoogleBusinessProfileClient.SERVICE_ITEMS_UPDATE_MASK,
            # Google's list exactly as read (Content: cleared by the same 30-day retention sweep as P2), and its
            # full-list fingerprint — what P3.5 approves against and P3.6 compares immediately before writing.
            before_value=_canonical(list(before_items)), before_hash=fingerprint,
            idempotency_key=idempotency_key, attempt_count=0,
            proposal_expires_at=now + timedelta(days=s.gmb_fix_proposal_max_age_days),
            content_expires_at=now + timedelta(days=s.gmb_fix_content_retention_days),
            metadata_expires_at=now + timedelta(days=s.gmb_fix_metadata_retention_days),
            created_at=now, updated_at=now,
        )

    async def _finish_generation(self, fix, outcome: DescriptionsOutcome, *, additions, fills, base, facts) -> None:
        p2 = self._p2
        now = datetime.now(timezone.utc)
        fix.ai_provider, fix.ai_model = outcome.provider, outcome.model
        fix.prompt_tokens, fix.completion_tokens = outcome.prompt_tokens, outcome.completion_tokens
        fix.validation_codes = sorted(set(outcome.validation_codes)) or None
        sources: dict[str, str] = {}
        final_additions, undescribed = [], []
        for i, a in enumerate(additions):
            key = f"a{i}"
            if key in outcome.descriptions:
                sources[key] = outcome.sources[key]
                a = (NewCatalogueService(a.service_type_id, outcome.descriptions[key]) if isinstance(a, NewCatalogueService)
                     else NewCustomService(a.category, a.display_name, outcome.descriptions[key], a.language_code))
            elif key in outcome.unresolved:
                undescribed.append(i)  # still proposed, without a description; the owner sees it before approving
            elif a.description is not None:
                sources[key] = "owner"
            final_additions.append(a)
        final_fills, unfilled = [], []
        for j, f in enumerate(fills):
            key = f"f{j}"
            if f.description is Describe.AI:
                if key in outcome.descriptions:
                    sources[key] = outcome.sources[key]
                    final_fills.append(DescriptionFill(f.index, outcome.descriptions[key]))
                else:
                    unfilled.append({"index": f.index, "reason": "description_unavailable"})  # reported, not dropped silently
            else:
                sources[key] = "owner"
                final_fills.append(DescriptionFill(f.index, f.description))
        change = ServicesChange(additions=tuple(final_additions), fills=tuple(final_fills))
        failure = None
        if not change.additions and not change.fills:
            failure = "nothing_to_propose"
        else:
            result = validate_services_change(change, facts)  # the final change, as a whole, with no exceptions
            if not result.ok:
                failure = "validation_failed"
                fix.validation_codes = sorted(set((fix.validation_codes or []) + list(result.codes)))
            else:
                try:
                    merge(base.state, change)
                except MergeRejected:
                    failure = "merge_rejected"
        if failure:
            fix.failure_code, fix.failure_retryable, fix.completed_at = failure, False, now
            await p2._fixes.transition(fix, to=FAILED, actor=ACTOR_SYSTEM, code=failure, now=now)
        else:
            fix.proposed_value = _canonical(_payload(base_fingerprint=base.fingerprint, change=change, sources=sources,
                                                     unfilled=unfilled, undescribed=undescribed))
            await p2._fixes.transition(fix, to=PROPOSED, actor=ACTOR_SYSTEM, code="ai_proposed", now=now)
        await p2._db.commit()


    # ------------------------------------------------------------------ P3.5: options and approval
    async def is_replay(self, *, user_id: uuid.UUID, idempotency_key: str | None) -> bool:
        """Whether `propose` with this key would return an earlier proposal (so the API can answer 200, not 201)."""
        if not idempotency_key:
            return False
        return await self._p2._fixes.get_by_idempotency(user_id=user_id, key=idempotency_key) is not None

    async def quota(self, location_id: uuid.UUID):
        """The location's shared monthly AI quota (the same one P2 reports)."""
        return await self._p2.quota(location_id)

    async def options(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> dict:
        """What the owner chooses against: Google's current services, the list's fingerprint, editability, the
        location's categories and the catalogue services eligible for them. READS Google only."""
        p2 = self._p2
        self._require_enabled()
        now = datetime.now(timezone.utc)
        location, account = await p2._eligible_location(user_id=user_id, location_id=location_id, now=now)
        await p2._require_not_restricted(user_id)
        bare = _bare_location_resource(location.google_location_resource)
        raw = await self._google_call(account, lambda t: p2._google.get_location_services(access_token=t,
                                                                                           location_resource=bare))
        try:
            base = baseline(raw)
        except WriteRefused as refused:
            raise self._refused(refused) from None
        try:
            categories = await self._google_call(account, lambda t: p2._google.get_categories(
                access_token=t, category_names=list(base.state.category_names),
                language_code=base.state.language_code or "en"))
        except ExternalServiceException:
            categories = None
        eligible, names = catalogue_from_categories(categories, base.state.category_names)
        on_profile = {(i.get("structuredServiceItem") or {}).get("serviceTypeId") for i in base.state.items}
        catalogue = None
        if eligible is not None:
            catalogue = [{"service_type_id": tid, "display_name": names.get(tid), "category": cat,
                          "already_on_profile": tid in on_profile}
                         for cat in base.state.category_names if cat in eligible for tid in sorted(eligible[cat])]
        return {
            "fingerprint": base.fingerprint,
            "services": current_rows(base.state.items, names),
            "categories": [{"name": c, "primary": c == base.state.primary_category} for c in base.state.category_names],
            "catalogue": catalogue,  # None: Google's catalogue couldn't be read — catalogue choices will be refused
            "catalogue_complete": eligible is not None and all(c in eligible for c in base.state.category_names),
            "limits": {"max_new_services": MAX_NEW_SERVICES, "custom_name": 140,
                       "structured_description": STRUCTURED_DESCRIPTION_MAX, "custom_description": CUSTOM_DESCRIPTION_MAX},
        }

    async def approve(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, expected_version: int | None,
                      approved_fingerprint: str | None, approved_proposal_hash: str | None,
                      consent: bool | None) -> GmbAuditFix:
        """Records the owner's consent to this exact proposal against this exact Google list — nothing else.
        It never calls the Google write, the executor or the worker, and leaves `next_attempt_at` empty so no
        worker can claim the fix before services execution exists (P3.6).

        Atomic: the owner's row is locked (FOR UPDATE) for the whole decision, so of two concurrent approvals the
        second waits, then sees the fix is no longer PROPOSED (409). A replay with the same version is refused the
        same way."""
        p2 = self._p2
        self._require_enabled()
        if consent is not True:
            raise ValidationException("Confirm that Sendlo may update your Google services as shown.",
                                      errors=[{"field": "consent", "code": "CONSENT_REQUIRED"}])
        if expected_version is None or not approved_fingerprint or not approved_proposal_hash:
            raise ValidationException("The version, services list and proposal you approved are required.",
                                      errors=[{"field": "expected_version", "code": "APPROVAL_INCOMPLETE"}])
        fix = await p2.get(user_id=user_id, fix_id=fix_id, lock=True)  # 404 for anything not the caller's
        if fix.fix_kind != FIX_KIND_SERVICE_ITEMS:
            raise _conflict("This fix isn't a services fix.", "FIX_KIND_MISMATCH")
        if expected_version != fix.version:
            raise _conflict("This fix was changed elsewhere. Reload it and try again.", "VERSION_CONFLICT",
                            current_version=fix.version)
        if fix.status != PROPOSED:
            raise _conflict("Only a proposal waiting for your approval can be approved.", "INVALID_STATUS_TRANSITION",
                            status=fix.status)
        now = datetime.now(timezone.utc)
        p2._check_not_expired(fix, now)
        if approved_fingerprint.lower() != fix.before_hash or not fix.proposed_value:
            raise _conflict("These aren't the services this proposal was made for. Reload it.", "FINGERPRINT_MISMATCH")
        if approved_proposal_hash.lower() != proposal_hash(fix.proposed_value):
            raise _conflict("The proposal changed since you reviewed it. Review it again before approving.",
                            "VALUE_CHANGED")
        location, account = await p2._eligible_location(user_id=user_id, location_id=fix.gmb_location_id, now=now)
        await p2._require_not_restricted(user_id)
        await require_paid_plan(p2._redis, user_id)

        bare = _bare_location_resource(location.google_location_resource)
        raw = await self._google_call(account, lambda t: p2._google.get_location_services(access_token=t,
                                                                                           location_resource=bare))
        try:
            base = baseline(raw)
        except WriteRefused as refused:
            raise self._refused(refused) from None
        if base.fingerprint != fix.before_hash:
            # Google's list moved since the proposal: this approval can never be honoured. Record it and stop.
            fix.failure_code, fix.next_attempt_at = "google_value_changed", None
            await p2._fixes.transition(fix, to=STALE, actor=ACTOR_SYSTEM, code="services_changed_before_approval",
                                       now=now)
            await p2._db.commit()
            raise _conflict("Your services on Google changed since this proposal was made. Nothing was approved; "
                            "create a new proposal.", "SERVICES_CHANGED", status=STALE)
        change = payload_to_change(json.loads(fix.proposed_value))
        # The custom names in the approved proposal are the ones the owner typed when proposing.
        typed = tuple(a.display_name for a in change.additions if isinstance(a, NewCustomService))
        facts = await self._facts(account=account, location=location, state=base.state, typed_names=typed)
        result = validate_services_change(change, facts)
        if not result.ok:
            raise ServicesChangeInvalidException("Some services no longer meet Google's or Sendlo's rules.",
                                                 errors=[{"code": i.code, "target": i.target, "field": i.field}
                                                         for i in result.issues])
        try:
            merge(base.state, change)
        except MergeRejected as rejected:
            raise ServicesChangeInvalidException("These services can't be added to your profile as they are.",
                                                 errors=[{"code": rejected.code, "field": "change"}]) from None
        fix.approved_value = fix.proposed_value
        fix.approved_value_hash = proposal_hash(fix.approved_value)
        fix.approved_by, fix.approved_at, fix.consent_text_version = user_id, now, SERVICES_CONSENT_TEXT_VERSION
        fix.next_attempt_at, fix.attempt_count = None, 0  # not schedulable: services execution is P3.6
        await p2._fixes.transition(fix, to=APPROVED, actor=ACTOR_OWNER, code="owner_services_consent", now=now)
        await p2._db.commit()
        return fix


def current_rows(items, service_type_names: dict[str, str]) -> list[dict]:
    """Google's services as rows an owner can read (position, kind, name, category, description, price shown). No
    raw item is exposed; prices are reported only as present or not (Sendlo never changes them)."""
    rows = []
    for position, item in enumerate(items):
        structured, free_form = item.get("structuredServiceItem"), item.get("freeFormServiceItem")
        if isinstance(structured, dict) and free_form is None:
            tid = structured.get("serviceTypeId")
            rows.append({"position": position, "kind": "catalogue", "service_type_id": tid,
                         "name": service_type_names.get(tid) if isinstance(tid, str) else None, "category": None,
                         "description": structured.get("description"), "has_price": bool(item.get("price"))})
        elif isinstance(free_form, dict) and structured is None:
            label = free_form.get("label") if isinstance(free_form.get("label"), dict) else {}
            rows.append({"position": position, "kind": "custom", "service_type_id": None,
                         "name": label.get("displayName"), "category": free_form.get("category"),
                         "description": label.get("description"), "has_price": bool(item.get("price"))})
        else:
            rows.append({"position": position, "kind": "other", "service_type_id": None, "name": None,
                         "category": None, "description": None, "has_price": bool(item.get("price"))})
    return rows


def _key_of(target: str) -> str | None:
    """`addition[i]` -> `a{i}`, `fill[j]` -> `f{j}` (the keys AI requests use)."""
    if target.startswith("addition[") and target.endswith("]"):
        return "a" + target[len("addition["):-1]
    if target.startswith("fill[") and target.endswith("]"):
        return "f" + target[len("fill["):-1]
    return None
