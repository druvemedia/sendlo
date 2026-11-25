"""GMB-AUTOFIX P3.3: deterministic content validation for a services change (`service_merge.ServicesChange`).

Pure and separate from the merge (P3.2) and the Google write: it reads its inputs, never modifies them, and never
rewrites text. It returns machine-readable issues (`code`, `target`, `field`); the caller rejects owner input
(422) or discards AI output. The same validation is meant to run again on the approved change, immediately before
the write (P3.6), against fresh facts — so the same text always gets the same verdict.

Owner decisions enforced (2026-11-25):
- custom service names are only ever OWNER-ENTERED (a name not among `owner_entered_names` is refused) — AI never
  writes or rewrites a name;
- a catalogue service must belong to a category the location actually has; a custom service must be filed under one
  of the location's categories; when eligibility can't be established it FAILS CLOSED;
- at most 10 new services per fix;
- descriptions use only facts from the owner or Google: no invented numbers, prices, guarantees, credentials or
  places; nothing is truncated or repaired.

Limits: names <= 140 characters (Google's recommendation for free-form names), structured descriptions <= 300
(Google's hard limit), custom descriptions <= 250 (Google's recommendation, adopted as a hard limit). Lengths are
counted in Unicode code points of the exact text sent, which must already be NFC (the caller normalises owner
input before building the change).

Shared rules (links, e-mail, phone numbers, HTML, promotional wording, ranking claims including any "guarantee",
unsupported superlatives, invented numbers, keyword stuffing, language) come from the P2 description validator and
the audit checks, so the two kinds of fix judge text the same way.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field

from app.services.audit.ai import _RANKING_RE, _UNSUPPORTED_CLAIM_RE
from app.services.audit.checks._util import EMAIL_RE, PHONE_RE, PROMO_WORDS, URL_RE, contains_phrase
from app.services.fix.description import (
    _HTML_RE,
    _LATIN_LANGS,
    DescriptionFacts,
    _latin_share,
    _numbers,
    _stuffed,
)
from app.services.fix.service_merge import (
    MAX_NEW_SERVICES,
    DescriptionFill,
    NewCatalogueService,
    NewCustomService,
    ServicesChange,
)

NAME_MAX = 140
STRUCTURED_DESCRIPTION_MAX = 300
CUSTOM_DESCRIPTION_MAX = 250

STRUCTURED, FREE_FORM = "structured", "free_form"

# Prices never go into a service description (Sendlo never writes prices): a currency next to a number, or price words.
_PRICE_RE = re.compile(
    r"(₹|\brs\.?|\binr\b|\$|\busd\b|€|\beur\b|£|\bgbp\b)\s*\d|\d\s*(₹|\brs\b|\binr\b|\busd\b|\beur\b|\bgbp\b|/-)"
    # (Not "offer": "we offer drain cleaning" is ordinary prose. Promotional offers are caught as promotional wording.)
    r"|\b(price|prices|priced|pricing|fee|fees|discount|discounts)\b",
    re.IGNORECASE,
)
# Promotional wording beyond the shared P2/audit list, common in short service text. (Not "free": "leak-free" and
# "hassle-free" are ordinary descriptions.)
_SERVICE_PROMO = ("finest", "unbeatable", "unmatched", "top quality", "top-quality", "lowest", "best-in-class",
                  "world class", "world-class", "premium quality", "limited time", "hurry")
# Asking customers to get in touch belongs in the profile's contact fields, never in a service.
_CONTACT = ("call us", "call now", "contact us", "message us", "dm us", "whatsapp", "book now", "enquire now",
            "inquire now", "reach us")
# A web address written so the link pattern misses it ("sharma[dot]com", "sharma dot in").
_OBFUSCATED_URL_RE = re.compile(r"[\w-]+\s*(\[dot\]|\(dot\)|\bdot\b)\s*(com|in|net|org|co|io|biz|info)\b", re.IGNORECASE)
_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK")
# Credentials and assurances are facts only the owner or Google can supply.
_CLAIM_TERMS = ("licensed", "licenced", "certified", "accredited", "insured", "warranty", "registered",
                "qualified", "experienced", "expert", "experts", "specialist", "specialists", "award")
# Words that introduce a place ("plumbing in Pune", "serving Kothrud"); the capitalised phrase after them is a place
# unless a fact mentions it.
_PLACE_INTRODUCERS = frozenset({"in", "near", "around", "across", "serving", "throughout", "covering", "within"})
_NOT_PLACES = frozenset((
    "monday tuesday wednesday thursday friday saturday sunday january february march april may june july august "
    "september october november december english hindi marathi tamil telugu kannada malayalam bengali gujarati "
    "punjabi urdu spanish french german arabic google"
).split())
_TOKEN_RE = re.compile(r"[^\W_][\w'’.-]*", re.UNICODE)

MESSAGES = {
    "change_invalid": "The change could not be read.",
    "change_empty": "Add at least one service or description.",
    "too_many_additions": f"Add at most {MAX_NEW_SERVICES} new services at a time.",
    "addition_invalid": "This service could not be read.",
    "fill_invalid": "This description could not be read.",
    "fill_index_invalid": "This service is not on your profile.",
    "fill_target_unrecognised": "Sendlo can't add a description to this service.",
    "service_type_invalid": "Choose a service from Google's list.",
    "service_type_not_eligible": "This service isn't in Google's list for your business categories.",
    "category_eligibility_unknown": "Sendlo couldn't confirm the services Google lists for your categories. Try again later.",
    "category_invalid": "Choose a category.",
    "category_not_on_location": "Choose one of your profile's categories.",
    "name_not_owner_entered": "Only service names you entered yourself can be added.",
    "invalid": "Enter text.",
    "empty": "Enter text.",
    "untrimmed": "Remove spaces at the start or end.",
    "not_normalized": "Re-enter the text (it contains an unusual character form).",
    "control_characters": "Remove line breaks or hidden characters.",
    "too_long": "Shorten the text.",
    "contains_url": "Remove links and web addresses.",
    "contains_email": "Remove email addresses.",
    "contains_phone": "Remove phone numbers.",
    "contains_html": "Remove HTML or markup.",
    "promotional_language": "Remove sales or promotional wording (for example 'best', 'cheapest', 'sale').",
    "contact_solicitation": "Remove requests to call, message or book — your profile's contact details do that.",
    "mixed_script": "Retype the text: a word mixes letters from different alphabets.",
    "ranking_claim": "Remove claims about rankings, guarantees or guaranteed results.",
    "unsupported_claim": "Remove superlatives or claims about what all customers think.",
    "contains_place": "Keep place names out of service names.",
    "unsupported_place": "Only mention places that are on your Google profile or in your business details.",
    "contains_emoji": "Remove emoji and symbols from the service name.",
    "excessive_punctuation": "Remove repeated punctuation such as '!!'.",
    "excessive_capitals": "Use normal capitalisation rather than capital letters for emphasis.",
    "contains_price": "Leave prices and offers out of the description.",
    "unsupported_number": "Numbers and years must match your Google profile or your business details in Sendlo.",
    "unsupported_claim_term": "Only mention licences, certifications, warranties or expertise that your business "
                              "details already state.",
    "keyword_stuffing": "Avoid repeating the same words or places.",
    "language_mismatch": "Write in your profile's language.",
    "forbidden_topic": "Remove topics your business details list as forbidden.",
}


# =========================================================================================== facts
@dataclass(frozen=True)
class ExistingService:
    kind: str | None  # STRUCTURED, FREE_FORM, or None (an item Sendlo can't interpret)
    name: str | None


@dataclass(frozen=True)
class ServicesFacts:
    """Everything a services change is validated against. Google values are Content: used for this request only."""

    location_categories: tuple[str, ...]  # stable ids, primary first
    # Per location category: the serviceTypeIds Google's catalogue lists for it. A category MISSING from the map
    # means its eligibility is unknown; `None` means the catalogue couldn't be read at all.
    eligible_service_types: Mapping[str, frozenset[str]] | None
    service_type_names: Mapping[str, str] = field(default_factory=dict)  # serviceTypeId -> Google display name
    owner_entered_names: tuple[str, ...] = ()  # service names the owner typed into Sendlo
    existing: tuple[ExistingService, ...] = ()  # the current Google list, by position
    known_places: tuple[str, ...] = ()  # locality, area and service-area places from Google
    grounding: DescriptionFacts = field(default_factory=DescriptionFacts)

    def trusted_text(self) -> str:
        """Owner and Google facts a description may draw on."""
        parts = [self.grounding.trusted_text(), *self.service_type_names.values(), *self.owner_entered_names,
                 *(e.name for e in self.existing if e.name), *self.known_places]
        return " ".join(p for p in parts if p)


def catalogue_from_categories(categories, location_categories) -> tuple[dict[str, frozenset[str]] | None, dict[str, str]]:
    """From a `get_categories` (categories.batchGet, view=FULL) answer: eligibility per location category, and
    serviceTypeId -> display name. `None` for an unreadable answer. A location category absent from the answer (or
    with a malformed entry) is left OUT of the map, i.e. unknown. An entry with no `serviceTypes` key lists none
    (Google omits empty repeated fields)."""
    if not isinstance(categories, list):
        return None, {}
    wanted = set(location_categories)
    eligible: dict[str, frozenset[str]] = {}
    names: dict[str, str] = {}
    for cat in categories:
        if not isinstance(cat, dict) or cat.get("name") not in wanted:
            continue
        types = cat.get("serviceTypes", [])
        if not isinstance(types, list) or not all(isinstance(t, dict) for t in types):
            continue  # malformed -> stays unknown
        ids = set()
        for t in types:
            tid, label = t.get("serviceTypeId"), t.get("displayName")
            if isinstance(tid, str) and tid:
                ids.add(tid)
                if isinstance(label, str) and label:
                    names[tid] = label
        eligible[cat["name"]] = frozenset(ids)
    return eligible, names


# =========================================================================================== results
@dataclass(frozen=True)
class ValidationIssue:
    code: str
    target: str  # "change", "addition[i]" or "fill[i]"
    field: str  # "change", "additions", "service_type_id", "category", "display_name", "description", "index"


@dataclass(frozen=True)
class ServicesValidation:
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(i.code for i in self.issues)

    def errors(self) -> list[dict]:
        return [{"code": i.code, "target": i.target, "field": i.field, "message": MESSAGES[i.code]}
                for i in self.issues]


# =========================================================================================== text rules
def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _has(term: str, text: str) -> bool:
    return contains_phrase(text, term)


def _introduced_places(text: str) -> list[str]:
    """Capitalised phrases right after a place-introducing word ("in Pune", "serving New Town")."""
    tokens = _TOKEN_RE.findall(text)
    found = []
    for i, token in enumerate(tokens[:-1]):
        if token.casefold() not in _PLACE_INTRODUCERS:
            continue
        phrase = []
        for nxt in tokens[i + 1:i + 5]:
            if not nxt[0].isupper():
                break
            phrase.append(nxt.rstrip(".,"))
        if phrase and phrase[0].casefold() not in _NOT_PLACES:
            found.append(" ".join(phrase))
    return found


def _mixed_script(text: str) -> bool:
    """A word mixing Latin, Cyrillic or Greek letters ("bеst" with a Cyrillic "е") — a look-alike used to slip past
    word rules. Words written wholly in one script, in any script, are fine."""
    for word in _TOKEN_RE.findall(text):
        scripts = {s for c in word if c.isalpha() for s in _SCRIPTS if unicodedata.name(c, "").startswith(s)}
        if len(scripts) > 1:
            return True
    return False


def _basic(text, *, max_len: int, name: bool) -> list[str]:
    """Form rules shared by names and descriptions. Returns early on anything that makes the rest meaningless."""
    if not isinstance(text, str):
        return ["invalid"]
    if not text.strip():
        return ["empty"]
    codes = []
    if text != text.strip():
        codes.append("untrimmed")
    if unicodedata.normalize("NFC", text) != text:
        codes.append("not_normalized")
    allowed_controls = set() if name else {"\n"}
    if any(unicodedata.category(c) in ("Cc", "Cf") and c not in allowed_controls for c in text):
        codes.append("control_characters")
    if len(text) > max_len:
        codes.append("too_long")
    if URL_RE.search(text) or _OBFUSCATED_URL_RE.search(text):
        codes.append("contains_url")
    if EMAIL_RE.search(text):
        codes.append("contains_email")
    if PHONE_RE.search(text):
        codes.append("contains_phone")
    if _HTML_RE.search(text):
        codes.append("contains_html")
    if (any(contains_phrase(text, w) or (w.startswith("#") and w in text.lower()) for w in PROMO_WORDS)
            or any(contains_phrase(text, w) for w in _SERVICE_PROMO)):
        codes.append("promotional_language")
    if any(contains_phrase(text, w) for w in _CONTACT):
        codes.append("contact_solicitation")
    if _mixed_script(text):
        codes.append("mixed_script")
    if _RANKING_RE.search(text):
        codes.append("ranking_claim")
    if _UNSUPPORTED_CLAIM_RE.search(text):
        codes.append("unsupported_claim")
    if re.search(r"[!?]{2,}", text):
        codes.append("excessive_punctuation")
    return codes


def _name_codes(name, facts: ServicesFacts) -> list[str]:
    codes = _basic(name, max_len=NAME_MAX, name=True)
    if codes and codes[0] in ("invalid", "empty"):
        return codes
    if _norm(name) not in {_norm(n) for n in facts.owner_entered_names if isinstance(n, str)}:
        codes.append("name_not_owner_entered")
    if any(p and _has(p, name) for p in facts.known_places) or _introduced_places(name):
        codes.append("contains_place")  # names never carry places, known or not (SVC_007)
    if any(unicodedata.category(c) == "So" for c in name):
        codes.append("contains_emoji")
    return codes


def _description_codes(text, *, max_len: int, facts: ServicesFacts, subject: str | None) -> list[str]:
    codes = _basic(text, max_len=max_len, name=False)
    if codes and codes[0] in ("invalid", "empty"):
        return codes
    trusted = " ".join(p for p in (facts.trusted_text(), subject) if p)
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 20 and sum(c.isupper() for c in letters) / len(letters) >= 0.30:
        codes.append("excessive_capitals")
    if _PRICE_RE.search(text):
        codes.append("contains_price")
    if _numbers(text) - _numbers(trusted):
        codes.append("unsupported_number")
    if any(_has(term, text) and not _has(term, trusted) for term in _CLAIM_TERMS):
        codes.append("unsupported_claim_term")
    if any(not _has(place, trusted) for place in _introduced_places(text)):
        codes.append("unsupported_place")
    grounding = facts.grounding
    if _stuffed(text, grounding):
        codes.append("keyword_stuffing")
    lang = (grounding.language or "").lower().split("-")[0]
    if lang in _LATIN_LANGS and _latin_share(text) < 0.8:
        codes.append("language_mismatch")
    if any(topic and _has(topic, text) for topic in grounding.forbidden_topics):
        codes.append("forbidden_topic")
    return codes


# =========================================================================================== eligibility
def _eligibility(service_type_id: str, facts: ServicesFacts) -> str | None:
    """None when the service type is in the catalogue of one of the location's categories; otherwise why not."""
    eligible = facts.eligible_service_types
    if eligible is None or not facts.location_categories:
        return "category_eligibility_unknown"
    if any(service_type_id in eligible[c] for c in facts.location_categories if c in eligible):
        return None
    if any(c not in eligible for c in facts.location_categories):
        return "category_eligibility_unknown"  # a category we couldn't read might list it: fail closed
    return "service_type_not_eligible"


# =========================================================================================== entry point
def validate_services_change(change, facts) -> ServicesValidation:
    """Every issue in the change, in order. Never modifies `change` or `facts`."""
    if not isinstance(change, ServicesChange) or not isinstance(facts, ServicesFacts):
        return ServicesValidation((ValidationIssue("change_invalid", "change", "change"),))
    issues: list[ValidationIssue] = []

    def add(codes, target, fld):
        issues.extend(ValidationIssue(c, target, fld) for c in codes)

    additions, fills = tuple(change.additions), tuple(change.fills)
    if not additions and not fills:
        add(["change_empty"], "change", "change")
    if len(additions) > MAX_NEW_SERVICES:
        add(["too_many_additions"], "change", "additions")

    for i, addition in enumerate(additions):
        target = f"addition[{i}]"
        if isinstance(addition, NewCatalogueService):
            tid = addition.service_type_id
            if not isinstance(tid, str) or not tid.strip() or tid != tid.strip():
                add(["service_type_invalid"], target, "service_type_id")
                continue
            reason = _eligibility(tid, facts)
            if reason:
                add([reason], target, "service_type_id")
            if addition.description is not None:
                add(_description_codes(addition.description, max_len=STRUCTURED_DESCRIPTION_MAX, facts=facts,
                                       subject=facts.service_type_names.get(tid)), target, "description")
        elif isinstance(addition, NewCustomService):
            category = addition.category
            if not isinstance(category, str) or not category.strip():
                add(["category_invalid"], target, "category")
            elif category not in facts.location_categories:
                add(["category_not_on_location"], target, "category")
            add(_name_codes(addition.display_name, facts), target, "display_name")
            if addition.description is not None:
                subject = addition.display_name if isinstance(addition.display_name, str) else None
                add(_description_codes(addition.description, max_len=CUSTOM_DESCRIPTION_MAX, facts=facts,
                                       subject=subject), target, "description")
        else:
            add(["addition_invalid"], target, "change")

    for j, fill in enumerate(fills):
        target = f"fill[{j}]"
        if not isinstance(fill, DescriptionFill) or type(fill.index) is not int:
            add(["fill_invalid"], target, "change")
            continue
        if not 0 <= fill.index < len(facts.existing):
            add(["fill_index_invalid"], target, "index")
            continue
        existing = facts.existing[fill.index]
        if existing.kind not in (STRUCTURED, FREE_FORM):
            add(["fill_target_unrecognised"], target, "index")
            continue
        max_len = STRUCTURED_DESCRIPTION_MAX if existing.kind == STRUCTURED else CUSTOM_DESCRIPTION_MAX
        add(_description_codes(fill.description, max_len=max_len, facts=facts, subject=existing.name),
            target, "description")
    return ServicesValidation(tuple(issues))


def existing_services(items, service_type_names: Mapping[str, str]) -> tuple[ExistingService, ...]:
    """`ServicesFacts.existing` from the current Google list (`ServicesReadState.items`)."""
    out = []
    for item in items:
        structured = item.get("structuredServiceItem") if isinstance(item, dict) else None
        free_form = item.get("freeFormServiceItem") if isinstance(item, dict) else None
        if isinstance(structured, dict) and free_form is None:
            tid = structured.get("serviceTypeId")
            out.append(ExistingService(STRUCTURED, service_type_names.get(tid) if isinstance(tid, str) else None))
        elif isinstance(free_form, dict) and structured is None and isinstance(free_form.get("label"), dict):
            label_name = free_form["label"].get("displayName")
            out.append(ExistingService(FREE_FORM, label_name if isinstance(label_name, str) else None))
        else:
            out.append(ExistingService(None, None))
    return tuple(out)


def known_places_from(profile: Mapping | None) -> tuple[str, ...]:
    """Place names Google records for the location (address locality / sublocality / administrative area and the
    service-area places), from a `get_location_profile` answer."""
    if not isinstance(profile, Mapping):
        return ()
    address = profile.get("storefrontAddress") or {}
    places = ((profile.get("serviceArea") or {}).get("places") or {}).get("placeInfos") or []
    names = [address.get(k) for k in ("locality", "sublocality", "administrativeArea")] if isinstance(address, Mapping) else []
    names += [p.get("placeName") for p in places if isinstance(p, Mapping)]
    return tuple(dict.fromkeys(n for n in names if isinstance(n, str) and n.strip()))
