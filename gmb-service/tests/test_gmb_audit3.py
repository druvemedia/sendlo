"""GMB-AUDIT-3: evidence-grounded AI intelligence.

Each rule here closes a gap seen in the live AUDIT-2 analyses (2026-10-10, audits 387a9ba8 / c9094eff):
review themes quoting customers (incl. a staff name), the score-capping risk finding missing from the
priorities, performance trends given a cause, unverified quoted search terms, and no industry context."""

from __future__ import annotations

import copy
from datetime import date, timedelta

import pytest

from app.services.audit.ai import (
    AnalysisRejected,
    _redact_names,
    build_ai_input,
    business_type,
    finalize_analysis,
    sanitize_analysis,
    template_analysis,
    validate_analysis,
)
from app.services.audit.engine import run_checks
from app.services.audit.registry import Outcome, Severity
from app.services.audit.scoring import score_audit
from tests.audit_test_utils import build_snapshot, performance_from, raw_daily_metrics, raw_posts, raw_reviews, ts

END = date(2026, 10, 7)


def _audit(**kw):
    reviews = raw_reviews(12)
    reviews[0].update(comment="Raju was extremely friendly and took his time with my haircut today")
    reviews[1].update(comment="Very unprofessional and unreliable company, they never paid my salary at all")
    reviews[2].update(starRating="TWO", createTime=ts(15))  # an unanswered negative review -> REV_008 FAIL
    reviews[2].pop("reviewReply", None)
    posts = [dict(p, createTime=ts(47 + i)) for i, p in enumerate(raw_posts(2))]  # stale posting -> PST_002 FAIL
    start = END - timedelta(days=399)
    perf = performance_from(raw_daily_metrics(start=start, end=END, recent_factor=0.7), start=start, end=END,
                            keywords=[{"searchKeyword": "hair salon vashi", "insightsValue": {"value": "120"}},
                                      {"searchKeyword": "skyra beauty parlour", "insightsValue": {"value": "90"}}])
    findings = run_checks(build_snapshot(reviews=reviews, posts=posts, performance=perf, **kw))
    return findings, score_audit(findings)


def _id(findings, check_id):
    return next(f.finding_id for f in findings if f.check_id == check_id)


def _base(findings):
    anchor = next(f.finding_id for f in findings if f.outcome == Outcome.FAIL and f.domain.value != "RISK")
    return {
        "executive_summary": [{"text": "A few gaps to fix.", "finding_ids": [anchor]}],
        "overall_interpretation": {"text": "This reflects profile health.", "finding_ids": [anchor]},
        "strengths": [], "top_priorities": [], "opportunities": [], "domain_insights": [], "review_themes": [],
        "local_relevance_insights": [], "keyword_insights": [],
        "thirty_day_plan": [{"week": 1, "action": "Fix the first gap.", "finding_ids": [anchor]}],
        "sendlo_actions": [],
    }


# ------------------------------------------------------------------ privacy
def test_names_in_review_excerpts_are_redacted_before_the_ai():
    keep = {"skyra", "beauty", "parlour", "vashi"}
    assert _redact_names("Raju was extremely friendly. Skyra Beauty Parlour is great", keep) == \
        "[name] was extremely friendly. Skyra Beauty Parlour is great"
    assert _redact_names("Priya and Mr Sharma helped me", keep) == "[name] and Mr [name] helped me"  # honorific kept
    assert _redact_names("The staff were great", keep) == "The staff were great"


def test_ai_input_excerpts_carry_no_names():
    findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Beauty Parlour", locality="Vashi",
                              early_stage=False, unavailable_sources=[], business_name="Skyra Beauty Parlour")
    texts = " ".join(e["text"] for e in ai_input["review_excerpts"]["excerpts"])
    assert "Raju" not in texts and "[name] was extremely friendly" in texts


def _theme(findings, text, theme="Friendly staff"):
    return {"theme": theme, "sentiment": "PRAISE", "text": text, "finding_ids": [_id(findings, "REV_021")], "review_refs": ["R1"]}


def test_a_theme_copying_a_review_is_dropped_and_a_summary_is_kept():
    findings, score = _audit()
    out = _base(findings)
    out["review_themes"] = [
        _theme(findings, "Customers say Raju was extremely friendly and took his time."),
        _theme(findings, "Several customers mention attentive, unhurried service.", theme="Attentive service"),
    ]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert [t["theme"] for t in cleaned["review_themes"]] == ["Attentive service"]
    assert dropped and dropped[0].startswith("quoted_review")


def _with_filler(out, n=8):
    """Valid extra statements so a test's drops stay under the 25% limit."""
    anchor = out["executive_summary"][0]["finding_ids"]
    words = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel"]  # no digits: numbers must be grounded
    out["opportunities"] = [{"text": f"Opportunity {w}.", "finding_ids": anchor} for w in words[:n]]
    return out


def test_a_name_placeholder_drops_the_statement_and_never_shows():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["review_themes"] = [_theme(findings, "[name] is praised for friendliness.")]
    out["keyword_insights"] = [{"text": "People search for [business name].", "finding_ids": [_id(findings, "KWD_001")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and cleaned["keyword_insights"] == []
    assert sorted(d.split(":")[0] for d in dropped) == ["placeholder_leak", "placeholder_leak"]
    out = _with_filler(_base(findings))
    out["overall_interpretation"]["text"] = "[name] runs a great team."
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert "[name]" not in str(cleaned) and cleaned["deterministic_sections"] == ["overall_interpretation"]


def test_list_overflow_keeps_the_first_items_and_drops_the_rest():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    anchor = out["executive_summary"][0]["finding_ids"]
    points = ["Point one.", "Point two.", "Point three.", "Point four.", "Point five.", "Point six."]  # max is 5
    out["executive_summary"] = [{"text": t, "finding_ids": anchor} for t in points]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert [x["text"] for x in cleaned["executive_summary"]] == points[:5]
    assert dropped == ["list_overflow:executive_summary[5]"]


def test_overflow_counts_toward_the_invalid_share():
    findings, score = _audit()
    out = _base(findings)
    anchor = out["executive_summary"][0]["finding_ids"]
    out["executive_summary"] = [{"text": "A point.", "finding_ids": anchor}] * 8  # 3 extras of about 10 statements
    with pytest.raises(AnalysisRejected, match="too_many_invalid_statements"):
        sanitize_analysis(out, findings=findings, score=score)


def test_an_empty_summary_is_replaced_not_shown_empty():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["executive_summary"] = []
    cleaned, _ = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["executive_summary"] and cleaned["deterministic_sections"] == ["executive_summary"]
    assert cleaned["executive_summary"] == template_analysis(findings=findings, score=score)["executive_summary"]


# ------------------------------------------------------------- performance
@pytest.mark.parametrize("text", [
    "Impressions fell because the profile was edited.",
    "Impressions dropped, indicating visibility issues.",
    "The decline is signaling a need to change strategy.",
    "This drop is due to fewer posts.",
])
def test_causal_claims_about_a_trend_are_dropped(text):
    findings, score = _audit()
    out = _base(findings)
    out["domain_insights"] = [{"domain": "PERFORMANCE", "text": text, "finding_ids": [_id(findings, "PER_001")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["domain_insights"] == [] and dropped[0].startswith("causal_claim")


def test_a_trend_described_with_its_period_is_kept():
    findings, score = _audit()
    f = next(x for x in findings if x.check_id == "PER_001")
    out = _base(findings)
    text = (f"Profile impressions were {f.values['last_28_days']} in the last 28 days, down from "
            f"{f.values['previous_28_days']}; compare the coming weeks before acting.")
    out["domain_insights"] = [{"domain": "PERFORMANCE", "text": text, "finding_ids": [f.finding_id]}]
    validate_analysis(out, findings=findings, score=score)


def test_causal_wording_is_only_policed_for_trends():
    findings, score = _audit()
    out = _base(findings)
    out["opportunities"] = [{"text": "Posting again points to a simple win.", "finding_ids": [_id(findings, "PST_002")]}]
    validate_analysis(out, findings=findings, score=score)


def test_ai_input_lists_trends_with_periods():
    findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    trends = {t["finding_id"]: t for t in ai_input["performance_trends"]}
    per1 = trends[_id(findings, "PER_001")]
    assert per1["direction"] == "down" and per1["current_period"]["to"] == "2026-10-07"
    assert any("last_year_period" in t for t in trends.values())


# ------------------------------------------------------------- search terms
def test_quoted_terms_must_come_from_the_cited_findings():
    findings, score = _audit()
    out = _base(findings)
    out["keyword_insights"] = [{"text": "People search for 'hair salon vashi'.", "finding_ids": [_id(findings, "KWD_001")]}]
    validate_analysis(out, findings=findings, score=score)
    out["keyword_insights"] = [{"text": "People search for 'bridal makeup vashi'.", "finding_ids": [_id(findings, "KWD_001")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["keyword_insights"] == [] and dropped[0].startswith("unsupported_quote")


def test_apostrophes_are_not_quotes():
    findings, score = _audit()
    out = _base(findings)
    out["opportunities"] = [{"text": "Answer customers' questions in your description; don't leave it short.",
                             "finding_ids": [_id(findings, "PRF_002")]}]
    validate_analysis(out, findings=findings, score=score)


# ------------------------------------------------------------- prioritisation
def test_duplicate_priorities_keep_only_the_first():
    findings, score = _audit()
    rev = _id(findings, "REV_008")
    out = _base(findings)
    out["top_priorities"] = [
        {"priority": 1, "title": "Reply to negative reviews", "why_it_matters": "Unanswered.", "recommended_action": "Reply.", "finding_ids": [rev]},
        {"priority": 2, "title": "Answer the unhappy customer", "why_it_matters": "Same.", "recommended_action": "Reply.", "finding_ids": [rev]},
    ]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert len(cleaned["top_priorities"]) == 1 and any(d.startswith("duplicate_priority") for d in dropped)


def test_a_failed_risk_finding_always_leads_priorities_and_plan():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    risk = _id(findings, "RSK_005")
    out = _base(findings)
    out["top_priorities"] = [{"priority": 1, "title": "Reply to reviews", "why_it_matters": "Unanswered.",
                              "recommended_action": "Reply.", "finding_ids": [_id(findings, "REV_008")]}]
    final = finalize_analysis(validate_analysis(out, findings=findings, score=score), findings=findings, score=score)
    assert final["top_priorities"][0]["finding_ids"] == [risk] and final["top_priorities"][0]["priority"] == 1
    assert final["top_priorities"][1]["priority"] == 2
    assert final["thirty_day_plan"][0] == {"week": 1, "action": next(f.recommendation for f in findings if f.finding_id == risk),
                                           "finding_ids": [risk], "deterministic": True}
    validate_analysis(final, findings=findings, score=score)


def test_a_risk_already_prioritised_is_not_added_twice():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    risk = _id(findings, "RSK_005")
    out = _base(findings)
    out["top_priorities"] = [{"priority": 1, "title": "Review Google's change", "why_it_matters": "Google changed a field.",
                              "recommended_action": "Review it.", "finding_ids": [risk]}]
    out["thirty_day_plan"] = [{"week": 1, "action": "Review it.", "finding_ids": [risk]}]
    final = finalize_analysis(out, findings=findings, score=score)
    assert [p["finding_ids"] for p in final["top_priorities"]] == [[risk]]
    assert len(final["thirty_day_plan"]) == 1


def test_priorities_never_exceed_five_after_forcing_risk():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    fails = [f for f in findings if f.outcome in (Outcome.FAIL, Outcome.PARTIAL) and f.check_id != "RSK_005"][:5]
    out = _base(findings)
    out["top_priorities"] = [{"priority": i + 1, "title": f.title, "why_it_matters": f.title, "recommended_action": "Fix it.",
                              "finding_ids": [f.finding_id]} for i, f in enumerate(fails)]
    final = finalize_analysis(out, findings=findings, score=score)
    assert len(final["top_priorities"]) == 5 and final["top_priorities"][0]["finding_ids"] == [_id(findings, "RSK_005")]


def test_priorities_carry_confidence_assistance_and_owner_action():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    out = _base(findings)
    out["top_priorities"] = [{"priority": 1, "title": "Reply to negative reviews", "why_it_matters": "Unanswered.",
                              "recommended_action": "Reply.", "finding_ids": [_id(findings, "REV_008")]}]
    final = finalize_analysis(out, findings=findings, score=score)
    risk_card, review_card = final["top_priorities"]
    assert risk_card["sendlo_can_assist"] is False and risk_card["owner_action_required"] is True
    assert review_card["sendlo_can_assist"] is True and review_card["owner_action_required"] is False
    assert 0 < review_card["confidence"] <= 1 and review_card["evidence"]


def test_the_template_is_finalised_too_and_stays_valid():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    template = finalize_analysis(template_analysis(findings=findings, score=score), findings=findings, score=score)
    validate_analysis(template, findings=findings, score=score)
    assert template["top_priorities"][0]["finding_ids"] == [_id(findings, "RSK_005")]
    assert all("confidence" in p for p in template["top_priorities"])
    assert sanitize_analysis(copy.deepcopy(template_analysis(findings=findings, score=score)), findings=findings, score=score)[1] == []


# ------------------------------------------------------------- industry
@pytest.mark.parametrize("categories,expected", [
    (["Beauty Parlour", "Nail salon"], "salon_beauty"),
    (["Marketing agency"], "professional_services"),
    (["Restaurant"], "restaurant_food"),
    (["Dentist"], "health_medical"),
    (["Clothing store"], "retail"),
    (["Plumber"], "home_services"),
    (["Observatory"], "other"),
    ([], "other"),
])
def test_business_type_comes_from_googles_categories(categories, expected):
    code, guidance = business_type(categories)
    assert code == expected
    assert (guidance is None) == (expected == "other")


def test_industry_guidance_contains_no_numbers_or_facts_about_the_business():
    from app.services.audit.ai import _BUSINESS_TYPES

    for _code, _words, guidance in _BUSINESS_TYPES:
        assert not any(ch.isdigit() for ch in guidance)


def test_ai_input_carries_business_type():
    findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Beauty Parlour", locality="Vashi",
                              early_stage=True, unavailable_sources=[], categories=["Beauty Parlour", "Hair salon"])
    assert ai_input["business"]["business_type"] == "salon_beauty"
    assert ai_input["business"]["industry_guidance"] and ai_input["business"]["early_stage_profile"] is True


def test_reviews_ts_helper_still_imported():
    assert ts(1)


# ================================================================ AUDIT-3.1 hardening
def test_contact_details_and_reviewer_names_never_reach_the_ai():
    reviews = raw_reviews(12)
    reviews[0].update(comment="Call me on +91 98200 12345 or mail priya.k@example.com, see https://x.example")
    findings = run_checks(build_snapshot(reviews=reviews))
    score = score_audit(findings)
    dumped = str(build_ai_input(findings=findings, score=score, primary_category="Salon", locality="Vashi",
                                early_stage=False, unavailable_sources=[]))
    assert "98200" not in dumped and "priya.k@example.com" not in dumped and "https://x.example" not in dumped
    assert "Customer 0" not in dumped  # reviewer display names are never part of an excerpt


@pytest.mark.parametrize("section,item", [
    ("opportunities", {"text": "Customers say Raju was extremely friendly and took his time."}),
    ("executive_summary", {"text": "Reviews mention they never paid my salary at all."}),
])
def test_review_wording_is_never_reproduced_in_any_section(section, item):
    findings, score = _audit()
    out = _with_filler(_base(findings), n=6)  # leave room: opportunities hold at most 8
    out[section] = out[section] + [{**item, "finding_ids": [_id(findings, "REV_008")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert any(d.startswith("quoted_review") for d in dropped)
    assert "took his time" not in str(cleaned) and "never paid my salary" not in str(cleaned)


@pytest.mark.parametrize("mutate,reason", [
    (lambda t, f: {**t, "finding_ids": [_id(f, "PST_002")]}, "miscategorised_citation"),  # cites another finding
    (lambda t, f: {**t, "review_refs": ["R99"]}, "unknown_review_ref"),
])
def test_themes_with_an_invalid_citation_are_removed(mutate, reason):
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["review_themes"] = [mutate(_theme(findings, "Several customers mention attentive service.", theme="Attentive"), findings)]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped[0].startswith(reason)


def test_a_business_with_too_few_reviews_gets_no_themes_but_keeps_the_ai_answer():
    reviews = raw_reviews(2)  # < 3 written reviews -> REV_021 not applicable, no excerpts
    findings = run_checks(build_snapshot(reviews=reviews, posts=[dict(p, createTime=ts(47)) for p in raw_posts(1)]))
    score = score_audit(findings)
    out = _with_filler(_base(findings))
    out["review_themes"] = [{"theme": "Friendly", "sentiment": "PRAISE", "text": "Customers like the staff.",
                             "finding_ids": [out["executive_summary"][0]["finding_ids"][0]], "review_refs": ["R1"]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped == ["list_overflow:review_themes[0]"]


def _hidden_kw_audit():
    start = END - timedelta(days=399)
    perf = performance_from(raw_daily_metrics(start=start, end=END), start=start, end=END,
                            keywords=[{"searchKeyword": "hair salon vashi", "insightsValue": {"value": "120"}},
                                      {"searchKeyword": "waxing near me", "insightsValue": {"threshold": "15"}}])
    findings = run_checks(build_snapshot(performance=perf, posts=[dict(p, createTime=ts(47)) for p in raw_posts(1)]))
    return findings, score_audit(findings)


@pytest.mark.parametrize("text,ok", [
    ("'waxing near me' was searched fewer than 15 times.", True),
    ("'waxing near me' had under 15 searches, so the count is hidden.", True),
    ("'waxing near me' was searched 15 times.", False),
    ("People searched 'waxing near me' 15 times.", False),
])
def test_hidden_keyword_counts_are_only_stated_as_a_bound(text, ok):
    findings, score = _hidden_kw_audit()
    out = _with_filler(_base(findings))
    out["keyword_insights"] = [{"text": text, "finding_ids": [_id(findings, "KWD_001")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert bool(cleaned["keyword_insights"]) is ok
    if not ok:
        assert dropped[0].startswith("hidden_count")


@pytest.mark.parametrize("text", [
    "Website clicks doubled in the last 28 days.",
    "Calls were half as many as before.",
    "Impressions are twice as high as last year.",
])
def test_implicit_numeric_comparisons_are_dropped(text):
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["domain_insights"] = [{"domain": "PERFORMANCE", "text": text, "finding_ids": [_id(findings, "PER_001")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["domain_insights"] == [] and dropped[0].startswith("unsupported_comparison")


def test_a_cause_for_a_traffic_change_is_dropped_even_when_citing_another_finding():
    findings, score = _audit()
    out = _with_filler(_base(findings), n=6)
    out["opportunities"] = out["opportunities"] + [
        {"text": "Impressions fell because you stopped posting.", "finding_ids": [_id(findings, "PST_002")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert "stopped posting" not in str(cleaned) and any(d.startswith("causal_claim") for d in dropped)


def test_a_risk_the_ai_ranked_lower_moves_to_first_and_week_one():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    risk, rev, pst = _id(findings, "RSK_005"), _id(findings, "REV_008"), _id(findings, "PST_002")
    out = _base(findings)
    out["top_priorities"] = [
        {"priority": 1, "title": "Reply to reviews", "why_it_matters": "Unanswered.", "recommended_action": "Reply.", "finding_ids": [rev]},
        {"priority": 2, "title": "Post again", "why_it_matters": "Quiet.", "recommended_action": "Post.", "finding_ids": [pst]},
        {"priority": 3, "title": "Review Google's change", "why_it_matters": "Changed.", "recommended_action": "Review.", "finding_ids": [risk]},
    ]
    out["thirty_day_plan"] = [{"week": 3, "action": "Review the change.", "finding_ids": [risk]}]
    final = finalize_analysis(out, findings=findings, score=score)
    assert [p["finding_ids"] for p in final["top_priorities"]] == [[risk], [rev], [pst]]
    assert final["top_priorities"][0]["title"] == "Review Google's change"  # the AI's own card, moved up
    assert final["thirty_day_plan"][0]["week"] == 1 and final["thirty_day_plan"][0]["finding_ids"] == [risk]


def test_only_score_capping_risks_are_forced():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    risk = next(f for f in findings if f.check_id == "RSK_005")
    risk.severity = Severity.LOW  # not part of the risk gate
    out = _base(findings)
    final = finalize_analysis(out, findings=findings, score=score)
    assert all(risk.finding_id not in p["finding_ids"] for p in final["top_priorities"])


def test_the_analysis_never_changes_scores_or_findings():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    before = (score_audit(findings), copy.deepcopy([f.result_dict() for f in findings]))
    out = _with_filler(_base(findings))
    final = finalize_analysis(sanitize_analysis(out, findings=findings, score=score)[0], findings=findings, score=score)
    assert final["top_priorities"]
    after = (score_audit(findings), [f.result_dict() for f in findings])
    assert after[0] == before[0] and after[1] == before[1]
    assert before[0].overall_score <= 70 and before[0].risk_gate == "HIGH"  # the cap is untouched


def test_every_score_capping_risk_card_built_from_the_catalogue_validates():
    """The forced risk card uses fixed catalogue text: it must pass every language rule for every risk check."""
    from app.services.audit.ai import _COMPETITOR_RE, _PENALTY_RE, _RANKING_RE, _UNVERIFIED_LINK_RE
    from app.services.audit.catalog import CATALOG
    from app.services.audit.registry import Domain as D

    for spec in CATALOG:
        if spec.domain != D.RISK:
            continue
        for text in (spec.title, spec.recommendation):
            for rx in (_RANKING_RE, _COMPETITOR_RE, _PENALTY_RE, _UNVERIFIED_LINK_RE):
                assert not rx.search(text), (spec.check_id, text)


def test_finalised_priority_fields_are_additive_and_old_analyses_still_load():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.schemas.audit import audit_dict

    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    final = finalize_analysis(template_analysis(findings=findings, score=score), findings=findings, score=score)
    required = {"priority", "title", "why_it_matters", "recommended_action", "finding_ids"}
    assert all(required <= set(p) for p in final["top_priorities"])
    now = datetime.now(timezone.utc)
    old_analysis = template_analysis(findings=findings, score=score)  # an AUDIT-1/2-era analysis: no new fields
    for analysis in (old_analysis, final):
        row = SimpleNamespace(id="00000000-0000-0000-0000-000000000001", gmb_location_id="l", audit_type="GMB",
                              status="COMPLETED", failure_reason=None, attempt_count=1, engine_version="1.1.0",
                              catalog_version="2026.10.2", created_at=now, started_at=now, completed_at=now,
                              findings=None, ai_status="TEMPLATE", ai_analysis=analysis,
                              evidence={"business": {}, "findings": {}}, evidence_expires_at=now + timedelta(days=1),
                              result_expires_at=now + timedelta(days=30))
        assert audit_dict(row)["analysis"] == analysis
