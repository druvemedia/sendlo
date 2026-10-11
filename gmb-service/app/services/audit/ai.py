"""GMB-AUDIT-1 AI intelligence layer.

AI ENRICHES the deterministic result; it is never a source of facts:
  * input  = audit metadata + deterministic findings + scores (+ at most 15
             redacted review excerpts carried by the REV_021 finding). No
             reviewer names, ids, tokens, raw Google payloads or business name.
  * output = strict JSON (`AUDIT_AI_SCHEMA`); every statement cites finding ids.
  * `sanitize_analysis` drops single statements that fail a grounding rule
    (number/citation); the cleaned answer must then pass `validate_analysis`.
  * `validate_analysis` rejects schema errors, unknown/miscategorised
    citations, numbers absent from the cited evidence, ranking/competitor/
    penalty language and contact details. Rejected output -> the router tries
    ONE more provider (its existing output-fallback rule), then the
    deterministic `template_analysis` is used. AI failure never fails an audit.

Uses the existing `sendlo_ai` router + shared provider-config cache (the same
chain post generation uses) — no second AI architecture.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field

from app.services.audit.engine import Finding
from app.services.audit.registry import DOMAIN_LABELS, SENDLO_ACTIONS, Domain, Outcome, Severity
from app.services.audit.scoring import AuditScore
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_ai")

AI_PROMPT_VERSION = "audit-7"
MAX_TEXT = 600
THEMES_CHECK = "REV_021"
KEYWORD_CHECKS = ("KWD_001", "KWD_002", "KWD_003", "KWD_004", "REL_007")

# ------------------------------------------------------------------ schema
_STATEMENT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["text", "finding_ids"],
    "properties": {"text": {"type": "string"}, "finding_ids": {"type": "array", "items": {"type": "string"}}},
}


def _array(item: dict) -> dict:
    return {"type": "array", "items": item}


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


_IDS = {"type": "array", "items": {"type": "string"}}
_STR = {"type": "string"}

AUDIT_AI_SCHEMA = _obj({
    "executive_summary": _array(_STATEMENT),
    "overall_interpretation": _STATEMENT,
    "strengths": _array(_STATEMENT),
    "top_priorities": _array(_obj({
        "priority": {"type": "integer"},
        "title": _STR,
        "why_it_matters": _STR,
        "recommended_action": _STR,
        "finding_ids": _IDS,
    })),
    "opportunities": _array(_STATEMENT),
    "domain_insights": _array(_obj({
        "domain": {"type": "string", "enum": [d.value for d in Domain]},
        "text": _STR,
        "finding_ids": _IDS,
    })),
    "review_themes": _array(_obj({
        "theme": _STR,
        "sentiment": {"type": "string", "enum": ["PRAISE", "COMPLAINT"]},
        "text": _STR,
        "finding_ids": _IDS,
        "review_refs": _IDS,
    })),
    "local_relevance_insights": _array(_STATEMENT),
    "keyword_insights": _array(_STATEMENT),
    "thirty_day_plan": _array(_obj({"week": {"type": "integer"}, "action": _STR, "finding_ids": _IDS})),
    "sendlo_actions": _array(_obj({"feature": _STR, "text": _STR, "finding_ids": _IDS})),
})

# ------------------------------------------------------------------ prompt
SYSTEM_PROMPT = (
    "You are a Google Business Profile consultant writing for a business owner. You receive the result of a "
    "deterministic audit: findings (each with an id like F-012, an outcome, a severity, a detail line with the "
    "measured values) and scores. Your job is to explain, prioritise and plan — NOT to discover new facts.\n"
    "STRICT RULES:\n"
    "1. Every statement must cite the finding ids it is based on in `finding_ids`. Cite only ids from the input, "
    "and do not write ids inside the text itself. `finding_ids` is NEVER empty — this includes "
    "`executive_summary` and `overall_interpretation`: cite the 1-3 findings that most drive what you say.\n"
    "2. Use only numbers that appear in the cited findings' detail/values or in the scores, copied exactly and "
    "written without thousands separators (1466, not 1,466). Never estimate, round differently or invent a "
    "statistic, and never calculate a new number (no sums, differences, remainders, percentages or counts "
    "that are not printed in the input). If a quantity you want is not printed, describe it in words "
    "('most of your services', 'several reviews') instead. A number may only appear in a statement whose "
    "`finding_ids` include the finding that number comes from — e.g. mentioning the review count or the "
    "average rating means citing the review findings that show them.\n"
    "3. Never mention rankings, positions, '#1', 'top of Google/Maps', 'first page', SEO scores, or any promise "
    "that something will improve visibility or rank. Talk about profile health, completeness, coverage, local "
    "relevance and the business's own observed performance instead.\n"
    "4. There is no competitor data. Never mention competitors.\n"
    "5. Never claim Google penalised, suspended or banned the business, and never state a Google policy that "
    "is not in a finding.\n"
    "6. Never invent services, categories, keywords, prices, phone numbers, emails or links.\n"
    "7. `strengths` cite only PASS findings. `top_priorities` cite only FAIL or PARTIAL findings; at most 5, "
    "most important first (priority 1). `thirty_day_plan` uses weeks 1-4. Each `domain_insights` item cites "
    "ONLY findings whose `domain` field equals that item's `domain` (PROFILE, CATEGORIES, SERVICES, REPUTATION, "
    "PHOTOS, POSTS, LOCAL_RELEVANCE, PERFORMANCE, RISK are separate domains: photo findings are PHOTOS, not "
    "PROFILE) — write a separate item for each domain.\n"
    "8. `review_themes` may only use the review excerpts provided; cite the theme finding id and the excerpt "
    "refs (R1, R2...) that support each theme. If there are no excerpts, return an empty list.\n"
    "9. `keyword_insights` cite ONLY the findings listed in `search_term_finding_ids`. When that list is not "
    "empty, write 1-3 insights about what people search for and what the profile could reflect; when it is "
    "empty, return an empty list.\n"
    "10. `sendlo_actions.feature` must be one of the sendlo_action keys attached to the cited findings.\n"
    "11. Findings marked OBSERVED on an early-stage profile are normal for a new business — present them as "
    "next steps, not failures. UNKNOWN means data was unavailable — say so, never guess.\n"
    "12. The business name is replaced by [business name] in the data; address the owner as 'you'/'your "
    "business' and never write the placeholder.\n"
    "13. Plain, professional English; each text under 400 characters.\n"
    "14. Performance trends (impressions, calls, website clicks, direction requests) are OBSERVATIONS of the "
    "business's own history: state the change and the period exactly as the finding gives it, and never "
    "state or guess a cause. Impressions count how often the profile was shown — never call them a position.\n"
    "15. Search terms with `below_threshold` have no exact count — never give a number for them.\n"
    "16. Booking/ordering links: only say a link is missing or not a valid HTTPS link when a finding says so. "
    "Sendlo never opens links, so never say a link is broken or does not work.\n"
    "17. Verification: restate only the state the cited finding reports; never speculate about why.\n"
    "18. `review_themes`: summarise in your own words what several customers say. Never quote a review, never "
    "copy its wording, never name or describe a person (staff or customer), and never repeat a specific "
    "allegation from one review as fact — describe it neutrally (e.g. 'some reviews raise concerns about "
    "reliability'). A complaint theme's `theme` title names a neutral topic ('Reliability', 'Professionalism "
    "concerns'), never an accusation ('Unprofessional staff').\n"
    "19. Performance: use `performance_trends`. For each trend you mention, state the metric, the change and its "
    "exact period. A year-over-year comparison exists ONLY for profile impressions (the 'Impressions compared with "
    "last year' finding): mention it only as an impressions comparison, cite that finding, and never generalise it to "
    "performance, calls, clicks, directions, customers or growth. "
    "Describe what changed and what the owner could look at next — never say why it changed, never call a "
    "decline a failure.\n"
    "20. Search terms: a term shown as [business name] is a search for the business's own name — call it 'searches for "
    "your business name' and never write the placeholder. Brand searches (terms containing the business name) are people already looking for the "
    "business — never recommend targeting them. Only quote a search term exactly as it appears in a cited "
    "finding; say when a count is hidden. Classifying brand vs non-brand is approximate — say so if you rely on it.\n"
    "21. Industry: `business.business_type` and `business.industry_guidance` say what customers of this kind of "
    "business usually look for. Use them to choose and phrase recommendations, but only for gaps a cited "
    "finding shows — never claim the business offers or lacks something no finding states.\n"
    "22. Never call the business the best, most popular, leading or well known; never say what all or most "
    "customers think; never promise more calls, customers, bookings or visibility (say 'can help' instead). "
    "Never repeat an accusation (fraud, theft, abuse, rudeness, dirt, overcharging) as fact — at most say that "
    "some reviews raise concerns. `[name]` in a review excerpt marks a removed name: never write it."
)


def _scrub(value, terms: list[str]):
    """Replaces the business's own name in evidence text before it reaches the
    AI — the model never needs it, and it is the one identifying field the
    findings would otherwise carry."""
    if isinstance(value, str):
        for term in terms:
            value = re.sub(re.escape(term), "[business name]", value, flags=re.IGNORECASE)
        return value
    if isinstance(value, dict):
        return {k: _scrub(v, terms) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, terms) for v in value]
    return value


# ------------------------------------------------------- review-excerpt privacy (AUDIT-3 / 3.2)
# Review text is screened before it reaches the AI provider. This is CONSERVATIVE ENTITY DETECTION, not a
# guarantee: it removes contact details and the name patterns below, and withholds excerpts it cannot screen.
# A bare lowercase name with no cue ("loved how priya did it") can still pass — see GMB_AUDIT_ARCHITECTURE.md.
#
# Words that may start a review sentence or follow a name cue (never a person's name). Any other capitalised
# word in an excerpt that is not part of the business's own vocabulary is treated as a possible name.
_COMMON_CAPITALISED = set("""
i i'm i've i'd my me we our us you your he she they them their his her it its this that these those there here
the a an and but or so if when then also very really just not no never always all every everyone everything
great good excellent amazing awesome best nice lovely wonderful superb perfect fantastic brilliant outstanding
bad poor worst terrible horrible awful rude highly totally absolutely definitely overall thank thanks loved love
had have got went visited came recently today yesterday last first one two will would must should could can
staff service services team owner manager place shop salon store ambience price prices value quality experience
hair nails skin facial spa treatment clean friendly professional quick slow on in at for with to of from by
sir madam mam ma'am ji didi bhaiya bhai mr mrs ms dr miss
google maps
""".split())
# Words that can follow a name cue ("thank you so much", "ask for a discount") — never redacted there.
_NOT_A_NAME = _COMMON_CAPITALISED | set("""
u ur yourself yourselves everybody guys folks ladies people again much more less lot lots whole entire kind
help helping helped time patience support care work job advice suggestion suggestions booking appointment
discount offer refund call calling is was are were be been being as about what who how why which do did does
for and the a an to my your our their his her its him them me us one two such once
""".split())
# 2-3 letter all-caps words that are ordinary abbreviations, not initials.
_ABBREVIATIONS = {"ok", "ac", "tv", "gst", "upi", "atm", "vip", "diy", "emi", "mrp", "faq", "ceo", "pm", "am",
                  "id", "usa", "uk", "lol", "omg", "wow", "dj", "hr", "it", "spa", "asap"}
_HONORIFIC_BEFORE = r"(?:mr|mrs|ms|mx|miss|dr|sir|madam|mam|ma'am)\.?"
_HONORIFIC_AFTER = r"(?:sir|madam|mam|ma'am|ji|didi|di|bhaiya|bhaiyya|bhai|aunty|auntie|uncle|anna|akka|bro|sis)"
_NAME_CUE = (r"(?:named|called|name\s+is|name's|ask(?:ed)?\s+for|thanks\s+to|thank\s+you|thankyou|thanks|kudos\s+to|"
             r"shout\s*-?\s*out\s+to|hats\s+off\s+to|special\s+mention\s+to|grateful\s+to)")
_ROLE_CUE = (r"(?:stylist|hairstylist|hairdresser|therapist|barber|beautician|artist|doctor|dentist|receptionist|"
             r"manager|owner|waiter|waitress|chef|technician|trainer|consultant|teacher|instructor|nurse|driver)")
_SKILL_NOUNS = r"(?:work|service|skills?|hands|touch|magic|cut|haircut|style|styling|massage|treatment|behaviou?r|attitude)"
_WORD = r"[A-Za-z][A-Za-z'\-]*"
# Ordinary English word endings; a word of 5+ letters with one after a cue is not treated as a name.
_WORD_SUFFIXES = ("ed", "ing", "ly", "ness", "ful", "tion", "ment", "able", "ous", "self", "selves")
#: An excerpt with letters outside the Latin script cannot be screened by these rules, so it is withheld.
_UNSCREENABLE_RE = re.compile(r"[^\W\d_\u0000-ɏ]")
#: Fewer screened excerpts than this -> none are sent (themes need several customers; REV_021 uses 3).
_MIN_EXCERPTS = 3


def _redact_names(text: str, keep: set[str]) -> str:
    return _redact_excerpt(text, keep)[0]


def _redact_excerpt(text: str, keep: set[str], also: set[str] = frozenset()) -> tuple[str, set[str]]:
    """Returns `(screened text, lowercased words redacted as names)`. Layers, in order: contact details
    (again — the REV_021 builder already removes them), social handles, initials, cue-based names in any
    case (honorifics, 'thanks to X', 'stylist X', "X's work"), capitalised words outside the common and
    business vocabulary, and every word in `also` (names found in another excerpt)."""
    from app.services.audit.checks._util import EMAIL_RE, PHONE_RE, URL_RE

    names: set[str] = set()
    # Emails before links (a link pattern would take only the domain), then any "local-part@" left behind
    # by an excerpt screened in the old order.
    text = PHONE_RE.sub("[phone]", URL_RE.sub("[link]", EMAIL_RE.sub("[email]", text or "")))
    text = re.sub(r"[\w.+-]+@(?=\[link\]|\s|$)", "[email]", text)
    text = re.sub(r"(?<![\w@])@[\w.]{2,}", "[name]", text)
    text = re.sub(r"\b[A-Z]\.(?:\s?[A-Z]\.)*", "[name]", text)

    def maybe(word: str) -> str:
        low = word.lower()
        if low in _NOT_A_NAME or low in keep or len(low) >= 5 and low.endswith(_WORD_SUFFIXES):
            return word
        names.add(low)
        return "[name]"

    flags = re.IGNORECASE
    text = re.sub(rf"\b({_HONORIFIC_BEFORE}\s+)({_WORD})", lambda m: m.group(1) + maybe(m.group(2)), text, flags=flags)
    text = re.sub(rf"\b({_WORD})(\s+{_HONORIFIC_AFTER})\b", lambda m: maybe(m.group(1)) + m.group(2), text, flags=flags)
    text = re.sub(rf"\b({_NAME_CUE}\s+)({_WORD})", lambda m: m.group(1) + maybe(m.group(2)), text, flags=flags)
    text = re.sub(rf"\b({_ROLE_CUE}\s+)({_WORD})", lambda m: m.group(1) + maybe(m.group(2)), text, flags=flags)
    text = re.sub(rf"\b({_WORD})('s\s+{_SKILL_NOUNS})\b", lambda m: maybe(m.group(1)) + m.group(2), text, flags=flags)

    def capitalised(m: re.Match) -> str:
        word = m.group(0)
        low = word.lower()
        if word.isupper() and len(word) <= 3:
            return word if low in _ABBREVIATIONS else "[name]"
        if low in _COMMON_CAPITALISED or low in keep:
            return word
        if not re.search(r"(^|[.!?])\s*$", m.string[: m.start()]):
            names.add(low)  # mid-sentence capital: a likely name, redacted in the other excerpts too
        return "[name]"

    text = re.sub(r"\b[A-Z][a-zA-Z'\-]+\b", capitalised, text)
    for word in also - keep - _NOT_A_NAME:
        text = re.sub(rf"\b{re.escape(word)}\b", "[name]", text, flags=flags)
    return text, names


def _screenable(text: str) -> bool:
    return not _UNSCREENABLE_RE.search(text or "")


def ai_excerpt_refs(excerpts: list[dict]) -> list[str]:
    """Refs of the excerpts the AI may see — the same rule `prepare_excerpts` applies, without needing the
    business vocabulary, so the validator knows exactly which refs a theme may cite."""
    refs = [e.get("ref") for e in excerpts if _screenable(e.get("text") or "")]
    return refs if len(refs) >= _MIN_EXCERPTS else []


def prepare_excerpts(excerpts: list[dict], keep: set[str]) -> list[dict]:
    """Screened excerpts for the AI: unscreenable ones withheld, names found in any excerpt redacted in all."""
    allowed = set(ai_excerpt_refs(excerpts))
    kept = [e for e in excerpts if e.get("ref") in allowed]
    found: set[str] = set()
    for e in kept:
        found |= _redact_excerpt(e.get("text") or "", keep)[1]
    return [{"ref": e.get("ref"), "rating": e.get("rating"), "text": _redact_excerpt(e.get("text") or "", keep, found)[0]}
            for e in kept]


#: Business type from Google's own categories -> what customers of that kind of business usually look for.
#: Neutral guidance only: no facts about the business and no numbers.
_BUSINESS_TYPES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("salon_beauty", ("salon", "beauty", "spa", "barber", "nail", "parlour", "parlor", "hair", "makeup", "cosmetic", "eyebrow", "waxing"),
     "Customers compare services and prices, look for photos of results and the premises, and want to book easily."),
    ("restaurant_food", ("restaurant", "cafe", "café", "coffee", "bakery", "bar", "food", "pizza", "takeaway", "caterer", "dhaba", "sweet"),
     "Customers look at the menu, food and interior photos, opening hours, and ordering or reservation options."),
    ("health_medical", ("doctor", "dentist", "dental", "clinic", "hospital", "physio", "therapist", "medical", "pharmacy", "diagnostic"),
     "Customers look for the services offered, credentials, opening hours, and an easy way to book an appointment."),
    ("professional_services", ("agency", "consultant", "lawyer", "attorney", "accountant", "marketing", "software", "design", "architect", "insurance", "service establishment", "company"),
     "Clients look for a clear description of services, proof of quality in reviews, and an easy way to make contact."),
    ("retail", ("store", "shop", "boutique", "supermarket", "dealer", "showroom", "mart"),
     "Shoppers look for what is in stock, opening hours, photos of the store and products, and directions."),
    ("home_services", ("plumber", "electrician", "contractor", "cleaning", "repair", "pest", "mover", "painter", "carpenter"),
     "Customers look for the areas served, the services offered, response time and reviews about reliability."),
)


def business_type(categories: list[str]) -> tuple[str, str | None]:
    text = " ".join(c.lower() for c in categories if c)
    for code, words, guidance in _BUSINESS_TYPES:
        if any(re.search(rf"\b{re.escape(w)}", text) for w in words):
            return code, guidance
    return "other", None


def _performance_trends(findings: list[Finding]) -> list[dict]:
    """The trend findings in one compact list (metric, change, exact periods, finding id)."""
    out = []
    for f in findings:
        if f.check_id in _TREND_CHECKS and f.outcome == Outcome.OBSERVED:
            out.append({"finding_id": f.finding_id, "metric": f.title, "detail": f.detail,
                        **{k: f.values.get(k) for k in ("change_pct", "direction", "current_period", "previous_period",
                                                         "last_year_period") if f.values.get(k) is not None}})
    return out


def build_ai_input(*, findings: list[Finding], score: AuditScore, primary_category: str | None,
                   locality: str | None, early_stage: bool, unavailable_sources: list[str],
                   business_name: str | None = None, categories: list[str] | None = None) -> dict:
    terms = [business_name] if business_name and len(business_name.strip()) > 2 else []
    cats = [c for c in (categories or [primary_category]) if c]
    btype, guidance = business_type(cats)
    keep = set(re.findall(r"[a-z0-9]+", " ".join([*cats, locality or "", business_name or ""]).lower()))
    items = []
    excerpts: list[dict] = []
    for f in findings:
        if f.outcome == Outcome.NA:
            continue
        if f.check_id == THEMES_CHECK:
            excerpts = list(f.values.get("excerpts") or [])
        items.append({
            "id": f.finding_id,
            "check_id": f.check_id,
            "domain": f.domain.value,
            "severity": f.severity.value,
            "outcome": f.outcome.value,
            "title": f.title,
            "detail": _scrub(f.detail, terms),
            "values": {} if f.check_id == THEMES_CHECK else _scrub(f.values, terms),
            "recommendation": f.recommendation,
            "sendlo_action": (f.sendlo_action or {}).get("key"),
        })
    search_term_ids = [f.finding_id for f in findings
                       if f.check_id in KEYWORD_CHECKS and f.outcome not in (Outcome.NA, Outcome.UNKNOWN)]
    redacted = prepare_excerpts(excerpts, keep)
    return {
        "business": {"primary_category": primary_category, "locality": locality, "early_stage_profile": early_stage,
                     "business_type": btype, "industry_guidance": guidance},
        "search_term_finding_ids": search_term_ids,
        "performance_trends": _performance_trends(findings),
        "scores": _score_block(score, findings),
        "unavailable_data": unavailable_sources,
        "findings": items,
        "review_excerpts": {"finding_id": next((f.finding_id for f in findings if f.check_id == THEMES_CHECK), None)
                            if redacted else None,
                            "excerpts": _scrub(redacted, terms)},
    }


def finding_counts(findings: list[Finding]) -> dict:
    def count(outcomes, severities):
        return sum(1 for f in findings if f.outcome in outcomes and f.severity in severities)

    issues = (Outcome.FAIL, Outcome.PARTIAL)
    return {
        "high_priority_issues": count((Outcome.FAIL,), (Severity.CRITICAL, Severity.HIGH)),
        "medium_priority_opportunities": count(issues, (Severity.MEDIUM,)),
        "checks_passed": count((Outcome.PASS,), tuple(Severity)),
        "checks_evaluated": count((Outcome.PASS, Outcome.PARTIAL, Outcome.FAIL), tuple(Severity)),
    }


def _score_block(score: AuditScore, findings: list[Finding] | None = None) -> dict:
    return {
        "finding_counts": finding_counts(findings or []),
        "overall_score": score.overall_score,
        "overall_band": score.overall_band,
        "risk_gate": score.risk_gate,
        "audit_coverage_pct": round(100 * score.coverage),
        "confidence": score.confidence_label,
        "domains": [{"domain": d.domain.value, "label": DOMAIN_LABELS[d.domain], "status": d.status, "score": d.score}
                    for d in score.domains],
    }


def build_messages(ai_input: dict) -> tuple[str, str]:
    return SYSTEM_PROMPT, "AUDIT RESULT (JSON):\n" + json.dumps(ai_input, ensure_ascii=False, default=str)


# --------------------------------------------------------------- validator
_RANKING_RE = re.compile(
    r"\brank(s|ed|ing|ings)?\b|#\s*\d|\bnumber\s+one\b|\bno\.?\s*1\b|\btop\s+(spot|position|result|of\s+(google|maps|search))\b"
    r"|\boutrank|\bguarantee|\bfirst\s+page\b|\bseo\s+score\b|\bwill\s+(appear|show)\s+(higher|first|above)\b"
    r"|\bbeat\s+(your\s+)?competitors?\b|\bgoogle\s+will\s+(reward|boost|prioriti[sz]e|favou?r)\b",
    re.IGNORECASE,
)
_COMPETITOR_RE = re.compile(r"\bcompetitors?\b|\bcompetition\b|\brivals?\b", re.IGNORECASE)
_PENALTY_RE = re.compile(r"\bpenal(ty|ties|i[sz]ed?|i[sz]ing)\b|\bbanned\b|\bsuspend(ed|ing|sion)?\b|\bblacklist", re.IGNORECASE)
# Sendlo never visits a link, so no statement may claim one is broken.
_UNVERIFIED_LINK_RE = re.compile(r"\b(broken|dead|not\s+working|doesn'?t\s+work|does\s+not\s+work)\b[^.]{0,40}\blinks?\b"
                                 r"|\blinks?\b[^.]{0,40}\b((is|are)\s+(broken|dead|not\s+working)|does\s+not\s+work|doesn'?t\s+work"
                                 r"|not\s+working)\b", re.IGNORECASE)
# AUDIT-3: a Performance trend is an observation; the audit measures no cause.
_CAUSAL_RE = re.compile(
    r"\b(because|due\s+to|caused\s+by|as\s+a\s+result|resulted\s+(in|from)|driven\s+by|attributable|"
    r"indicat(e|es|ing)|signal(s|ing|led)?|suggest(s|ing)?\s+that|points?\s+to|means\s+that|reasons?\s+(for|why))\b",
    re.IGNORECASE,
)
# A quoted phrase: '...' or "..." or curly quotes, not an apostrophe inside a word (customers' / don't).
_QUOTED_RE = re.compile(r"(?<![\w])['\"\u2018\u201c]([^'\"\u2018\u2019\u201c\u201d]{2,80})['\"\u2019\u201d](?![\w])")
_TREND_CHECKS = ("PER_001", "PER_002", "PER_003", "PER_004", "PER_005", "PER_006")
# Text that talks about a Performance change, whatever it cites (so a cause cannot be smuggled in by citing
# another finding).
_TREND_TEXT_RE = re.compile(
    r"\b(impressions?|views?|traffic|calls?|clicks?|direction\s+requests?|bookings?|searches)\b[^.]{0,60}"
    r"\b(fell|fall|falls|dropped|drop|drops|declined|decline|declines|decreased|decrease|rose|rise|rises|grew|grow|"
    r"increased|increase|went\s+(up|down)|lower|higher)\b",
    re.IGNORECASE,
)
# Numeric comparisons written as words cannot be grounded in evidence.
# AUDIT-3.4: a year-on-year claim must cite a finding that really holds a year-on-year comparison, and talk only
# about that finding's metric (today: PER_002, profile impressions). Wording, not numbers, so number grounding
# alone cannot catch "year-on-year performance has improved".
_YOY_RE = re.compile(
    r"\b(year[\s-]*(on|over|to)[\s-]*year|yoy|y/y|last\s+year|previous\s+year|prior\s+year|a\s+year\s+(ago|earlier|before)"
    r"|same\s+(period|time|weeks?|months?|days?)\s+(last|a|the\s+previous|the\s+prior)\s+year|annual(ly)?\s+(growth|increase|"
    r"decline|change|comparison)|(12|twelve)\s+months\s+(ago|earlier|before))\b",
    re.IGNORECASE)
#: check id -> words that name the metric its year-on-year comparison covers.
_YOY_METRICS: dict[str, tuple[str, ...]] = {"PER_002": ("impression", "views", "viewed", "shown", "seen", "visibility of your profile")}
# Direction words: a year-on-year sentence citing only the year-on-year finding must agree with its direction.
_UP_RE = re.compile(r"\b(rose|rise[sn]?|up|higher|increas\w*|grew|grow\w*|gain\w*|improv\w*|more)\b", re.IGNORECASE)
_DOWN_RE = re.compile(r"\b(fell|fall\w*|down|lower|decreas\w*|declin\w*|drop\w*|fewer|less|dipped|dip)\b", re.IGNORECASE)
# Any other metric named in a year-on-year sentence is a claim the comparison does not support.
_OTHER_METRIC_RE = re.compile(
    r"\b(performance|metrics?|kpis?|indicators?|calls?|clicks?|website|directions?|actions?|bookings?|conversions?|"
    r"customers?|leads?|enquir\w*|inquir\w*|visits?|footfall|sales|revenue|(business|overall|your)\s+growth|"
    r"business\s+(is|has)\s+grow\w*|reviews?|ratings?|search\s+terms?)\b",
    re.IGNORECASE)
_IMPLICIT_COMPARISON_RE = re.compile(
    r"\b(doubled|tripled|quadrupled|halved|twice\s+as|three\s+times\s+(as|more)|half\s+as)\b", re.IGNORECASE)
# AUDIT-3.2: advice to target the business's own name in search optimisation (brand searches are people
# already looking for the business). Negated forms ("rather than brand searches") are allowed.
_BRAND_TERM = (r"(?<!non-)(?<!non\s)\b(brand(ed)?(\s+(search(es)?|terms?|keywords?|quer(y|ies)|names?))?"
               r"|(your\s+)?(own\s+)?business['’]?s?\s+name|your\s+(own\s+)?name)\b")
_BRAND_TARGETING_RE = re.compile(
    rf"\b(target(s|ed|ing)?|optimi[sz](e|es|ed|ing)\s+for|focus(es|ed|ing)?\s+on|prioriti[sz](e|es|ed|ing)|captur(e|es|ed|ing)"
    rf"|go\s+after|bid(ding)?\s+on|aim(ing)?\s+(at|for))\b(?P<gap>[^.;!?]{{0,60}}?){_BRAND_TERM}"
    rf"|\b(add|include|insert|repeat|put|use)\w*\s+(more\s+)?(brand(ed)?|business[- ]name)\s+(search(es)?|terms?|keywords?)\b"
    rf"|\b(add|include|insert|repeat|put|stuff)\w*\s+your\s+(business\s+)?name\s+(in|into|to)\s+(your\s+)?"
    rf"(description|services?|posts?|categor\w+|keywords?)\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(r"\b(rather\s+than|instead\s+of|not|beyond|other\s+than|besides|apart\s+from|non)\b", re.IGNORECASE)
# AUDIT-3.2: accusations from reviews. Serious ones are never repeated; milder ones only as what reviews say.
_SERIOUS_ALLEGATION_RE = re.compile(
    r"\b(scam\w*|fraud\w*|cheat\w*|stole|steal\w*|stolen|theft|thie(f|ves)|liars?|lied|illegal\w*|criminal\w*"
    r"|harass\w*|assault\w*|molest\w*|racis\w*|discriminat\w*|abus(e|ed|es|ive)|extort\w*|drunk|bribe\w*)\b",
    re.IGNORECASE)
_MILD_ALLEGATION_RE = re.compile(
    r"\b(rude\w*|dirty|unhygienic|unclean|filthy|overcharg\w*|rip(ped)?[- ]?offs?|unprofessional\w*|careless\w*"
    r"|negligen\w*|damag(e|ed|es|ing)|ruin(ed|s)?|burn(t|ed|s)?|infect\w*|injur\w*|fake|misbehav\w*|disrespect\w*"
    r"|arrogant|unsafe|unreliab\w*)\b",
    re.IGNORECASE)
_ATTRIBUTION_RE = re.compile(
    r"\b(reviews?|reviewers?|customers?|clients?|guests?|visitors?|people)\b[^.;!?]{0,40}"
    r"\b(mention\w*|rais\w*|report\w*|describ\w*|sa(y|ys|id)|complain\w*|felt|feel\w*|not(e|ed|es)|express\w*"
    r"|shar(e|ed|es)|refer\w*|point(ed|s)?\s+out|wr(ite|ote|ites))\b|\bconcerns?\s+(about|over|around)\b",
    re.IGNORECASE)
# AUDIT-3.2: claims about the business or its customers that no finding can support, and outcome promises.
_UNSUPPORTED_CLAIM_RE = re.compile(
    r"\b(the\s+best(?!\s+(way|time|results?|practices?|option|fit|match|describes?|place\s+to\s+start))"
    r"|best[- ](rated|reviewed|known|in\s+(town|the\s+(city|area|region)))|top[- ]rated|award[- ]winning"
    r"|most\s+(popular|trusted|loved|recommended|reputed|famous)|market[- ]leader|industry[- ]leading"
    r"|leading\s+(salon|business|provider|brand|clinic|restaurant|store|shop|agency|company)|well[- ]known|renowned"
    r"|famous\s+for|trusted\s+by|loved\s+by"
    r"|(all|every|most)\s+(of\s+)?(your\s+)?(customers?|clients?|guests?|visitors?|shoppers?|people)"
    r"|will\s+(definitely\s+|certainly\s+|surely\s+)?(increase|boost|improve|grow|double|bring|attract|drive|generate|get)"
    r"\s+(you\s+)?(more\s+)?(your\s+)?(calls?|traffic|customers?|clients?|bookings?|sales|revenue|visibility|views"
    r"|clicks|leads|footfall|enquiries|inquiries|business))\b",
    re.IGNORECASE)
# A hidden keyword count may only be stated as a bound ("fewer than 15"), never as the count.
_BOUND_RE = re.compile(r"\b(fewer|less|under|below|up\s+to|at\s+most)\b(\s+than)?\s*$", re.IGNORECASE)
_VERBATIM_WORDS = 5  # a review theme may not copy this many consecutive words from an excerpt
_CONTACT_RE = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{8,}\d")
# A thousands-grouped number ("1,466") is ONE number; a plain list ("1,2") is not grouped.
_NUMBER_RE = re.compile(r"(?<![\w.])(?:\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?:\.\d+)?")
_ID_TOKEN_RE = re.compile(r"\bF-\d{3}\b|\bR\d{1,2}\b")
_ACTION_NUMBERS = {1, 2, 3, 4, 5, 7, 10, 12, 14, 20, 28, 30, 60, 90, 100, 250, 720}
_PERIOD_NUMBERS = {28, 30, 90}


def _to_float(token: str) -> float:
    return float(token.replace(",", ""))


class AnalysisRejected(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _numbers_in(obj) -> set[float]:
    out: set[float] = set()
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float)):
        out.add(float(obj))
        out.add(float(round(obj)))
    elif isinstance(obj, str):
        out |= {_to_float(n) for n in _NUMBER_RE.findall(obj)}
    elif isinstance(obj, dict):
        for v in obj.values():
            out |= _numbers_in(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out |= _numbers_in(v)
    return out


@dataclass
class _Context:
    by_id: dict[str, Finding]
    score_numbers: set[float]
    excerpt_refs: set[str]
    themes_id: str | None = None
    keyword_checks: set[str] = field(default_factory=set)
    excerpt_words: list[list[str]] = field(default_factory=list)  # each review excerpt, normalized words
    trend_ids: set[str] = field(default_factory=set)  # findings that are Performance trends (observations)
    hidden_terms: dict[str, int | None] = field(default_factory=dict)  # search term -> Google's threshold
    yoy_metrics: dict[str, tuple[str, ...]] = field(default_factory=dict)  # finding id -> metric words (computed YoY only)
    yoy_direction: dict[str, str] = field(default_factory=dict)  # finding id -> "up" / "down" / "flat"
    yoy_years: set[str] = field(default_factory=set)  # years of the last-year windows ("2025"): naming one is a YoY claim


def _check_text(text, ctx: _Context, ids: list[str], *, action: bool, where: str) -> None:
    if not isinstance(text, str) or not text.strip():
        raise AnalysisRejected(f"empty_text:{where}")
    if len(text) > MAX_TEXT:
        raise AnalysisRejected(f"text_too_long:{where}")
    if _RANKING_RE.search(text):
        raise AnalysisRejected(f"ranking_language:{where}")
    if _COMPETITOR_RE.search(text):
        raise AnalysisRejected(f"competitor_claim:{where}")
    if _PENALTY_RE.search(text):
        raise AnalysisRejected(f"penalty_claim:{where}")
    if _UNVERIFIED_LINK_RE.search(text):
        raise AnalysisRejected(f"unverified_link_claim:{where}")
    if _CONTACT_RE.search(text):
        raise AnalysisRejected(f"contact_detail:{where}")
    if "[business name]" in text.lower() or "[link]" in text.lower() or "[name]" in text.lower():
        raise AnalysisRejected(f"placeholder_leak:{where}")
    if (ctx.trend_ids & set(ids) or _TREND_TEXT_RE.search(text)) and _CAUSAL_RE.search(text):
        raise AnalysisRejected(f"causal_claim:{where}")
    if _IMPLICIT_COMPARISON_RE.search(text):
        raise AnalysisRejected(f"unsupported_comparison:{where}")
    if _copies_excerpt(text, ctx.excerpt_words):
        raise AnalysisRejected(f"quoted_review:{where}")
    _check_hidden_counts(text, ctx, where)
    evidence = " ".join(
        json.dumps([ctx.by_id[i].detail, ctx.by_id[i].values, ctx.by_id[i].title, ctx.by_id[i].recommendation],
                   ensure_ascii=False, default=str)
        for i in ids if i in ctx.by_id
    ).lower()
    # AUDIT-3.3: only trusted text may exempt a claim — fixed check text and Google's profile data (e.g. the
    # real business name). Customer review wording (the REV_021 excerpts) never does: a complaint copied from a
    # review is exactly what the allegation rule exists to stop.
    trusted = " ".join(
        json.dumps([ctx.by_id[i].detail, {} if ctx.by_id[i].check_id == THEMES_CHECK else ctx.by_id[i].values,
                    ctx.by_id[i].title, ctx.by_id[i].recommendation], ensure_ascii=False, default=str)
        for i in ids if i in ctx.by_id
    ).lower()
    _check_claims(text, trusted, where)
    _check_year_on_year(text, ctx, ids, trusted, where)
    if ids:
        for quoted in _QUOTED_RE.findall(text):
            if quoted.strip().lower() not in evidence:
                raise AnalysisRejected(f"unsupported_quote:{where}")
    allowed = set(ctx.score_numbers) | {float(n) for n in _PERIOD_NUMBERS}
    if action:
        allowed |= {float(n) for n in _ACTION_NUMBERS}
    for fid in ids:
        f = ctx.by_id[fid]
        allowed |= _numbers_in(f.detail) | _numbers_in(f.values) | _numbers_in(f.title) | _numbers_in(f.recommendation)
    for n in _NUMBER_RE.findall(_ID_TOKEN_RE.sub(" ", text)):
        if _to_float(n) not in allowed:
            raise AnalysisRejected(f"unsupported_number:{where}")


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?;])\s+", text) if s.strip()]


def _check_claims(text: str, evidence: str, where: str) -> None:
    """AUDIT-3.2 statement-level rules. A phrase that appears verbatim in `evidence` — the cited findings'
    trusted text (catalogue text, the business's real name; never review wording) — is never a violation."""
    def unsupported(m: re.Match | None) -> bool:
        return m is not None and m.group(0).lower() not in evidence

    for m in _BRAND_TARGETING_RE.finditer(text):
        if not _NEGATION_RE.search(m.group("gap") or "") and unsupported(m):
            raise AnalysisRejected(f"brand_targeting:{where}")
    for sentence in _sentences(text):
        if unsupported(_SERIOUS_ALLEGATION_RE.search(sentence)):
            raise AnalysisRejected(f"unverified_allegation:{where}")
        if unsupported(_MILD_ALLEGATION_RE.search(sentence)) and not _ATTRIBUTION_RE.search(sentence):
            raise AnalysisRejected(f"unverified_allegation:{where}")
    if unsupported(_UNSUPPORTED_CLAIM_RE.search(text)):
        raise AnalysisRejected(f"unsupported_claim:{where}")


def _check_year_on_year(text: str, ctx: _Context, ids: list[str], trusted: str, where: str) -> None:
    """Every sentence with year-on-year wording must cite a computed year-on-year finding, name that finding's
    metric, and name no other metric. A sentence copied verbatim from trusted text (fixed check text) is exempt."""
    for sentence in _sentences(text):
        names_old_year = any(re.search(rf"\b{y}\b", sentence) for y in ctx.yoy_years)
        if not (_YOY_RE.search(sentence) or names_old_year) or sentence.strip().lower() in trusted:
            continue
        metrics = [ctx.yoy_metrics[i] for i in ids if i in ctx.yoy_metrics]
        low = sentence.lower()
        if not metrics or not any(w in low for words in metrics for w in words) or _OTHER_METRIC_RE.search(sentence):
            raise AnalysisRejected(f"unsupported_yoy:{where}")
        # When the sentence rests on the year-on-year finding alone, its direction must match the computed one.
        # (A sentence that also cites a 28-day trend may legitimately carry both directions — prompt rule 19.)
        if not ctx.trend_ids & (set(ids) - set(ctx.yoy_direction)):
            directions = {ctx.yoy_direction[i] for i in ids if i in ctx.yoy_direction}
            up, down = bool(_UP_RE.search(sentence)), bool(_DOWN_RE.search(sentence))
            if ("up" in directions and down) or ("down" in directions and up) or ("flat" in directions and (up or down)):
                raise AnalysisRejected(f"unsupported_yoy:{where}")


def _check_ids(ids, ctx: _Context, where: str, *, outcomes: tuple[Outcome, ...] | None = None) -> list[str]:
    if not isinstance(ids, list) or not ids:
        raise AnalysisRejected(f"uncited_statement:{where}")
    for fid in ids:
        if not isinstance(fid, str) or fid not in ctx.by_id:
            raise AnalysisRejected(f"unknown_finding_id:{where}")
        if outcomes is not None and ctx.by_id[fid].outcome not in outcomes:
            raise AnalysisRejected(f"miscategorised_citation:{where}")
    return ids


def _check_statement(item, ctx: _Context, where: str, *, outcomes=None, action=False, allowed_checks=None) -> None:
    if not isinstance(item, dict):
        raise AnalysisRejected(f"schema:{where}")
    ids = _check_ids(item.get("finding_ids"), ctx, where, outcomes=outcomes)
    if allowed_checks is not None and any(ctx.by_id[x].check_id not in allowed_checks for x in ids):
        raise AnalysisRejected(f"miscategorised_citation:{where}")
    _check_text(item.get("text"), ctx, ids, action=action, where=where)


def _check_priority(item, ctx: _Context, where: str) -> None:
    if not isinstance(item, dict) or not isinstance(item.get("priority"), int) or not 1 <= item["priority"] <= 5:
        raise AnalysisRejected(f"schema:{where}")
    ids = _check_ids(item.get("finding_ids"), ctx, where, outcomes=(Outcome.FAIL, Outcome.PARTIAL))
    _check_text(item.get("title"), ctx, ids, action=False, where=f"{where}.title")
    _check_text(item.get("why_it_matters"), ctx, ids, action=False, where=f"{where}.why_it_matters")
    _check_text(item.get("recommended_action"), ctx, ids, action=True, where=f"{where}.recommended_action")


def _check_domain_insight(item, ctx: _Context, where: str) -> None:
    if not isinstance(item, dict) or item.get("domain") not in {d.value for d in Domain}:
        raise AnalysisRejected(f"schema:{where}")
    ids = _check_ids(item.get("finding_ids"), ctx, where)
    if any(ctx.by_id[x].domain.value != item["domain"] for x in ids):
        raise AnalysisRejected(f"miscategorised_citation:{where}")
    _check_text(item.get("text"), ctx, ids, action=False, where=where)


def _check_review_theme(item, ctx: _Context, where: str) -> None:
    if not isinstance(item, dict) or item.get("sentiment") not in ("PRAISE", "COMPLAINT"):
        raise AnalysisRejected(f"schema:{where}")
    ids = _check_ids(item.get("finding_ids"), ctx, where)
    if ctx.themes_id is None or ctx.themes_id not in ids:
        raise AnalysisRejected(f"miscategorised_citation:{where}")
    item_refs = item.get("review_refs")
    if not isinstance(item_refs, list) or not item_refs or any(r not in ctx.excerpt_refs for r in item_refs):
        raise AnalysisRejected(f"unknown_review_ref:{where}")
    _check_text(item.get("theme"), ctx, ids, action=False, where=f"{where}.theme")
    _check_text(item.get("text"), ctx, ids, action=False, where=f"{where}.text")


def _check_hidden_counts(text: str, ctx: _Context, where: str) -> None:
    """A search term Google reports only as 'below N' must never be given N (or any number) as its count;
    the number may appear only as a bound right before it ('fewer than 15')."""
    lowered = text.lower()
    for term, threshold in ctx.hidden_terms.items():
        if term not in lowered or threshold is None:
            continue
        for m in re.finditer(rf"(?<![\w.]){threshold}(?![\w])", text):
            if not _BOUND_RE.search(text[: m.start()]):
                raise AnalysisRejected(f"hidden_count:{where}")


def _norm_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _copies_excerpt(text: str, excerpts: list[list[str]]) -> bool:
    """True when `text` repeats >= _VERBATIM_WORDS consecutive words of a review excerpt.
    Themes must summarise in the owner-facing voice, never quote a customer."""
    words = _norm_words(text)
    if len(words) < _VERBATIM_WORDS:
        return False
    grams = {tuple(words[i:i + _VERBATIM_WORDS]) for i in range(len(words) - _VERBATIM_WORDS + 1)}
    for ex in excerpts:
        if any(tuple(ex[i:i + _VERBATIM_WORDS]) in grams for i in range(len(ex) - _VERBATIM_WORDS + 1)):
            return True
    return False


def _check_plan_step(item, ctx: _Context, where: str) -> None:
    if not isinstance(item, dict) or not isinstance(item.get("week"), int) or not 1 <= item["week"] <= 4:
        raise AnalysisRejected("malformed_action_plan")
    ids = _check_ids(item.get("finding_ids"), ctx, where)
    _check_text(item.get("action"), ctx, ids, action=True, where=where)


def _check_sendlo_action(item, ctx: _Context, where: str) -> None:
    if not isinstance(item, dict):
        raise AnalysisRejected(f"schema:{where}")
    ids = _check_ids(item.get("finding_ids"), ctx, where)
    keys = {(ctx.by_id[x].sendlo_action or {}).get("key") for x in ids}
    if item.get("feature") not in SENDLO_ACTIONS or item.get("feature") not in keys:
        raise AnalysisRejected(f"unsupported_sendlo_action:{where}")
    _check_text(item.get("text"), ctx, ids, action=True, where=where)


# section -> (min items, max items, per-item check). Max may depend on the audit (no excerpts -> no themes).
_SECTIONS: dict[str, tuple] = {
    "executive_summary": (1, lambda c: 5, lambda it, c, w: _check_statement(it, c, w)),
    "strengths": (0, lambda c: 6, lambda it, c, w: _check_statement(it, c, w, outcomes=(Outcome.PASS,))),
    "opportunities": (0, lambda c: 8, lambda it, c, w: _check_statement(it, c, w, action=True)),
    "local_relevance_insights": (0, lambda c: 5, lambda it, c, w: _check_statement(it, c, w)),
    "keyword_insights": (0, lambda c: 5 if c.keyword_checks else 0,
                         lambda it, c, w: _check_statement(it, c, w, allowed_checks=c.keyword_checks)),
    "top_priorities": (0, lambda c: 5, _check_priority),
    "domain_insights": (0, lambda c: 10, _check_domain_insight),
    "review_themes": (0, lambda c: 6 if c.excerpt_refs else 0, _check_review_theme),
    "thirty_day_plan": (1, lambda c: 12, _check_plan_step),
    "sendlo_actions": (0, lambda c: 6, _check_sendlo_action),
}


def _size_error(section: str) -> AnalysisRejected:
    return AnalysisRejected("malformed_action_plan" if section == "thirty_day_plan" else f"bad_list_size:{section}")


def _hidden_terms(findings: list[Finding]) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for f in findings:
        for key in ("top_terms", "keywords"):
            for row in f.values.get(key) or []:
                if isinstance(row, dict) and row.get("below_threshold") and isinstance(row.get("keyword"), str):
                    out[row["keyword"].lower()] = row.get("threshold")
    return out


def _build_context(parsed, findings: list[Finding], score: AuditScore) -> _Context:
    if not isinstance(parsed, dict):
        raise AnalysisRejected("malformed_structured_output")
    if any(k not in parsed for k in AUDIT_AI_SCHEMA["required"]):
        raise AnalysisRejected("schema_missing_fields")
    themes = next((f for f in findings if f.check_id == THEMES_CHECK and f.outcome == Outcome.OBSERVED), None)
    return _Context(
        by_id={f.finding_id: f for f in findings},
        score_numbers=_numbers_in(_score_block(score, findings)) | {100.0},
        # Only the excerpts the AI was actually shown (unscreenable ones are withheld) may back a theme.
        excerpt_refs=set(ai_excerpt_refs(themes.values.get("excerpts") or [])) if themes else set(),
        themes_id=themes.finding_id if themes else None,
        keyword_checks={f.check_id for f in findings if f.check_id in KEYWORD_CHECKS and f.outcome not in (Outcome.NA, Outcome.UNKNOWN)},
        excerpt_words=[_norm_words(e.get("text") or "") for e in (themes.values.get("excerpts") or [])] if themes else [],
        trend_ids={f.finding_id for f in findings if f.check_id in _TREND_CHECKS},
        hidden_terms=_hidden_terms(findings),
        # Only a comparison that was actually computed (OBSERVED) supports a year-on-year claim; UNKNOWN does not.
        yoy_metrics={f.finding_id: _YOY_METRICS[f.check_id] for f in findings
                     if f.check_id in _YOY_METRICS and f.outcome == Outcome.OBSERVED},
        yoy_direction={f.finding_id: str(f.values.get("direction") or "") for f in findings
                       if f.check_id in _YOY_METRICS and f.outcome == Outcome.OBSERVED},
        yoy_years={str(d)[:4] for f in findings if f.check_id in _YOY_METRICS
                   for d in ((f.values.get("last_year_period") or {}).get("from"), (f.values.get("last_year_period") or {}).get("to")) if d},
    )


#: The only sections `sanitize_analysis` may replace wholesale with deterministic template text. An AI
#: analysis lists the replaced ones in `deterministic_sections`; any other value is invalid.
DETERMINISTIC_SECTIONS = ("executive_summary", "overall_interpretation")


def _strip_to_schema(parsed: dict) -> dict:
    """Only the keys the AI schema defines (top level and per item) — so a model can never supply Sendlo's own
    metadata (`deterministic_sections`, a priority's `deterministic`/`confidence`/`evidence`, ...)."""
    out = {}
    for key, spec in AUDIT_AI_SCHEMA["properties"].items():
        value = parsed.get(key)
        props = (spec.get("items") or spec).get("properties") or {}
        if spec.get("type") == "array" and isinstance(value, list):
            value = [{k: v for k, v in it.items() if k in props} if isinstance(it, dict) else it for it in value]
        elif spec.get("type") == "object" and isinstance(value, dict):
            value = {k: v for k, v in value.items() if k in props}
        out[key] = value
    return out


def _check_metadata(parsed: dict, findings: list[Finding], score: AuditScore) -> None:
    """`deterministic_sections` names only sections that hold the exact template text; a `deterministic`
    priority card / plan step holds only its single finding's fixed catalogue text."""
    sections = parsed.get("deterministic_sections")
    if sections is not None:
        if (not isinstance(sections, list) or len(set(sections)) != len(sections)
                or any(s not in DETERMINISTIC_SECTIONS for s in sections)):
            raise AnalysisRejected("schema:deterministic_sections")
        if sections:
            template = template_analysis(findings=findings, score=score)
            if any(parsed[s] != template[s] for s in sections):
                raise AnalysisRejected("schema:deterministic_sections")
    by_id = {f.finding_id: f for f in findings}
    for p in parsed["top_priorities"]:
        if isinstance(p, dict) and "deterministic" in p:
            f = by_id.get((p.get("finding_ids") or [None])[0])
            if (p["deterministic"] is not True or len(p["finding_ids"]) != 1 or f is None or p["title"] != f.title
                    or p["recommended_action"] != f.recommendation[:MAX_TEXT]):
                raise AnalysisRejected("schema:top_priorities.deterministic")
    for step in parsed["thirty_day_plan"]:
        if isinstance(step, dict) and "deterministic" in step:
            f = by_id.get((step.get("finding_ids") or [None])[0])
            if step["deterministic"] is not True or len(step["finding_ids"]) != 1 or f is None \
                    or step["action"] != f.recommendation[:MAX_TEXT]:
                raise AnalysisRejected("schema:thirty_day_plan.deterministic")


def validate_analysis(parsed, *, findings: list[Finding], score: AuditScore) -> dict:
    """Strict gate. Returns the analysis unchanged when EVERY statement is valid; raises `AnalysisRejected`."""
    ctx = _build_context(parsed, findings, score)
    _check_statement(parsed["overall_interpretation"], ctx, "overall_interpretation")
    for section, (min_items, max_items, check) in _SECTIONS.items():
        items = parsed[section]
        if not isinstance(items, list) or not min_items <= len(items) <= max_items(ctx):
            raise _size_error(section)
        for i, item in enumerate(items):
            check(item, ctx, f"{section}[{i}]")
    _check_metadata(parsed, findings, score)
    return parsed


#: Grounding failures confined to ONE statement: that statement is dropped (never shown), the rest is kept.
#: Every other failure — ranking/competitor/penalty/contact/placeholder language, schema or size errors,
#: a bad overall interpretation — still rejects the whole answer.
DROPPABLE_REASONS = (
    "unsupported_number", "miscategorised_citation", "uncited_statement", "unknown_finding_id",
    "unknown_review_ref", "unsupported_sendlo_action", "empty_text", "text_too_long",
    # AUDIT-3: grounding of quotes, review privacy and trend interpretation — one statement, not the answer.
    "unsupported_quote", "quoted_review", "causal_claim", "duplicate_priority",
    # A placeholder in one statement (e.g. a brand search term the privacy scrub shows as "[business name]")
    # invalidates that statement only; it is still never shown. The overall interpretation stays strict.
    "placeholder_leak", "list_overflow",
    # AUDIT-3.1
    "unsupported_comparison", "hidden_count",
    # AUDIT-3.4
    "unsupported_yoy",
    # AUDIT-3.2
    "brand_targeting", "unverified_allegation", "unsupported_claim",
)
MAX_DROPPED_SHARE = 0.25


def sanitize_analysis(parsed, *, findings: list[Finding], score: AuditScore) -> tuple[dict, list[str]]:
    """Drops statements that fail a grounding rule and returns `(analysis, dropped_reasons)`. The result is
    then passed through the strict `validate_analysis`, so everything returned is fully valid. Rejects the
    whole answer on any non-droppable failure, when more than `MAX_DROPPED_SHARE` of the statements fail,
    or when every top priority fails."""
    ctx = _build_context(parsed, findings, score)
    parsed = _strip_to_schema(parsed)
    cleaned = dict(parsed)
    dropped: list[str] = []
    deterministic: list[str] = []
    template: dict | None = None
    total = 1
    try:
        _check_statement(parsed["overall_interpretation"], ctx, "overall_interpretation")
    except AnalysisRejected as exc:
        if not exc.reason.startswith(DROPPABLE_REASONS):
            raise  # a safety rule rejects the whole answer, as before
        dropped.append(exc.reason)
        template = template_analysis(findings=findings, score=score)
        cleaned["overall_interpretation"] = template["overall_interpretation"]
        deterministic.append("overall_interpretation")
    for section, (_min, max_items, check) in _SECTIONS.items():
        items = parsed[section]
        if not isinstance(items, list):
            raise _size_error(section)
        if len(items) > max_items(ctx):
            # Too many items — or any item where the audit has no data for the section (no review excerpts,
            # no search terms): the extras are removed and never shown, not the whole answer.
            dropped.extend(f"list_overflow:{section}[{i}]" for i in range(max_items(ctx), len(items)))
            total += len(items) - max_items(ctx)
            items = items[: max_items(ctx)]
        total += len(items)
        kept = []
        for i, item in enumerate(items):
            try:
                check(item, ctx, f"{section}[{i}]")
            except AnalysisRejected as exc:
                if not exc.reason.startswith(DROPPABLE_REASONS):
                    raise
                dropped.append(exc.reason)
                continue
            kept.append(item)
        if section == "top_priorities":
            # The same underlying problem twice: keep the earlier (higher) card only.
            unique, seen = [], []
            for p in sorted(kept, key=lambda p: p["priority"]):
                ids = set(p["finding_ids"])
                if any(ids <= earlier for earlier in seen):
                    dropped.append(f"duplicate_priority:top_priorities[{p['priority']}]")
                    continue
                seen.append(ids)
                unique.append(p)
            kept = unique
        if section == "top_priorities" and items and not kept:
            raise AnalysisRejected("too_many_invalid_statements:top_priorities")
        if section == "top_priorities":
            kept = [{**p, "priority": n} for n, p in enumerate(sorted(kept, key=lambda p: p["priority"]), start=1)]
        cleaned[section] = kept
    if len(dropped) > MAX_DROPPED_SHARE * total:
        raise AnalysisRejected("too_many_invalid_statements")
    if not cleaned["executive_summary"]:
        # Every summary statement failed a grounding rule: use the deterministic summary for this section
        # only, and say so. The rest of the answer is independently validated AI output.
        template = template or template_analysis(findings=findings, score=score)
        cleaned["executive_summary"] = template["executive_summary"]
        deterministic.append("executive_summary")
    if deterministic:
        cleaned["deterministic_sections"] = deterministic
    return validate_analysis(cleaned, findings=findings, score=score), dropped


# ------------------------------------------------- deterministic finalisation (AUDIT-3)
_MAX_PRIORITIES = 5
_MAX_PLAN_STEPS = 12


def finalize_analysis(analysis: dict, *, findings: list[Finding], score: AuditScore) -> dict:
    """Deterministic facts added to an already-valid analysis (AI or template):

    - every FAILED risk finding (the ones that cap the score) leads the top priorities and the 30-day plan,
      using its fixed catalogue text, so a model can never leave the most urgent issue out;
    - each priority gains `confidence` (lowest of its cited findings), `sendlo_can_assist` (a cited finding
      has a Sendlo feature that helps today), `owner_action_required` (some part must be done by the owner
      outside Sendlo, e.g. on Google) and `evidence` (the cited findings' measured detail).

    The result must still pass `validate_analysis`; if it ever did not, the input is returned unchanged."""
    by_id = {f.finding_id: f for f in findings}
    order = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2, Severity.LOW: 3, Severity.INFO: 4}
    # Exactly the findings that trigger the risk gate (scoring.py): FAILED critical/high risk checks.
    risks = sorted((f for f in findings if f.domain == Domain.RISK and f.outcome == Outcome.FAIL
                    and f.severity in (Severity.CRITICAL, Severity.HIGH)), key=lambda f: order[f.severity])
    risk_ids = {f.finding_id for f in risks}
    out = copy.deepcopy(analysis)
    priorities = sorted(out.get("top_priorities") or [], key=lambda p: p["priority"])
    cited = {i for p in priorities for i in p["finding_ids"]}
    # Inserted cards and plan steps are fixed catalogue text, flagged `deterministic: true` (AUDIT-3.2).
    forced = [{"priority": 0, "title": f.title, "why_it_matters": (f.detail or f.title)[:MAX_TEXT],
               "recommended_action": f.recommendation[:MAX_TEXT], "finding_ids": [f.finding_id], "deterministic": True}
              for f in risks if f.finding_id not in cited]
    # A risk the AI did cite but ranked lower moves to the front (stable order otherwise).
    risk_first = [p for p in priorities if risk_ids & set(p["finding_ids"])]
    others = [p for p in priorities if not risk_ids & set(p["finding_ids"])]
    priorities = (forced + risk_first + others)[:_MAX_PRIORITIES]
    plan = list(out.get("thirty_day_plan") or [])
    week_one = {i for step in plan if step["week"] == 1 for i in step["finding_ids"]}
    plan = ([{"week": 1, "action": f.recommendation[:MAX_TEXT], "finding_ids": [f.finding_id], "deterministic": True}
             for f in risks if f.finding_id not in week_one] + plan)[:_MAX_PLAN_STEPS]
    enriched = []
    for n, p in enumerate(priorities, start=1):
        fs = [by_id[i] for i in p["finding_ids"] if i in by_id]
        assist = any((f.sendlo_action or {}).get("type") == "SENDLO_AVAILABLE" for f in fs)
        enriched.append({**p, "priority": n,
                         "confidence": round(min((f.confidence for f in fs), default=0.0), 2),
                         "sendlo_can_assist": assist,
                         "owner_action_required": any((f.sendlo_action or {}).get("type") != "SENDLO_AVAILABLE" for f in fs),
                         "evidence": [f.detail for f in fs if f.detail][:3]})
    out["top_priorities"] = enriched
    out["thirty_day_plan"] = plan
    try:
        return validate_analysis(out, findings=findings, score=score)
    except AnalysisRejected as exc:
        logger.warning("gmb_audit.finalize_rejected", extra={"reason": exc.reason})
        return analysis


# -------------------------------------------------------- template fallback
_IMPORTANCE = {Severity.CRITICAL: 4, Severity.HIGH: 3, Severity.MEDIUM: 2, Severity.LOW: 1, Severity.INFO: 0}


def _priority_findings(findings: list[Finding]) -> list[Finding]:
    from app.services.audit.registry import DOMAIN_WEIGHTS

    candidates = [f for f in findings if f.outcome in (Outcome.FAIL, Outcome.PARTIAL) and f.severity != Severity.INFO]

    def key(f: Finding):
        risk = 1 if f.domain == Domain.RISK else 0
        return (risk, _IMPORTANCE[f.severity], 1 if f.outcome == Outcome.FAIL else 0, DOMAIN_WEIGHTS.get(f.domain, 0))

    return sorted(candidates, key=key, reverse=True)


def template_analysis(*, findings: list[Finding], score: AuditScore) -> dict:
    """Deterministic analysis in the same shape as the AI output — built only
    from catalogue text, finding detail lines and scores, so it always passes
    `validate_analysis`."""
    priorities = _priority_findings(findings)[:5]
    strengths = [f for f in findings if f.outcome == Outcome.PASS and f.severity in (Severity.CRITICAL, Severity.HIGH)][:5]
    counts = finding_counts(findings)
    anchor = priorities or strengths or [f for f in findings if f.outcome != Outcome.NA][:1]
    anchor_ids = [f.finding_id for f in anchor[:3]]

    if score.overall_score is None:
        headline = "There was not enough data in this audit to calculate an overall profile health score."
    elif score.risk_gate == "CRITICAL":
        headline = "Action required: a critical profile risk was found, so the health score is capped until it is resolved."
    else:
        headline = f"Your Google Business Profile health score is {score.overall_score} out of 100."
    summary = [{"text": headline, "finding_ids": anchor_ids}]
    if priorities:
        summary.append({
            "text": f"The audit found {counts['high_priority_issues']} high-priority issues and "
                    f"{counts['medium_priority_opportunities']} medium-priority opportunities.",
            "finding_ids": [f.finding_id for f in priorities[:3]],
        })

    def statement(f: Finding) -> dict:
        text = f"{f.title}: {f.detail}" if f.detail else f.title
        return {"text": text[:MAX_TEXT], "finding_ids": [f.finding_id]}

    weeks = []
    for i, f in enumerate(priorities):
        weeks.append({"week": min(4, i + 1), "action": f.recommendation[:MAX_TEXT], "finding_ids": [f.finding_id]})
    if not weeks:
        weeks.append({"week": 1, "action": "Keep your profile details, photos and posts up to date.", "finding_ids": anchor_ids})

    actions: dict[str, dict] = {}
    for f in priorities + [f for f in findings if f.sendlo_action and f.sendlo_action["type"] == "SENDLO_AVAILABLE"]:
        if f.sendlo_action and f.sendlo_action["key"] not in actions and len(actions) < 6:
            actions[f.sendlo_action["key"]] = {"feature": f.sendlo_action["key"], "text": f.sendlo_action["label"], "finding_ids": [f.finding_id]}

    by_domain: dict[Domain, list[Finding]] = {}
    for f in priorities:
        by_domain.setdefault(f.domain, []).append(f)
    domain_insights = [
        {"domain": d.value, "text": f"{DOMAIN_LABELS[d]}: {fs[0].title}." + (f" {fs[0].detail}." if fs[0].detail else ""), "finding_ids": [fs[0].finding_id]}
        for d, fs in by_domain.items()
    ]
    for item in domain_insights:
        item["text"] = item["text"][:MAX_TEXT]

    keyword = [f for f in findings if f.check_id in ("REL_007",) and f.outcome in (Outcome.PASS, Outcome.PARTIAL)]
    relevance = [f for f in findings if f.domain == Domain.LOCAL_RELEVANCE and f.outcome in (Outcome.FAIL, Outcome.PARTIAL)]
    return {
        "executive_summary": summary,
        "overall_interpretation": {
            "text": "This score reflects the health and completeness of your Google Business Profile and your own observed performance. It does not measure where your business appears in Google search results.",
            "finding_ids": anchor_ids,
        },
        "strengths": [statement(f) for f in strengths],
        "top_priorities": [
            {"priority": i + 1, "title": f.title, "why_it_matters": (f.detail or f.title)[:MAX_TEXT],
             "recommended_action": f.recommendation[:MAX_TEXT], "finding_ids": [f.finding_id]}
            for i, f in enumerate(priorities)
        ],
        "opportunities": [statement(f) for f in _priority_findings(findings)[5:10]],
        "domain_insights": domain_insights,
        "review_themes": [],
        "local_relevance_insights": [statement(f) for f in relevance[:3]],
        "keyword_insights": [statement(f) for f in keyword[:2]],
        "thirty_day_plan": weeks,
        "sendlo_actions": list(actions.values()),
    }


# ----------------------------------------------------------------- runner
@dataclass
class AnalysisOutcome:
    status: str  # AI | TEMPLATE
    analysis: dict
    fallback_reason: str | None = None
    provider: str | None = None
    model: str | None = None


class AuditAnalyzer:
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
            per_provider_seconds=self._settings.gmb_audit_ai_provider_timeout_seconds,
            chain_seconds=self._settings.gmb_audit_ai_chain_timeout_seconds,
        )

    async def analyze(self, *, findings: list[Finding], score: AuditScore, ai_input: dict) -> AnalysisOutcome:
        def fallback(reason: str) -> AnalysisOutcome:
            template = finalize_analysis(template_analysis(findings=findings, score=score), findings=findings, score=score)
            return AnalysisOutcome("TEMPLATE", template, reason)

        mode = self._settings.gmb_audit_ai_provider
        if mode in ("template", "none"):
            return fallback(f"ai_{mode}")
        try:
            router = await self._router()
        except Exception:  # noqa: BLE001 - provider config unavailable must not fail the audit
            logger.warning("gmb_audit.ai_config_unavailable")
            return fallback("provider_config_unavailable")
        if router is None:
            return fallback("no_usable_provider")

        from sendlo_ai import AIOutputRejected, ProviderError

        rejections: list[str] = []
        accepted: dict = {}

        def _validate(res) -> None:
            if res.finish_reason == "length":
                rejections.append("truncated_output")
                raise AIOutputRejected(malformed=True, reason="truncated_output")
            try:
                accepted["analysis"], accepted["dropped"] = sanitize_analysis(res.parsed, findings=findings, score=score)
            except AnalysisRejected as exc:
                rejections.append(exc.reason)
                raise AIOutputRejected(malformed=exc.reason == "malformed_structured_output", reason=exc.reason) from exc

        system, user = build_messages(ai_input)
        try:
            rr = await router.run(
                system=system,
                user=user,
                max_output_tokens=self._settings.gmb_audit_ai_max_output_tokens,
                json_schema=AUDIT_AI_SCHEMA,
                validate=_validate,
                log_context={"capability": "gmb_audit"},
            )
        except ProviderError as exc:
            reason = rejections[-1] if rejections else f"provider_error:{getattr(exc.kind, 'value', exc.kind)}"
            logger.warning("gmb_audit.ai_fallback", extra={"reason": reason})
            return fallback(reason[:64])
        except Exception:  # noqa: BLE001 - any AI failure -> deterministic report
            logger.exception("gmb_audit.ai_unexpected_error")
            return fallback("ai_unexpected_error")
        if accepted.get("dropped"):
            # Reason codes only (rule + field path) — never statement text.
            logger.info("gmb_audit.ai_statements_dropped", extra={"count": len(accepted["dropped"]),
                                                                    "reasons": accepted["dropped"][:20]})
        final = finalize_analysis(accepted["analysis"], findings=findings, score=score)
        return AnalysisOutcome("AI", final, None, rr.provider, rr.result.model or rr.model)
