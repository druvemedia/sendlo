"""GMB-AUTOFIX-P2: the business description — grounding facts, the deterministic validator (shared by AI and
owner text), hashing, and the AI/template proposal generator.

LLMs propose text; this module decides whether it may be shown, approved or sent. The validator never rewrites
text: it returns rule codes, and the caller either rejects (owner text -> 422) or discards (AI output -> one more
provider, then FAILED). The same validator runs again on the approved value immediately before the Google write.

Grounding: the only inputs are Google's own profile facts (name, categories, locality, service-area places, the
current description, language) and the owner's Sendlo facts (business context, active owner services). Customer
review text is never an input.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field

from app.services.audit.ai import _RANKING_RE, _UNSUPPORTED_CLAIM_RE
from app.services.audit.checks._util import EMAIL_RE, PHONE_RE, PROMO_WORDS, URL_RE, contains_phrase
from app.services.audit.fix_modes import AI_PROPOSAL_CHECKS
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fix_description")

MAX_LENGTH = 750  # Google Business Profile help: "Do not exceed 750 characters in the description field."
PROMPT_VERSION = "fix-desc-1"
DESCRIPTION_CHECKS = AI_PROPOSAL_CHECKS  # one source of truth (the Action Center reports AI_PROPOSAL for these)

_HTML_RE = re.compile(r"<\s*/?\s*[a-z][^>]*>", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")
_WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)
_STOP = frozenset("a an and the of in on at to for with by or is are we our you your from as it its this that".split())
_LATIN_LANGS = frozenset("en es fr de it pt nl sv da no fi pl cs sk sl hr ro hu tr id ms vi tl".split())


def normalize(text: str | None) -> str:
    """The comparison form: Unicode NFC, `\\r\\n` -> `\\n`, trailing spaces per line and outer whitespace removed.
    Google may normalise whitespace, so preconditions and read-backs compare this form, never raw bytes."""
    t = unicodedata.normalize("NFC", text or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in t.split("\n")).strip()


def content_hash(text: str | None) -> str:
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DescriptionFacts:
    """Everything a description may be grounded in. Google values are Content: used for this request only."""

    business_name: str | None = None
    categories: tuple[str, ...] = ()
    locality: str | None = None
    service_area: tuple[str, ...] = ()
    current_description: str = ""
    language: str | None = None
    owner_services: tuple[str, ...] = ()
    context_category: str | None = None
    context_description: str | None = None
    brand_tone: str | None = None
    brand_instructions: str | None = None
    preferred_phrases: tuple[str, ...] = ()
    forbidden_topics: tuple[str, ...] = ()

    def trusted_text(self) -> str:
        parts = [self.business_name, *self.categories, self.locality, *self.service_area, self.current_description,
                 *self.owner_services, self.context_category, self.context_description, self.brand_instructions,
                 *self.preferred_phrases]
        return " ".join(p for p in parts if p)


def facts_from(google_location: dict, *, context=None, owner_services=()) -> DescriptionFacts:
    """Builds facts from a `get_location_profile` response plus the owner's Sendlo data."""
    cats = google_location.get("categories") or {}
    names = []
    for c in [cats.get("primaryCategory"), *(cats.get("additionalCategories") or [])]:
        if isinstance(c, dict) and isinstance(c.get("displayName"), str):
            names.append(c["displayName"])
    address = google_location.get("storefrontAddress") or {}
    places = ((google_location.get("serviceArea") or {}).get("places") or {}).get("placeInfos") or []
    profile = google_location.get("profile") or {}
    return DescriptionFacts(
        business_name=google_location.get("title") or None,
        categories=tuple(names),
        locality=address.get("locality") or None,
        service_area=tuple(p.get("placeName") for p in places if isinstance(p, dict) and p.get("placeName"))[:20],
        current_description=profile.get("description") or "",
        language=(google_location.get("languageCode") or getattr(context, "language", None) or None),
        owner_services=tuple(s.name for s in owner_services if getattr(s, "name", None))[:30],
        context_category=getattr(context, "category", None),
        context_description=getattr(context, "description", None),
        brand_tone=getattr(context, "brand_tone", None),
        brand_instructions=getattr(context, "brand_instructions", None),
        preferred_phrases=tuple(getattr(context, "preferred_phrases", None) or ())[:10],
        forbidden_topics=tuple(getattr(context, "forbidden_topics", None) or ()),
    )


class FactsUnavailable(Exception):
    """Google's grounding facts could not be read; nothing may be validated, approved or written without them."""


def validation_facts(google_location: dict | None, *, before_value: str | None, context=None,
                     owner_services=()) -> DescriptionFacts:
    """THE facts every validation of a fix uses — at owner edit, at approval and in the worker (audit M3), so the
    same text gets the same verdict everywhere.

    * Google's grounding facts (name, categories, locality, service area, language) come from a FRESH
      `get_location_profile` read made for this validation — read, used, never stored (30-day Content rule).
    * The "current description" fact is the fix's recorded before-value: the worker only ever writes while Google
      still shows exactly that text (otherwise the fix is STALE), so it is the description every check refers to.

    Raises `FactsUnavailable` for a missing or malformed Google response: validating with fewer facts would let
    text through that a later, fuller validation rejects."""
    if not isinstance(google_location, dict) or not google_location.get("name"):
        raise FactsUnavailable()
    raw = dict(google_location)
    raw["profile"] = {**(raw.get("profile") or {}), "description": before_value or ""}
    return facts_from(raw, context=context, owner_services=owner_services)


# ------------------------------------------------------------------------------------------- validator
MESSAGES = {
    "empty": "Write a description.",
    "too_long": f"Keep the description to {MAX_LENGTH} characters or fewer.",
    "contains_url": "Remove links and web addresses — Google does not allow them in the description.",
    "contains_email": "Remove email addresses — use your profile's contact fields instead.",
    "contains_phone": "Remove phone numbers — use your profile's phone field instead.",
    "contains_html": "Remove HTML or markup.",
    "promotional_language": "Remove sales or promotional wording (for example 'best', 'cheapest', 'sale').",
    "ranking_claim": "Remove claims about rankings or guaranteed results.",
    "unsupported_claim": "Remove superlatives or claims about what all customers think.",
    "excessive_capitals": "Use normal capitalisation rather than capital letters for emphasis.",
    "unsupported_number": "Numbers and years must match your Google profile or your business details in Sendlo.",
    "keyword_stuffing": "Mention your area and services naturally — avoid repeating the same words or phrases.",
    "language_mismatch": "Write the description in your profile's language.",
    "forbidden_topic": "Remove topics your business details list as forbidden.",
}


@dataclass
class ValidationResult:
    codes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.codes

    def errors(self) -> list[dict]:
        return [{"code": c, "field": "description", "message": MESSAGES[c]} for c in self.codes]


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER_RE.findall(text or "")}


def _latin_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 1.0
    latin = sum(1 for c in letters if "LATIN" in unicodedata.name(c, ""))
    return latin / len(letters)


def validate_description(text: str | None, facts: DescriptionFacts) -> ValidationResult:
    """Deterministic rules, identical for AI output and owner text. Never modifies the text."""
    out = ValidationResult()
    t = normalize(text)
    if not t:
        out.codes.append("empty")
        return out
    if len(t) > MAX_LENGTH:
        out.codes.append("too_long")
    if URL_RE.search(t):
        out.codes.append("contains_url")
    if EMAIL_RE.search(t):
        out.codes.append("contains_email")
    if PHONE_RE.search(t):
        out.codes.append("contains_phone")
    if _HTML_RE.search(t):
        out.codes.append("contains_html")
    if any(contains_phrase(t, w) or (w.startswith("#") and w in t.lower()) for w in PROMO_WORDS):
        out.codes.append("promotional_language")
    if _RANKING_RE.search(t):
        out.codes.append("ranking_claim")
    if _UNSUPPORTED_CLAIM_RE.search(t):
        out.codes.append("unsupported_claim")
    letters = [c for c in t if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) / len(letters) >= 0.30:
        out.codes.append("excessive_capitals")
    # Every number or year must already appear in the trusted facts (no invented founding years, counts, prices).
    if _numbers(t) - _numbers(facts.trusted_text()):
        out.codes.append("unsupported_number")
    if _stuffed(t, facts):
        out.codes.append("keyword_stuffing")
    lang = (facts.language or "").lower().split("-")[0]
    if lang in _LATIN_LANGS and _latin_share(t) < 0.8:
        out.codes.append("language_mismatch")
    if any(topic and contains_phrase(t, topic) for topic in facts.forbidden_topics):
        out.codes.append("forbidden_topic")
    return out


def _stuffed(text: str, facts: DescriptionFacts) -> bool:
    low = text.lower()
    for place in (facts.locality, *facts.service_area[:5]):
        if place and len(re.findall(rf"(?<!\w){re.escape(place.lower())}(?!\w)", low)) > 2:
            return True
    words = [w.lower() for w in _WORD_RE.findall(text)]
    trigrams = [tuple(words[i:i + 3]) for i in range(len(words) - 2)]
    seen: set = set()
    for g in trigrams:
        if all(w in _STOP for w in g):
            continue
        if g in seen:
            return True
        seen.add(g)
    counts: dict[str, int] = {}
    for w in words:
        if w not in _STOP and len(w) > 3:
            counts[w] = counts.get(w, 0) + 1
    return any(n >= 5 for n in counts.values())


# ------------------------------------------------------------------------------------------- generation
DESCRIPTION_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["description"],
    "properties": {"description": {"type": "string"}},
}

_SYSTEM = (
    "You write a Google Business Profile description for a local business, in the business's own voice.\n"
    "Use ONLY the facts in the JSON input. Never invent services, products, years, numbers, awards, "
    "certifications, prices, staff, locations or claims. If a fact is not in the input, leave it out.\n"
    "Rules:\n"
    f"1. At most {MAX_LENGTH} characters. Plain text, one or two short paragraphs.\n"
    "2. Say what the business is (its category), the main services from the input, and the area it serves.\n"
    "3. No links, web addresses, phone numbers, email addresses or HTML.\n"
    "4. No promotions, prices, sales, discounts or calls to buy. No superlatives ('best', 'top-rated', "
    "'leading', 'number one'), no claims about all or most customers, no ranking or results promises.\n"
    "5. Mention the locality at most twice. Do not repeat words or phrases to stuff keywords. Never add search "
    "terms that are not natural sentences.\n"
    "6. Write in the language given by `language` (default English). Follow `brand_tone` and "
    "`brand_instructions` when given, and never mention anything listed in `forbidden_topics`.\n"
    'Reply with JSON only: {"description": "..."}'
)


def build_messages(facts: DescriptionFacts) -> tuple[str, str]:
    payload = {
        "business_name": facts.business_name,
        "categories": list(facts.categories),
        "locality": facts.locality,
        "service_area": list(facts.service_area),
        "current_description": facts.current_description or None,
        "language": facts.language or "en",
        "owner_services": list(facts.owner_services),
        "owner_context": {
            "category": facts.context_category,
            "description": facts.context_description,
            "brand_tone": facts.brand_tone,
            "brand_instructions": facts.brand_instructions,
            "preferred_phrases": list(facts.preferred_phrases),
        },
        "forbidden_topics": list(facts.forbidden_topics),
    }
    return _SYSTEM, json.dumps(payload, ensure_ascii=False)


def template_description(facts: DescriptionFacts) -> str:
    """Deterministic, grounded draft (dev/CI `template` mode, no provider call). Uses only facts; must validate."""
    name = facts.business_name or "We"
    category = (facts.categories[0] if facts.categories else facts.context_category or "local business").lower()
    where = facts.locality or (facts.service_area[0] if facts.service_area else None)
    first = f"{name} is a {category}" + (f" serving {where} and the surrounding area." if where else ".")
    services = [s for s in facts.owner_services if s][:4]
    second = ""
    if services:
        listed = services[0] if len(services) == 1 else ", ".join(services[:-1]) + " and " + services[-1]
        second = f" Our services include {listed.lower()}."
    return (first + second)[:MAX_LENGTH]


@dataclass
class GenerationOutcome:
    ok: bool
    text: str | None = None
    provider: str | None = None
    model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    failure_code: str | None = None
    validation_codes: list[str] = field(default_factory=list)


class DescriptionGenerator:
    """One proposal = one call of `generate`. Callers count the quota BEFORE calling (every call counts)."""

    def __init__(self, *, settings, router_factory=None) -> None:
        self._settings = settings
        self._router_factory = router_factory

    async def _router(self):
        if self._router_factory is not None:
            return await self._router_factory()
        from app.services.ai.post_provider_config import build_router, has_usable_provider

        if not await has_usable_provider(self._settings):
            return None
        return await build_router(
            self._settings,
            per_provider_seconds=self._settings.gmb_fix_ai_provider_timeout_seconds,
            chain_seconds=self._settings.gmb_fix_ai_chain_timeout_seconds,
        )

    async def generate(self, facts: DescriptionFacts) -> GenerationOutcome:
        mode = self._settings.gmb_fix_ai_provider
        if mode == "template":
            text = template_description(facts)
            result = validate_description(text, facts)
            if not result.ok:
                return GenerationOutcome(False, provider="template", failure_code="validation_failed",
                                         validation_codes=result.codes)
            return GenerationOutcome(True, text=text, provider="template", model="template")
        if mode != "remote":
            return GenerationOutcome(False, failure_code="ai_disabled")
        try:
            router = await self._router()
        except Exception:  # noqa: BLE001 - provider config unavailable is a failed proposal, never a crash
            logger.warning("gmb_fix.ai_config_unavailable")
            return GenerationOutcome(False, failure_code="provider_config_unavailable")
        if router is None:
            return GenerationOutcome(False, failure_code="no_usable_provider")

        from sendlo_ai import AIOutputRejected, ProviderError

        last_codes: list[str] = []

        def _validate(res) -> None:
            if res.finish_reason == "length":
                raise AIOutputRejected(malformed=True, reason="truncated_output")
            text = (res.parsed or {}).get("description") if isinstance(res.parsed, dict) else None
            result = validate_description(text, facts)
            if not result.ok:
                last_codes[:] = result.codes
                raise AIOutputRejected(malformed=False, reason="validation_failed")

        system, user = build_messages(facts)
        try:
            rr = await router.run(system=system, user=user, max_output_tokens=self._settings.gmb_fix_ai_max_output_tokens,
                                  json_schema=DESCRIPTION_SCHEMA, validate=_validate,
                                  log_context={"capability": "gmb_fix_description"})
        except ProviderError as exc:
            code = "validation_failed" if last_codes else f"provider_error:{getattr(exc.kind, 'value', exc.kind)}"
            logger.warning("gmb_fix.ai_failed", extra={"reason": code, "codes": last_codes})
            return GenerationOutcome(False, failure_code=code[:48], validation_codes=list(last_codes))
        except Exception:  # noqa: BLE001
            logger.exception("gmb_fix.ai_unexpected_error")
            return GenerationOutcome(False, failure_code="ai_unexpected_error")
        res = rr.result
        return GenerationOutcome(True, text=normalize(res.parsed["description"]), provider=rr.provider,
                                 model=res.model or rr.model, prompt_tokens=res.prompt_tokens,
                                 completion_tokens=res.completion_tokens)
