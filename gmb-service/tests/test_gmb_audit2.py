"""GMB-AUDIT-2: Performance as observed trends, search-term periods,
Verifications API state, Place Actions links, attribute additions, the
evidence-tier chart data, and the AI rules for the new data.

Response shapes follow Google's documented and live-verified (2026-10-10)
behaviour: proto3 JSON omits false booleans and zero metric values; keyword
counts below a threshold come back as `threshold`, not `value`."""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.schemas.audit import audit_dict
from app.services.audit.ai import AnalysisRejected, sanitize_analysis, template_analysis, validate_analysis
from app.services.audit.engine import run_checks
from app.services.audit.presentation import keyword_summary, performance_summary
from app.services.audit.registry import Domain, Outcome
from app.services.audit.scoring import score_audit
from app.services.audit.snapshot import Performance, Source, SourceState, parse_action_links, parse_daily_metrics, parse_verification
from app.services.google_client import GooglePermissionDeniedError, GoogleRateLimitedError
from tests.audit_test_utils import build_snapshot, performance_from, raw_daily_metrics
from tests.test_gmb_audit_collector import _collect, _google


END = date(2026, 10, 7)
PERF_ON = get_settings().model_copy(update={"gmb_audit_performance_enabled": True})


def _perf(days=400, *, recent_factor=1.0, impressions=100, keywords=None, previous=None, **kw):
    start = END - timedelta(days=days - 1)
    return performance_from(raw_daily_metrics(start=start, end=END, impressions_per_day=impressions, recent_factor=recent_factor, **kw),
                            start=END - timedelta(days=399), end=END, keywords=keywords, previous_keywords=previous)


def _by(snap):
    return {f.check_id: f for f in run_checks(snap)}


def _kw(term, value=None, threshold=None):
    iv = {"value": str(value)} if value is not None else {"threshold": str(threshold)}
    return {"searchKeyword": term, "insightsValue": iv}


# ================================================================== collector
class _ClockAtFixtureEnd(datetime):
    """The collector derives keyword months from the REAL clock (`today` minus
    a 3-day lag). The expected months below were written for END = 2026-10-07,
    i.e. a clock of 2026-10-10; pin it so this test no longer starts failing
    when the calendar moves on (it did on 2026-11-07). Product code unchanged."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 10, 10, 12, 0)


@pytest.mark.asyncio
async def test_collects_performance_two_keyword_periods_verification_and_links(monkeypatch):
    from app.services.audit import collector as collector_module

    monkeypatch.setattr(collector_module, "datetime", _ClockAtFixtureEnd)
    g = _google()
    g.daily_metrics = raw_daily_metrics(start=END - timedelta(days=60), end=END)
    g.keyword_pages = [
        {"searchKeywordsCounts": [_kw("hair salon vashi", 120)], "nextPageToken": "p2"},
        {"searchKeywordsCounts": [_kw("waxing", threshold=15)]},
        {"searchKeywordsCounts": [_kw("hair salon vashi", 90)]},  # previous period
    ]
    g.verification_pages = [{"verifications": [{"method": "ADDRESS", "state": "COMPLETED", "createTime": "2024-01-02T03:04:05Z"}]}]
    g.action_link_pages = [{"placeActionLinks": [{"placeActionType": "APPOINTMENT", "uri": "https://book.example/x", "providerType": "MERCHANT"}]}]
    g.action_type_pages = [{"placeActionTypeMetadata": [{"placeActionType": "APPOINTMENT", "displayName": "Book"}]}]
    snap, _ = await _collect(g, settings=PERF_ON)
    for s in (Source.PERFORMANCE, Source.VERIFICATION, Source.ACTION_LINKS):
        assert snap.sources[s].state == SourceState.OK, s
    perf = snap.performance
    assert [k.keyword for k in perf.keywords] == ["hair salon vashi", "waxing"]
    assert perf.keywords[1].value is None and perf.keywords[1].threshold == 15
    assert perf.previous_keywords[0].value == 90
    # Last 3 complete months before the data end, and the 3 before them — monthly granularity kept.
    assert perf.keyword_months[1] == date(2026, 9, 1) and perf.previous_keyword_months[1] == date(2026, 6, 1)
    assert snap.verification.history[0].method == "ADDRESS"
    assert snap.action_links.applicable_types == ["APPOINTMENT"]
    assert g.audit_call_log.count("list_search_keywords_monthly") == 3


@pytest.mark.asyncio
async def test_keyword_page_cap_marks_more_terms_not_collected():
    g = _google()
    g.daily_metrics = raw_daily_metrics(start=END - timedelta(days=60), end=END)
    g.keyword_pages = [{"searchKeywordsCounts": [_kw(f"t{i}", i)], "nextPageToken": f"p{i}"} for i in range(5)]
    settings = PERF_ON.model_copy(update={"gmb_audit_keyword_max_pages": 2})
    snap, _ = await _collect(g, settings=settings)
    assert snap.performance.keywords_truncated is True and len(snap.performance.keywords) == 2


@pytest.mark.asyncio
async def test_empty_performance_response_is_unknown_not_zero():
    g = _google()
    g.daily_metrics = {}
    snap, _ = await _collect(g, settings=PERF_ON)
    by = _by(snap)
    assert by["PER_013"].outcome == Outcome.UNKNOWN
    assert by["PER_001"].outcome == Outcome.UNKNOWN and by["PER_011"].outcome == Outcome.UNKNOWN


@pytest.mark.parametrize("message,reason", [
    ("403: Google My Business Verifications API has not been used in project 1 before or it is disabled", "api_not_enabled"),
    ("403: The caller does not have permission", "permission_denied"),
])
@pytest.mark.asyncio
async def test_optional_api_403_is_unavailable_never_failed(message, reason):
    g = _google()
    g.voice_of_merchant = GooglePermissionDeniedError(message)
    g.action_link_pages = [GooglePermissionDeniedError(message)]
    snap, _ = await _collect(g)
    for s in (Source.VERIFICATION, Source.ACTION_LINKS):
        assert snap.sources[s].state == SourceState.UNAVAILABLE and snap.sources[s].reason == reason
    assert snap.sources[Source.PROFILE].state == SourceState.OK


@pytest.mark.asyncio
async def test_optional_api_rate_limit_is_failed_and_isolated():
    g = _google()
    g.voice_of_merchant = GoogleRateLimitedError("429")
    snap, _ = await _collect(g)
    assert snap.sources[Source.VERIFICATION].state == SourceState.FAILED
    assert snap.sources[Source.VERIFICATION].reason == "rate_limited"
    assert snap.sources[Source.ACTION_LINKS].state == SourceState.OK


@pytest.mark.asyncio
async def test_secondary_calls_failing_keep_the_source_but_never_judge():
    g = _google()
    g.verification_pages = [GoogleRateLimitedError("429")]
    g.action_type_pages = [GooglePermissionDeniedError("403")]
    snap, _ = await _collect(g)
    assert snap.sources[Source.VERIFICATION].state == SourceState.OK and snap.verification.history is None
    assert snap.action_links.applicable_types is None
    by = _by(snap)
    assert by["VER_001"].outcome == Outcome.UNKNOWN and by["ACT_001"].outcome == Outcome.UNKNOWN


@pytest.mark.asyncio
async def test_disabled_flags_make_no_calls():
    g = _google()
    settings = get_settings().model_copy(update={"gmb_audit_verification_enabled": False, "gmb_audit_place_actions_enabled": False})
    snap, _ = await _collect(g, settings=settings)
    assert snap.sources[Source.VERIFICATION].state == SourceState.UNAVAILABLE
    assert not {"get_voice_of_merchant_state", "list_place_action_links"} & set(g.audit_call_log)


@pytest.mark.asyncio
async def test_new_sources_use_the_one_forced_token_refresh():
    from app.services.google_client import GoogleAuthExpiredError

    g = _google()
    g.voice_of_merchant = GoogleAuthExpiredError("401")
    snap, oauth = await _collect(g)
    assert oauth.forced <= 1


@pytest.mark.asyncio
async def test_malformed_shapes_parse_safely():
    v = parse_verification("nope", [{"verifications": ["x", {"state": "PENDING"}]}])
    assert v.action is None and v.has_voice_of_merchant is False and len(v.history) == 1
    links = parse_action_links([{"placeActionLinks": [{"uri": 5}, {"placeActionType": "APPOINTMENT"}, "x"]}], [{"placeActionTypeMetadata": [{}]}])
    assert links.links == [] and links.applicable_types == []
    assert parse_daily_metrics({"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": [{"timeSeries": {}}]}]}) == {}


# ============================================================ performance rules
def test_zero_days_count_as_zero_and_missing_days_as_missing():
    start = END - timedelta(days=55)
    raw = raw_daily_metrics(start=start, end=END)
    for series in raw["multiDailyMetricTimeSeries"][0]["dailyMetricTimeSeries"]:
        if series["dailyMetric"] == "CALL_CLICKS":
            for p in series["timeSeries"]["datedValues"]:
                p.pop("value")  # Google omits zero values
    perf = performance_from(raw, start=END - timedelta(days=399), end=END)
    by = _by(build_snapshot(performance=perf))
    assert by["PER_003"].outcome == Outcome.OBSERVED and by["PER_003"].values["last_28_days"] == 0
    # Only 56 days covered: no year-ago window.
    assert by["PER_002"].outcome == Outcome.UNKNOWN


def test_no_prior_period_is_unknown_never_invented():
    perf = _perf(days=28)
    by = _by(build_snapshot(performance=perf))
    assert by["PER_001"].outcome == Outcome.UNKNOWN and by["PER_001"].detail == "No earlier period to compare with"


@pytest.mark.parametrize("factor,direction,change", [(1.5, "up", 50), (0.5, "down", -50), (1.03, "flat", None)])
def test_trend_directions_and_percentages(factor, direction, change):
    by = _by(build_snapshot(performance=_perf(recent_factor=factor)))
    f = by["PER_001"]
    assert f.outcome == Outcome.OBSERVED and f.values["direction"] == direction
    if change is None:
        assert abs(f.values["change_pct"]) < 5  # within +/-5% is flat
    else:
        assert f.values["change_pct"] == change
    assert f.values["previous_period"] == {"from": "2026-08-13", "to": "2026-09-09"}


def test_year_over_year_with_enough_history():
    by = _by(build_snapshot(performance=_perf(recent_factor=0.8)))
    assert by["PER_002"].outcome == Outcome.OBSERVED and by["PER_002"].values["change_pct"] == -20


def test_channel_checks_fail_only_with_enough_traffic():
    start = END - timedelta(days=399)
    raw = raw_daily_metrics(start=start, end=END)
    for series in raw["multiDailyMetricTimeSeries"][0]["dailyMetricTimeSeries"]:
        if series["dailyMetric"] == "CALL_CLICKS":
            for p in series["timeSeries"]["datedValues"]:
                p.pop("value")
    by = _by(build_snapshot(performance=performance_from(raw, start=start, end=END)))
    assert by["PER_011"].outcome == Outcome.FAIL and by["PER_011"].values["count_90_days"] == 0
    low = _by(build_snapshot(performance=_perf(impressions=0)))
    assert low["PER_011"].outcome == Outcome.UNKNOWN and low["PER_007"].outcome == Outcome.UNKNOWN


def test_channel_checks_are_na_without_the_channel():
    profile = build_snapshot().profile
    snap = build_snapshot(performance=_perf())
    snap.profile.primary_phone = None
    snap.profile.website = None
    by = _by(snap)
    assert by["PER_011"].outcome == Outcome.NA and by["PER_007"].outcome == Outcome.NA
    assert profile is not None


def test_performance_domain_never_scores_unavailable_data_as_zero():
    findings = run_checks(build_snapshot())  # Performance UNAVAILABLE
    perf = next(d for d in score_audit(findings).domains if d.domain == Domain.PERFORMANCE)
    assert perf.status == "INSUFFICIENT_DATA" and perf.score is None


def test_trends_never_change_the_score():
    up = score_audit(run_checks(build_snapshot(performance=_perf(recent_factor=2.0))))
    down = score_audit(run_checks(build_snapshot(performance=_perf(recent_factor=0.3))))
    assert up.overall_score == down.overall_score


# ============================================================== search terms
KW_NOW = [_kw("hair salon vashi", 120), _kw("skyra beauty parlour", 90), _kw("waxing near me", threshold=15), _kw("keratin", 40)]
KW_BEFORE = [_kw("hair salon vashi", 80), _kw("skyra beauty parlour", 100), _kw("waxing near me", 30)]


def test_keyword_changes_compare_exact_counts_only():
    by = _by(build_snapshot(performance=_perf(keywords=KW_NOW, previous=KW_BEFORE)))
    f = by["KWD_003"]
    assert f.outcome == Outcome.OBSERVED and f.values["comparable_terms"] == 2
    assert f.values["rising"] == [{"keyword": "hair salon vashi", "impressions": 120, "previous_impressions": 80}]
    assert f.values["falling"][0]["keyword"] == "skyra beauty parlour"
    assert [t["keyword"] for t in f.values["new_terms"]] == ["keratin"]  # thresholded "waxing" never compared
    assert f.values["months"] == {"from_month": "2026-07", "to_month": "2026-09"}


def test_new_terms_are_not_claimed_when_the_earlier_list_was_truncated():
    perf = _perf(keywords=KW_NOW, previous=KW_BEFORE)
    perf.previous_keywords_truncated = True
    f = _by(build_snapshot(performance=perf))["KWD_003"]
    assert f.values["new_terms"] == [] and f.values["new_terms_checked"] is False
    assert f.values["comparable_terms"] == 2  # exact counts are never in the truncated tail


def test_keyword_changes_unknown_without_previous_period():
    by = _by(build_snapshot(performance=_perf(keywords=KW_NOW)))
    assert by["KWD_003"].outcome == Outcome.UNKNOWN


def test_missing_keywords_are_na():
    by = _by(build_snapshot(performance=_perf(keywords=[])))
    assert by["KWD_001"].outcome == Outcome.NA and by["REL_007"].outcome == Outcome.NA


def test_brand_classification_needs_a_distinctive_name_word():
    snap = build_snapshot(performance=_perf(keywords=KW_NOW))
    by = _by(snap)
    assert by["KWD_002"].outcome in (Outcome.PASS, Outcome.PARTIAL) and by["KWD_002"].confidence <= 0.6
    snap.profile.title = "Salon"
    assert _by(snap)["KWD_002"].outcome == Outcome.UNKNOWN


def test_keyword_checks_are_local_relevance_not_performance():
    by = _by(build_snapshot(performance=_perf(keywords=KW_NOW)))
    for cid in ("KWD_001", "KWD_002", "KWD_003", "KWD_004"):
        assert by[cid].domain == Domain.LOCAL_RELEVANCE


# ============================================================== verification
@pytest.mark.parametrize("state,rsk010,rsk011,gate,cap", [
    ({"hasVoiceOfMerchant": True}, Outcome.PASS, Outcome.PASS, "NONE", None),
    ({"verify": {"hasPendingVerification": True}}, Outcome.PASS, Outcome.FAIL, "HIGH", 70),
    ({"verify": {}}, Outcome.PASS, Outcome.FAIL, "HIGH", 70),
    ({"resolveOwnershipConflict": {}}, Outcome.PASS, Outcome.FAIL, "HIGH", 70),
    ({"waitForVoiceOfMerchant": {}}, Outcome.PASS, Outcome.PARTIAL, "NONE", None),
    ({"complyWithGuidelines": {"recommendationReason": "BUSINESS_LOCATION_DISABLED"}}, Outcome.FAIL, Outcome.NA, "CRITICAL", 40),
    ({}, Outcome.PASS, Outcome.UNKNOWN, "NONE", None),  # nothing reported is never a problem
])
def test_verification_states_and_risk_gate(state, rsk010, rsk011, gate, cap):
    findings = run_checks(build_snapshot(voice_of_merchant=state))
    by = {f.check_id: f for f in findings}
    assert by["RSK_010"].outcome == rsk010 and by["RSK_011"].outcome == rsk011
    score = score_audit(findings)
    assert score.risk_gate == gate
    if cap:
        assert score.overall_score <= cap


def test_unavailable_verification_never_gates():
    findings = run_checks(build_snapshot(voice_of_merchant={"verify": {}}, states={Source.VERIFICATION: SourceState.UNAVAILABLE}))
    by = {f.check_id: f for f in findings}
    assert by["RSK_011"].outcome == Outcome.UNKNOWN and score_audit(findings).risk_gate == "NONE"


def test_compliance_wording_is_factual():
    f = _by(build_snapshot(voice_of_merchant={"complyWithGuidelines": {"recommendationReason": "BUSINESS_LOCATION_SUSPENDED"}}))["RSK_010"]
    assert "suspend" not in f.detail.lower() and "penal" not in f.detail.lower()
    assert f.values["google_reason"] == "BUSINESS_LOCATION_SUSPENDED"


def test_verification_history_is_reported():
    by = _by(build_snapshot(verifications=[{"method": "SMS", "state": "COMPLETED", "createTime": "2025-01-05T10:00:00Z"},
                                           {"method": "ADDRESS", "state": "PENDING", "createTime": "2026-09-01T10:00:00Z"}]))
    f = by["VER_001"]
    assert f.outcome == Outcome.OBSERVED and f.values["latest_state"] == "PENDING" and f.values["latest_method"] == "ADDRESS"


# ============================================================== action links
LINK = {"placeActionType": "APPOINTMENT", "uri": "https://book.example/a", "providerType": "MERCHANT"}


def test_action_links_inapplicable_is_na_not_failed():
    by = _by(build_snapshot(action_types=[]))
    assert by["ACT_001"].outcome == Outcome.NA and by["ACT_002"].outcome == Outcome.NA


@pytest.mark.parametrize("types,links,outcome", [
    (["APPOINTMENT"], [LINK], Outcome.PASS),
    (["APPOINTMENT", "SHOP_ONLINE"], [LINK], Outcome.PARTIAL),
    (["APPOINTMENT"], [], Outcome.FAIL),
])
def test_action_links_judged_against_googles_applicable_types(types, links, outcome):
    assert _by(build_snapshot(action_types=types, action_links=links))["ACT_001"].outcome == outcome


def test_unknown_applicable_types_are_never_judged():
    assert _by(build_snapshot(action_types="unknown"))["ACT_001"].outcome == Outcome.UNKNOWN


@pytest.mark.parametrize("uri,ok", [("https://book.example/a", True), ("http://book.example/a", False), ("book.example", False),
                                    ("https://", False), ("https://exa mple.com", False)])
def test_action_link_https_format(uri, ok):
    f = _by(build_snapshot(action_types=["APPOINTMENT"], action_links=[dict(LINK, uri=uri)]))["ACT_002"]
    assert f.outcome == (Outcome.PASS if ok else Outcome.FAIL)


def test_preferred_link_only_matters_with_several_links():
    two = [LINK, dict(LINK, uri="https://partner.example/b", providerType="AGGREGATOR_3P")]
    assert _by(build_snapshot(action_types=["APPOINTMENT"], action_links=two))["ACT_003"].outcome == Outcome.PARTIAL
    two[0] = dict(LINK, isPreferred=True)
    assert _by(build_snapshot(action_types=["APPOINTMENT"], action_links=two))["ACT_003"].outcome == Outcome.PASS
    assert _by(build_snapshot(action_types=["APPOINTMENT"], action_links=[LINK]))["ACT_003"].outcome == Outcome.NA
    f = _by(build_snapshot(action_types=["APPOINTMENT"], action_links=two))["ACT_004"]
    assert f.outcome == Outcome.OBSERVED and {r["provider"] for r in f.values["links"]} == {"you", "a booking/ordering partner"}


# ================================================== attributes / google updates
def test_appointment_attribute_group_is_optional():
    by = _by(build_snapshot())
    assert by["ATT_008"].outcome in (Outcome.NA, Outcome.PASS, Outcome.FAIL)
    set_raw = {"attributes": []}
    available = [{"parent": "attributes/requires_appointments", "valueType": "BOOL", "displayName": "Appointment required"}]
    assert _by(build_snapshot(attributes=(set_raw, available)))["ATT_008"].outcome == Outcome.FAIL
    set_raw = {"attributes": [{"name": "locations/1/attributes/requires_appointments", "values": [False]}]}
    assert _by(build_snapshot(attributes=(set_raw, available)))["ATT_008"].outcome == Outcome.PASS  # a 'No' is an answer


def test_pending_edits_are_observed_and_metadata_is_ignored():
    by = _by(build_snapshot(google_updated={"diffMask": "metadata", "pendingMask": "metadata,websiteUri"}))
    assert by["RSK_005"].outcome == Outcome.PASS
    assert by["RSK_012"].outcome == Outcome.OBSERVED and by["RSK_012"].values["fields_pending_review"] == ["websiteUri"]
    assert _by(build_snapshot(google_updated={"diffMask": "phoneNumbers"}))["RSK_005"].outcome == Outcome.FAIL


# ======================================================== evidence summaries
def test_performance_summary_weeks_keep_missing_as_null():
    perf = _perf(days=20)
    summary = performance_summary(perf)
    assert summary["granularity"] == "WEEK" and summary["data_through"] == "2026-10-07"
    covered = [w for w in summary["weeks"] if w["search_impressions"] is not None]
    assert len(covered) == 3  # 20 days touch 3 weekly buckets
    assert all(w["bookings"] is None for w in summary["weeks"])  # never fetched -> null, not 0
    assert performance_summary(None) is None and performance_summary(Performance()) is None


def test_keyword_summary_keeps_month_ranges_and_thresholds():
    s = keyword_summary(_perf(keywords=KW_NOW, previous=KW_BEFORE))
    assert s["granularity"] == "MONTH_RANGE"
    assert s["current"]["months"] == {"from_month": "2026-07", "to_month": "2026-09"}
    waxing = next(r for r in s["current"]["top"] if r["keyword"] == "waxing near me")
    assert waxing == {"keyword": "waxing near me", "impressions": None, "below_threshold": True, "threshold": 15}
    assert s["previous"]["months"]["to_month"] == "2026-06"


def test_api_exposes_summaries_only_while_evidence_is_retained():
    from types import SimpleNamespace

    now = datetime.now(timezone.utc)
    base = dict(id="00000000-0000-0000-0000-000000000001", gmb_location_id="l", audit_type="GMB", status="PARTIAL",
                failure_reason=None, attempt_count=1, engine_version="1.1.0", catalog_version="2026.10.2", created_at=now,
                started_at=now, completed_at=now, findings=None, ai_status="AI", ai_analysis={}, evidence_expires_at=now + timedelta(days=1),
                result_expires_at=now + timedelta(days=30))
    live = audit_dict(SimpleNamespace(**base, evidence={"business": {}, "findings": {}, "performance": {"weeks": []}, "search_keywords": {"current": {}}}))
    assert live["performance"] == {"weeks": []} and live["search_keywords"] == {"current": {}}
    old = audit_dict(SimpleNamespace(**base, evidence={"business": {}, "findings": {}}))  # an AUDIT-1 audit
    assert old["performance"] is None and old["search_keywords"] is None
    expired = audit_dict(SimpleNamespace(**dict(base, evidence_expires_at=now - timedelta(seconds=1)),
                                         evidence={"performance": {"weeks": []}}))
    assert expired["performance"] is None and expired["search_keywords"] is None


# ======================================================================== AI
def _rich():
    snap = build_snapshot(performance=_perf(recent_factor=0.7, keywords=KW_NOW, previous=KW_BEFORE),
                          voice_of_merchant={"verify": {"hasPendingVerification": True}},
                          action_types=["APPOINTMENT", "SHOP_ONLINE"], action_links=[dict(LINK, uri="http://book.example/a")])
    findings = run_checks(snap)
    return findings, score_audit(findings)


def _fid(findings, check_id):
    return next(f.finding_id for f in findings if f.check_id == check_id)


def test_template_with_every_audit2_source_passes_the_validator_untouched():
    findings, score = _rich()
    template = template_analysis(findings=findings, score=score)
    validate_analysis(template, findings=findings, score=score)
    assert sanitize_analysis(copy.deepcopy(template), findings=findings, score=score)[1] == []
    assert "penal" not in json.dumps(template).lower() and "suspend" not in json.dumps(template).lower()


def _minimal(findings, score):
    pri = next(f for f in findings if f.outcome == Outcome.FAIL)
    return {
        "executive_summary": [{"text": "Your profile has a few gaps to fix.", "finding_ids": [pri.finding_id]}],
        "overall_interpretation": {"text": "This reflects profile health.", "finding_ids": [pri.finding_id]},
        "strengths": [], "top_priorities": [], "opportunities": [], "domain_insights": [], "review_themes": [],
        "local_relevance_insights": [], "keyword_insights": [],
        "thirty_day_plan": [{"week": 1, "action": "Fix the first gap.", "finding_ids": [pri.finding_id]}],
        "sendlo_actions": [],
    }


def test_ai_input_lists_the_search_term_findings():
    from app.services.audit.ai import build_ai_input

    findings, score = _rich()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    ids = {f.finding_id: f.check_id for f in findings}
    assert {ids[i] for i in ai_input["search_term_finding_ids"]} >= {"KWD_001", "KWD_003"}
    assert all(ids[i] in ("KWD_001", "KWD_002", "KWD_003", "KWD_004", "REL_007") for i in ai_input["search_term_finding_ids"])


def test_trend_statement_with_cited_numbers_is_accepted():
    findings, score = _rich()
    out = _minimal(findings, score)
    per1 = next(f for f in findings if f.check_id == "PER_001")
    a, b = per1.values["last_28_days"], per1.values["previous_28_days"]
    out["domain_insights"] = [{"domain": "PERFORMANCE", "text": f"Impressions were {a} in the last 28 days, down from {b}.",
                               "finding_ids": [per1.finding_id]}]
    validate_analysis(out, findings=findings, score=score)


def test_trend_numbers_without_citation_are_rejected():
    findings, score = _rich()
    out = _minimal(findings, score)
    per1 = next(f for f in findings if f.check_id == "PER_001")
    out["domain_insights"] = [{"domain": "PERFORMANCE", "text": f"Impressions were {per1.values['last_28_days']} recently.",
                               "finding_ids": [_fid(findings, "PER_013")]}]
    with pytest.raises(AnalysisRejected, match="unsupported_number"):
        validate_analysis(out, findings=findings, score=score)


def test_keyword_insights_may_cite_only_search_term_findings():
    findings, score = _rich()
    out = _minimal(findings, score)
    out["keyword_insights"] = [{"text": "People search for keratin.", "finding_ids": [_fid(findings, "KWD_003")]}]
    validate_analysis(out, findings=findings, score=score)
    out["keyword_insights"] = [{"text": "Impressions changed.", "finding_ids": [_fid(findings, "PER_001")]}]
    with pytest.raises(AnalysisRejected, match="miscategorised_citation"):
        validate_analysis(out, findings=findings, score=score)


@pytest.mark.parametrize("text", ["Your booking link is broken.", "The broken booking link loses customers.",
                                  "Your ordering link does not work.", "The booking link doesn't work on mobile."])
def test_claims_that_a_link_is_broken_reject_the_whole_answer(text):
    """Sendlo never opens links, so it can never support such a claim."""
    findings, score = _rich()
    out = _minimal(findings, score)
    out["opportunities"] = [{"text": text, "finding_ids": [_fid(findings, "ACT_002")]}]
    with pytest.raises(AnalysisRejected, match="unverified_link_claim"):
        sanitize_analysis(out, findings=findings, score=score)


@pytest.mark.parametrize("text,reason", [
    ("Your impressions fell, so your Google ranking dropped.", "ranking_language"),
    ("Google penalized the profile, which is why calls fell.", "penalty_claim"),
    ("Competitors are getting your calls.", "competitor_claim"),
])
def test_performance_claims_with_forbidden_language_reject(text, reason):
    findings, score = _rich()
    out = _minimal(findings, score)
    out["domain_insights"] = [{"domain": "PERFORMANCE", "text": text, "finding_ids": [_fid(findings, "PER_001")]}]
    with pytest.raises(AnalysisRejected, match=reason):
        sanitize_analysis(out, findings=findings, score=score)


def test_link_wording_that_is_supported_is_allowed():
    findings, score = _rich()
    out = _minimal(findings, score)
    out["opportunities"] = [{"text": "Replace the booking link that does not use HTTPS.", "finding_ids": [_fid(findings, "ACT_002")]}]
    validate_analysis(out, findings=findings, score=score)


def test_wrong_domain_citation_for_a_new_finding_is_dropped():
    findings, score = _rich()
    out = _minimal(findings, score)
    out["domain_insights"] = [{"domain": "PROFILE", "text": "Verification needs attention.", "finding_ids": [_fid(findings, "RSK_011")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["domain_insights"] == [] and dropped[0].startswith("miscategorised_citation")
