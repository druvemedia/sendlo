"""GMB-AUDIT-1 AI layer: validator rules, the deterministic template fallback,
and the analyzer end-to-end through the REAL `sendlo_ai.ProviderRouter` driven
by scripted fake adapters (so the router's own fallback policy is exercised)."""

from __future__ import annotations

import copy
import json

import pytest

from app.core.config import get_settings
from app.services.audit.ai import (
    AUDIT_AI_SCHEMA,
    AnalysisRejected,
    AuditAnalyzer,
    build_ai_input,
    sanitize_analysis,
    template_analysis,
    validate_analysis,
)
from app.services.audit.engine import run_checks
from app.services.audit.registry import Outcome
from app.services.audit.scoring import score_audit
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderRouter
from sendlo_ai.providers.base import ProviderAdapter
from sendlo_ai.router import ProviderPlan
from tests.audit_test_utils import build_snapshot, raw_posts, raw_reviews, ts

pytestmark = pytest.mark.asyncio


def _audit(**kw):
    posts = [dict(p, createTime=ts(47 + i)) for i, p in enumerate(raw_posts(2))]
    reviews = raw_reviews(12)
    reviews[0].update(starRating="TWO", createTime=ts(15))
    reviews[0].pop("reviewReply")
    snap = build_snapshot(posts=posts, reviews=reviews, **kw)
    findings = run_checks(snap)
    return snap, findings, score_audit(findings)


def _id(findings, check_id):
    return next(f.finding_id for f in findings if f.check_id == check_id)


def _valid_ai_output(findings, score) -> dict:
    """A realistic, VALID model answer citing real findings and numbers."""
    pst2, rev8, rev21 = _id(findings, "PST_002"), _id(findings, "REV_008"), _id(findings, "REV_021")
    prf1, cat1 = _id(findings, "PRF_001"), _id(findings, "CAT_001")
    return {
        "executive_summary": [
            {"text": f"Your profile health score is {score.overall_score} out of 100, with strong basics but stale posting.", "finding_ids": [pst2, prf1]},
        ],
        "overall_interpretation": {"text": "Core business information is complete; content activity and one negative review need attention.", "finding_ids": [pst2, rev8]},
        "strengths": [{"text": "Your business name and primary category are set correctly.", "finding_ids": [prf1, cat1]}],
        "top_priorities": [
            {"priority": 1, "title": "Reply to the unanswered negative review", "why_it_matters": "1 negative review has no reply.",
             "recommended_action": "Reply calmly within 2 days and invite the customer to talk.", "finding_ids": [rev8]},
            {"priority": 2, "title": "Post again on Google", "why_it_matters": "Your last live post was 47 days ago.",
             "recommended_action": "Publish a post this week and then every 7 days.", "finding_ids": [pst2]},
        ],
        "opportunities": [{"text": "A recurring post series would keep the profile active.", "finding_ids": [pst2]}],
        "domain_insights": [{"domain": "POSTS", "text": "Posting has gone quiet for 47 days.", "finding_ids": [pst2]}],
        "review_themes": [{"theme": "Friendly staff", "sentiment": "PRAISE", "text": "Customers mention friendly staff and good haircuts.",
                           "finding_ids": [rev21], "review_refs": ["R1", "R2"]}],
        "local_relevance_insights": [],
        "keyword_insights": [],
        "thirty_day_plan": [{"week": 1, "action": "Reply to the negative review.", "finding_ids": [rev8]},
                            {"week": 2, "action": "Publish 2 posts about your haircut services.", "finding_ids": [pst2]}],
        "sendlo_actions": [{"feature": "POST_SERIES", "text": "Set up a weekly post series in Sendlo.", "finding_ids": [pst2]}],
    }


# ------------------------------------------------------------------- input
async def test_ai_input_contains_findings_but_no_reviewer_data_or_business_name():
    snap, findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Beauty Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=["PERFORMANCE"],
                              business_name=snap.profile.title)
    dumped = json.dumps(ai_input)
    assert "Customer 0" not in dumped  # reviewer display names never reach the AI
    assert "Skyra Beauty Parlour" not in dumped  # business name is not needed
    assert "accounts/1/locations" not in dumped  # no Google resource ids
    assert ai_input["review_excerpts"]["excerpts"] and len(ai_input["review_excerpts"]["excerpts"]) <= 15
    assert all(f["outcome"] != "NA" for f in ai_input["findings"])
    assert ai_input["scores"]["finding_counts"]["high_priority_issues"] >= 1


async def test_review_excerpts_are_redacted():
    reviews = raw_reviews(5)
    reviews[0]["comment"] = "Great! Call me on +91 98765 43210 or mail a@b.com, see www.x.com"
    snap = build_snapshot(reviews=reviews)
    f = next(x for x in run_checks(snap) if x.check_id == "REV_021")
    text = " ".join(e["text"] for e in f.values["excerpts"])
    assert "98765" not in text and "a@b.com" not in text and "www.x.com" not in text


# --------------------------------------------------------------- validator
async def test_valid_output_passes():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    assert validate_analysis(out, findings=findings, score=score) is out


async def test_template_fallback_always_passes_its_own_validator():
    for kw in ({}, {"posts": []}, {"reviews": [], "total_reviews": 0, "average_rating": None}):
        snap = build_snapshot(**kw)
        findings = run_checks(snap)
        score = score_audit(findings)
        validate_analysis(template_analysis(findings=findings, score=score), findings=findings, score=score)


def _mutate(path, value):
    def apply(out):
        target = out
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return out
    return apply


@pytest.mark.parametrize("mutation,reason", [
    (lambda o: "not json", "malformed_structured_output"),
    (lambda o: {k: v for k, v in o.items() if k != "thirty_day_plan"}, "schema_missing_fields"),
    (_mutate(["strengths", 0, "finding_ids"], ["F-999"]), "unknown_finding_id"),
    (_mutate(["strengths", 0, "finding_ids"], []), "uncited_statement"),
    (_mutate(["top_priorities", 1, "why_it_matters"], "Your last live post was 52 days ago."), "unsupported_number"),
    (_mutate(["executive_summary", 0, "text"], "Fixing this will help you rank higher on Google Maps."), "ranking_language"),
    (_mutate(["executive_summary", 0, "text"], "You can reach the #1 spot locally."), "ranking_language"),
    (_mutate(["opportunities", 0, "text"], "Your competitors post more often than you."), "competitor_claim"),
    (_mutate(["opportunities", 0, "text"], "Google penalized your profile for inactivity."), "penalty_claim"),
    (_mutate(["opportunities", 0, "text"], "Visit https://skyra.example to book."), "contact_detail"),
    (_mutate(["strengths", 0, "text"], "[business name] has a complete profile."), "placeholder_leak"),
    (_mutate(["thirty_day_plan", 0, "week"], 6), "malformed_action_plan"),
    (_mutate(["thirty_day_plan"], []), "malformed_action_plan"),
    (_mutate(["review_themes", 0, "review_refs"], ["R99"]), "unknown_review_ref"),
    (_mutate(["sendlo_actions", 0, "feature"], "REVIEW_COLLECTOR"), "unsupported_sendlo_action"),
    (_mutate(["domain_insights", 0, "domain"], "PHOTOS"), "miscategorised_citation"),
])
async def test_validator_rejections(mutation, reason):
    _, findings, score = _audit()
    out = mutation(copy.deepcopy(_valid_ai_output(findings, score)))
    with pytest.raises(AnalysisRejected) as exc:
        validate_analysis(out, findings=findings, score=score)
    assert exc.value.reason.startswith(reason)


# --------------------------------------------------------------- sanitizer
@pytest.mark.parametrize("mutation,reason,section", [
    (_mutate(["strengths", 0, "finding_ids"], ["F-999"]), "unknown_finding_id", "strengths"),
    (_mutate(["strengths", 0, "finding_ids"], []), "uncited_statement", "strengths"),
    (_mutate(["top_priorities", 1, "why_it_matters"], "Your last live post was 52 days ago."), "unsupported_number", "top_priorities"),
    (_mutate(["review_themes", 0, "review_refs"], ["R99"]), "unknown_review_ref", "review_themes"),
    (_mutate(["sendlo_actions", 0, "feature"], "REVIEW_COLLECTOR"), "unsupported_sendlo_action", "sendlo_actions"),
    (_mutate(["domain_insights", 0, "domain"], "PHOTOS"), "miscategorised_citation", "domain_insights"),
    # AUDIT-3: a placeholder in one statement drops that statement (still never shown).
    (_mutate(["strengths", 0, "text"], "[business name] has a complete profile."), "placeholder_leak", "strengths"),
])
async def test_sanitizer_drops_a_statement_that_fails_a_grounding_rule(mutation, reason, section):
    _, findings, score = _audit()
    original = _valid_ai_output(findings, score)
    out = mutation(copy.deepcopy(original))
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert len(dropped) == 1 and dropped[0].startswith(reason)
    assert len(cleaned[section]) == len(original[section]) - 1
    assert validate_analysis(cleaned, findings=findings, score=score) is cleaned


@pytest.mark.parametrize("mutation,reason", [
    (_mutate(["executive_summary", 0, "text"], "Fixing this will help you rank higher on Google Maps."), "ranking_language"),
    (_mutate(["opportunities", 0, "text"], "Your competitors post more often than you."), "competitor_claim"),
    (_mutate(["opportunities", 0, "text"], "Google penalized your profile for inactivity."), "penalty_claim"),
    (_mutate(["opportunities", 0, "text"], "Visit https://skyra.example to book."), "contact_detail"),
    (_mutate(["overall_interpretation", "text"], "This will push you to the top of Google."), "ranking_language"),
    (_mutate(["thirty_day_plan", 0, "week"], 6), "malformed_action_plan"),
    (lambda o: "not json", "malformed_structured_output"),
])
async def test_sanitizer_still_rejects_safety_and_structure_failures_outright(mutation, reason):
    _, findings, score = _audit()
    out = mutation(copy.deepcopy(_valid_ai_output(findings, score)))
    with pytest.raises(AnalysisRejected) as exc:
        sanitize_analysis(out, findings=findings, score=score)
    assert exc.value.reason.startswith(reason)


async def test_an_unusable_summary_or_interpretation_is_replaced_deterministically_and_labelled():
    """AUDIT-3.1: a grounding failure in a required section no longer discards the whole AI answer — that
    section alone is replaced by the deterministic text and listed in `deterministic_sections`."""
    _, findings, score = _audit()
    template = template_analysis(findings=findings, score=score)
    out = _valid_ai_output(findings, score)
    out["executive_summary"][0]["finding_ids"] = []  # the only summary statement
    out["overall_interpretation"]["text"] = "[business name] has a complete profile."
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["executive_summary"] == template["executive_summary"]
    assert cleaned["overall_interpretation"] == template["overall_interpretation"]
    assert cleaned["deterministic_sections"] == ["overall_interpretation", "executive_summary"]
    assert "[business name]" not in json.dumps(cleaned)
    assert cleaned["top_priorities"] == out["top_priorities"]  # the validated AI priorities are kept
    validate_analysis(cleaned, findings=findings, score=score)


async def test_every_priority_failing_still_rejects():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    for p in out["top_priorities"]:
        p["finding_ids"] = []
    with pytest.raises(AnalysisRejected, match="too_many_invalid_statements:top_priorities"):
        sanitize_analysis(out, findings=findings, score=score)


async def test_sanitizer_renumbers_priorities_after_a_drop():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["top_priorities"][0]["finding_ids"] = ["F-999"]
    cleaned, _ = sanitize_analysis(out, findings=findings, score=score)
    assert [p["priority"] for p in cleaned["top_priorities"]] == [1]
    assert cleaned["top_priorities"][0]["title"] == "Post again on Google"


async def test_a_true_number_cited_from_the_wrong_finding_is_rejected():
    # Live failure mode: the review count is real, but the statement cites a profile finding.
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["strengths"][0]["text"] = "Your last live post was 47 days ago."  # 47 belongs to PST_002, not PRF_001/CAT_001
    with pytest.raises(AnalysisRejected, match="unsupported_number:strengths"):
        validate_analysis(out, findings=findings, score=score)


async def test_thousands_separators_are_one_number_but_never_hide_digits():
    from app.services.audit.ai import _NUMBER_RE
    assert _NUMBER_RE.findall("1,466 reviews, 4.8 average") == ["1,466", "4.8"]
    assert _NUMBER_RE.findall("weeks 1,2 and 3") == ["1", "2", "3"]  # a list is not a grouped number
    assert _NUMBER_RE.findall("1,23 and 1,2345") == ["1", "23", "1", "2345"]
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["domain_insights"][0]["text"] = "Posting has gone quiet for 47,123 days."  # one number, 47123 — the real 47 can't vouch for it
    with pytest.raises(AnalysisRejected, match="unsupported_number"):
        validate_analysis(out, findings=findings, score=score)


async def test_template_needs_no_sanitizing():
    _, findings, score = _audit()
    template = template_analysis(findings=findings, score=score)
    cleaned, dropped = sanitize_analysis(copy.deepcopy(template), findings=findings, score=score)
    assert dropped == [] and cleaned == template


async def test_valid_thirty_day_plan_is_accepted():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    assert sanitize_analysis(out, findings=findings, score=score)[1] == []
    assert [s["week"] for s in out["thirty_day_plan"]] == [1, 2]


async def test_finding_and_review_ids_in_text_are_not_treated_as_numbers():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["opportunities"][0]["text"] = f"See {_id(findings, 'PST_002')}: a recurring series (R3 mentions it) would help."
    validate_analysis(out, findings=findings, score=score)


async def test_strengths_may_not_cite_failing_findings():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["strengths"][0]["finding_ids"] = [_id(findings, "REV_008")]
    with pytest.raises(AnalysisRejected, match="miscategorised_citation"):
        validate_analysis(out, findings=findings, score=score)


async def test_priorities_may_not_cite_passing_findings():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["top_priorities"][0]["finding_ids"] = [_id(findings, "PRF_001")]
    with pytest.raises(AnalysisRejected, match="miscategorised_citation"):
        validate_analysis(out, findings=findings, score=score)


async def test_keyword_insights_must_be_empty_without_keyword_data():
    _, findings, score = _audit()
    out = _valid_ai_output(findings, score)
    out["keyword_insights"] = [{"text": "People search for hair colouring.", "finding_ids": [_id(findings, "PST_002")]}]
    with pytest.raises(AnalysisRejected, match="bad_list_size:keyword_insights"):
        validate_analysis(out, findings=findings, score=score)


async def test_schema_is_strict_structured_output_compatible():
    def walk(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
            for child in node["properties"].values():
                walk(child)
        if node.get("type") == "array":
            walk(node["items"])

    walk(AUDIT_AI_SCHEMA)


# ----------------------------------------------------------------- analyzer
class ScriptedAdapter(ProviderAdapter):
    def __init__(self, name: str, replies: list) -> None:
        self.name = name
        self._replies = list(replies)
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        parsed = reply if isinstance(reply, dict) else None
        return AdapterResult(text=json.dumps(reply) if parsed else str(reply), parsed=parsed, model=model,
                             prompt_tokens=10, completion_tokens=10, finish_reason="stop", request_id=None)


def _analyzer(*adapters):
    settings = get_settings().model_copy(update={"gmb_audit_ai_provider": "remote"})
    router = ProviderRouter(plans=[ProviderPlan(a, "m") for a in adapters], per_provider_seconds=5, chain_seconds=10)

    async def factory():
        return router

    return AuditAnalyzer(settings=settings, router_factory=factory)


async def _analyze(analyzer):
    _, findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Beauty Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    return await analyzer.analyze(findings=findings, score=score, ai_input=ai_input), findings, score


async def test_valid_ai_response_is_used():
    _, findings, score = _audit()
    a = ScriptedAdapter("OPENAI", [_valid_ai_output(findings, score)])
    outcome, *_ = await _analyze(_analyzer(a))
    assert outcome.status == "AI" and outcome.provider == "OPENAI" and outcome.fallback_reason is None
    assert outcome.analysis["top_priorities"][0]["priority"] == 1


async def test_invalid_json_falls_back_to_template_after_one_retry_provider():
    a = ScriptedAdapter("OPENAI", ["not json at all"])
    b = ScriptedAdapter("GEMINI", ["{still not json"])
    outcome, findings, score = await _analyze(_analyzer(a, b))
    assert outcome.status == "TEMPLATE"
    assert outcome.fallback_reason == "malformed_structured_output"
    assert a.calls == 1 and b.calls == 1
    validate_analysis(outcome.analysis, findings=findings, score=score)


async def test_second_provider_rescues_a_rejected_first_answer():
    _, findings, score = _audit()
    bad = _valid_ai_output(findings, score)
    bad["executive_summary"][0]["text"] = "This will push you to the top of Google."
    a = ScriptedAdapter("OPENAI", [bad])
    b = ScriptedAdapter("GEMINI", [_valid_ai_output(findings, score)])
    outcome, *_ = await _analyze(_analyzer(a, b))
    assert outcome.status == "AI" and outcome.provider == "GEMINI"


async def test_one_unsupported_number_drops_only_that_statement():
    _, findings, score = _audit()
    bad = _valid_ai_output(findings, score)
    bad["domain_insights"][0]["text"] = "Your response rate is 37%."
    outcome, *_ = await _analyze(_analyzer(ScriptedAdapter("OPENAI", [bad])))
    assert outcome.status == "AI" and outcome.fallback_reason is None
    assert outcome.analysis["domain_insights"] == []  # the unsupported statement is never shown
    assert "37" not in json.dumps(outcome.analysis)
    validate_analysis(outcome.analysis, findings=findings, score=score)


async def test_too_many_invalid_statements_from_every_provider_falls_back():
    _, findings, score = _audit()
    bad = _valid_ai_output(findings, score)
    for key in ("domain_insights", "opportunities", "strengths", "sendlo_actions"):
        bad[key][0]["text"] = "Your response rate is 37%."
    outcome, *_ = await _analyze(_analyzer(ScriptedAdapter("OPENAI", [bad]), ScriptedAdapter("GEMINI", [copy.deepcopy(bad)])))
    assert outcome.status == "TEMPLATE" and outcome.fallback_reason == "too_many_invalid_statements"


async def test_safety_language_in_one_statement_still_rejects_the_whole_answer():
    _, findings, score = _audit()
    bad = _valid_ai_output(findings, score)
    bad["opportunities"][0]["text"] = "Your competitors post more often than you."
    outcome, *_ = await _analyze(_analyzer(ScriptedAdapter("OPENAI", [bad])))
    assert outcome.status == "TEMPLATE" and outcome.fallback_reason.startswith("competitor_claim")


async def test_provider_failure_falls_back():
    err = ProviderError(AIErrorKind.TIMEOUT, provider="OPENAI", model="m", detail="t")
    outcome, *_ = await _analyze(_analyzer(ScriptedAdapter("OPENAI", [err])))
    assert outcome.status == "TEMPLATE" and outcome.fallback_reason == "provider_error:TIMEOUT"


async def test_template_mode_never_calls_ai():
    settings = get_settings().model_copy(update={"gmb_audit_ai_provider": "template"})

    async def factory():  # pragma: no cover - must not be called
        raise AssertionError("router built in template mode")

    analyzer = AuditAnalyzer(settings=settings, router_factory=factory)
    outcome, *_ = await _analyze(analyzer)
    assert outcome.status == "TEMPLATE" and outcome.fallback_reason == "ai_template"


async def test_router_construction_failure_falls_back():
    settings = get_settings().model_copy(update={"gmb_audit_ai_provider": "remote"})

    async def factory():
        raise RuntimeError("review-service unreachable")

    outcome, *_ = await _analyze(AuditAnalyzer(settings=settings, router_factory=factory))
    assert outcome.status == "TEMPLATE" and outcome.fallback_reason == "provider_config_unavailable"


async def test_template_has_no_ranking_language_and_cites_failing_findings_first():
    _, findings, score = _audit()
    t = template_analysis(findings=findings, score=score)
    by_id = {f.finding_id: f for f in findings}
    assert all(by_id[i].outcome in (Outcome.FAIL, Outcome.PARTIAL) for p in t["top_priorities"] for i in p["finding_ids"])
    assert "rank" not in json.dumps(t).lower()
