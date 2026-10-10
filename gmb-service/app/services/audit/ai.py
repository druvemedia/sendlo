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

import json
import re
from dataclasses import dataclass, field

from app.services.audit.engine import Finding
from app.services.audit.registry import DOMAIN_LABELS, SENDLO_ACTIONS, Domain, Outcome, Severity
from app.services.audit.scoring import AuditScore
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_ai")

AI_PROMPT_VERSION = "audit-3"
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
    "17. Verification: restate only the state the cited finding reports; never speculate about why."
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


def build_ai_input(*, findings: list[Finding], score: AuditScore, primary_category: str | None,
                   locality: str | None, early_stage: bool, unavailable_sources: list[str],
                   business_name: str | None = None) -> dict:
    terms = [business_name] if business_name and len(business_name.strip()) > 2 else []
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
    return {
        "business": {"primary_category": primary_category, "locality": locality, "early_stage_profile": early_stage},
        "search_term_finding_ids": search_term_ids,
        "scores": _score_block(score, findings),
        "unavailable_data": unavailable_sources,
        "findings": items,
        "review_excerpts": {"finding_id": next((f.finding_id for f in findings if f.check_id == THEMES_CHECK), None),
                            "excerpts": _scrub(excerpts, terms)},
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
    if "[business name]" in text.lower() or "[link]" in text.lower():
        raise AnalysisRejected(f"placeholder_leak:{where}")
    allowed = set(ctx.score_numbers) | {float(n) for n in _PERIOD_NUMBERS}
    if action:
        allowed |= {float(n) for n in _ACTION_NUMBERS}
    for fid in ids:
        f = ctx.by_id[fid]
        allowed |= _numbers_in(f.detail) | _numbers_in(f.values) | _numbers_in(f.title) | _numbers_in(f.recommendation)
    for n in _NUMBER_RE.findall(_ID_TOKEN_RE.sub(" ", text)):
        if _to_float(n) not in allowed:
            raise AnalysisRejected(f"unsupported_number:{where}")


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


def _build_context(parsed, findings: list[Finding], score: AuditScore) -> _Context:
    if not isinstance(parsed, dict):
        raise AnalysisRejected("malformed_structured_output")
    if any(k not in parsed for k in AUDIT_AI_SCHEMA["required"]):
        raise AnalysisRejected("schema_missing_fields")
    themes = next((f for f in findings if f.check_id == THEMES_CHECK and f.outcome == Outcome.OBSERVED), None)
    return _Context(
        by_id={f.finding_id: f for f in findings},
        score_numbers=_numbers_in(_score_block(score, findings)) | {100.0},
        excerpt_refs={e.get("ref") for e in (themes.values.get("excerpts") or [])} if themes else set(),
        themes_id=themes.finding_id if themes else None,
        keyword_checks={f.check_id for f in findings if f.check_id in KEYWORD_CHECKS and f.outcome not in (Outcome.NA, Outcome.UNKNOWN)},
    )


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
    return parsed


#: Grounding failures confined to ONE statement: that statement is dropped (never shown), the rest is kept.
#: Every other failure — ranking/competitor/penalty/contact/placeholder language, schema or size errors,
#: a bad overall interpretation — still rejects the whole answer.
DROPPABLE_REASONS = (
    "unsupported_number", "miscategorised_citation", "uncited_statement", "unknown_finding_id",
    "unknown_review_ref", "unsupported_sendlo_action", "empty_text", "text_too_long",
)
MAX_DROPPED_SHARE = 0.25


def sanitize_analysis(parsed, *, findings: list[Finding], score: AuditScore) -> tuple[dict, list[str]]:
    """Drops statements that fail a grounding rule and returns `(analysis, dropped_reasons)`. The result is
    then passed through the strict `validate_analysis`, so everything returned is fully valid. Rejects the
    whole answer on any non-droppable failure, when more than `MAX_DROPPED_SHARE` of the statements fail,
    or when every top priority fails."""
    ctx = _build_context(parsed, findings, score)
    _check_statement(parsed["overall_interpretation"], ctx, "overall_interpretation")
    cleaned = dict(parsed)
    dropped: list[str] = []
    total = 1
    for section, (_min, max_items, check) in _SECTIONS.items():
        items = parsed[section]
        if not isinstance(items, list) or len(items) > max_items(ctx):
            raise _size_error(section)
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
        if section == "top_priorities" and items and not kept:
            raise AnalysisRejected("too_many_invalid_statements:top_priorities")
        if section == "top_priorities":
            kept = [{**p, "priority": n} for n, p in enumerate(sorted(kept, key=lambda p: p["priority"]), start=1)]
        cleaned[section] = kept
    if len(dropped) > MAX_DROPPED_SHARE * total:
        raise AnalysisRejected("too_many_invalid_statements")
    return validate_analysis(cleaned, findings=findings, score=score), dropped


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
            return AnalysisOutcome("TEMPLATE", template_analysis(findings=findings, score=score), reason)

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
        return AnalysisOutcome("AI", accepted["analysis"], None, rr.provider, rr.result.model or rr.model)
