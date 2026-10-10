"""GMB-AUDIT-1: deterministic engine, catalogue and scoring — pure logic, no
DB, no Google, no AI. Snapshots are built from realistic raw Google payloads
through the real parsers (`tests/audit_test_utils.py`)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.services.audit.catalog import CATALOG, CATALOG_VERSION, catalog_as_dicts
from app.services.audit.engine import Finding, run_checks
from app.services.audit.registry import DOMAIN_WEIGHTS, SENDLO_ACTIONS, CheckSpec, Domain, Outcome, Severity
from app.services.audit.scoring import CRITICAL_CAP, HIGH_CAP, score_audit
from app.services.audit.snapshot import SendloConfig, Source, SourceState
from tests.audit_test_utils import (
    NOW,
    build_snapshot,
    performance_from,
    raw_daily_metrics,
    raw_posts,
    raw_profile,
    raw_reviews,
    ts,
)


def _by_check(findings: list[Finding]) -> dict[str, Finding]:
    return {f.check_id: f for f in findings}


def _run(**kw) -> dict[str, Finding]:
    return _by_check(run_checks(build_snapshot(**kw)))


# ------------------------------------------------------------------ catalogue
def test_catalogue_size_and_integrity():
    assert 95 <= len(CATALOG) <= 150
    ids = [s.check_id for s in CATALOG]
    assert len(ids) == len(set(ids))
    for spec in CATALOG:
        assert spec.title and spec.description and spec.rule and spec.recommendation
        assert spec.evidence_requirements and spec.sources
        assert spec.sendlo_action is None or spec.sendlo_action in SENDLO_ACTIONS
    domains = {s.domain for s in CATALOG}
    assert domains == set(Domain)
    assert CATALOG_VERSION


def test_catalogue_metadata_export_has_every_field():
    rows = catalog_as_dicts()
    assert {"check_id", "domain", "severity", "description", "rule", "evidence_requirements", "recommendation", "sources"} <= set(rows[0])


def test_fixed_catalogue_text_never_contains_ranking_language():
    import re

    bad = re.compile(r"\brank|#1 |\bguarantee|\bcompetitor", re.IGNORECASE)
    for spec in CATALOG:
        assert not bad.search(spec.title + spec.recommendation + spec.description), spec.check_id


def test_finding_ids_are_stable_catalogue_positions():
    f1, f2 = run_checks(build_snapshot()), run_checks(build_snapshot())
    assert [f.finding_id for f in f1] == [f.finding_id for f in f2] == [f"F-{i:03d}" for i in range(1, len(CATALOG) + 1)]


# --------------------------------------------------------- healthy baseline
def test_healthy_profile_scores_well_without_performance():
    findings = run_checks(build_snapshot())
    score = score_audit(findings)
    by = _by_check(findings)
    assert by["PRF_001"].outcome == Outcome.PASS
    assert by["CAT_001"].outcome == Outcome.PASS
    assert by["REV_006"].outcome == Outcome.PASS
    assert by["PST_002"].outcome == Outcome.PASS
    assert by["PHO_003"].outcome == Outcome.PASS
    assert score.risk_gate == "NONE"
    assert score.overall_score is not None and score.overall_score >= 80
    perf = next(d for d in score.domains if d.domain == Domain.PERFORMANCE)
    assert perf.status == "INSUFFICIENT_DATA" and perf.score is None
    assert all(f.outcome == Outcome.UNKNOWN for f in findings if f.domain == Domain.PERFORMANCE)


# ------------------------------------------------------ individual outcomes
def test_pass_partial_fail_on_description_length():
    p = raw_profile()
    assert _run(profile=p)["PRF_003"].outcome == Outcome.PASS
    p["profile"]["description"] = "x" * 150
    assert _run(profile=p)["PRF_003"].outcome == Outcome.PARTIAL
    p["profile"]["description"] = "short"
    assert _run(profile=p)["PRF_003"].outcome == Outcome.FAIL


def test_missing_description_fails_presence_and_makes_length_na():
    p = raw_profile()
    del p["profile"]
    by = _run(profile=p)
    assert by["PRF_002"].outcome == Outcome.FAIL
    assert by["PRF_003"].outcome == Outcome.NA


def test_description_with_contact_details_fails():
    p = raw_profile()
    p["profile"]["description"] += " Call +91 98765 43210 or visit www.skyra.example"
    assert _run(profile=p)["PRF_004"].outcome == Outcome.FAIL


def test_http_website_fails_https_check_and_social_link_partial():
    p = raw_profile()
    p["websiteUri"] = "http://instagram.com/skyra"
    by = _run(profile=p)
    assert by["PRF_009"].outcome == Outcome.FAIL
    assert by["PRF_010"].outcome == Outcome.PARTIAL


def test_overlapping_hours_fail():
    p = raw_profile()
    p["regularHours"]["periods"].append({"openDay": "MONDAY", "openTime": {"hours": 12}, "closeDay": "MONDAY", "closeTime": {"hours": 14}})
    assert _run(profile=p)["HRS_002"].outcome == Outcome.FAIL


def test_overnight_period_is_valid():
    p = raw_profile()
    p["regularHours"]["periods"] = [{"openDay": "FRIDAY", "openTime": {"hours": 20}, "closeDay": "SATURDAY", "closeTime": {"hours": 2}}]
    assert _run(profile=p)["HRS_002"].outcome == Outcome.PASS


def test_service_coverage_against_google_category_catalogue():
    by = _run()
    f = by["SVC_003"]
    assert f.outcome == Outcome.PASS  # 2 of 3 catalogue services present
    assert f.values["covered"] == 2 and f.values["catalogue_size"] == 3
    assert f.values["missing_examples"] == ["Waxing"]


def test_no_catalogue_means_service_coverage_na_not_fail():
    by = _run(categories=[])
    assert by["SVC_003"].outcome == Outcome.NA


def test_owner_services_missing_on_google():
    by = _run(sendlo=SendloConfig(owner_services=["Facials", "Threading"], account_scope="business.manage"))
    assert by["SVC_008"].outcome == Outcome.PARTIAL
    assert by["SVC_008"].values["missing_on_google"] == ["Threading"]


def test_unanswered_negative_reviews():
    reviews = raw_reviews(10)
    reviews[0].update(starRating="ONE", createTime=ts(20))
    reviews[0].pop("reviewReply")
    by = _run(reviews=reviews)
    assert by["REV_008"].outcome == Outcome.FAIL
    assert by["REV_009"].outcome == Outcome.FAIL
    assert by["REV_008"].values["unanswered_negative"] == 1


def test_response_rate_bands():
    reviews = raw_reviews(10, answered=False)
    for r in reviews[:5]:
        r["reviewReply"] = {"comment": "Thanks for the kind words and see you soon", "updateTime": r["createTime"]}
    by = _run(reviews=reviews)
    assert by["REV_006"].outcome == Outcome.PARTIAL
    assert by["REV_006"].values["response_rate_pct"] == 50


def test_copy_pasted_replies_detected():
    reviews = raw_reviews(10)
    for r in reviews:
        r["reviewReply"]["comment"] = "Thank you!"
    by = _run(reviews=reviews)
    assert by["REV_018"].outcome == Outcome.FAIL
    assert by["REV_017"].outcome == Outcome.PARTIAL


def test_stale_posts_fail_recency():
    by = _run(posts=[dict(p, createTime=ts(70 + i)) for i, p in enumerate(raw_posts(3))])
    assert by["PST_002"].outcome == Outcome.FAIL
    assert by["PST_002"].values["days_since_last_post"] == 70


def test_phone_number_in_post_text_fails():
    posts = raw_posts(3)
    posts[0]["summary"] += " Call 98765 43210 now."
    assert _run(posts=posts)["PST_013"].outcome == Outcome.FAIL


def test_photo_categories_come_only_from_google_labels():
    media = {"mediaItems": [{"mediaFormat": "PHOTO", "locationAssociation": {"category": "ADDITIONAL"}, "createTime": ts(5)}], "totalMediaItemCount": 1}
    by = _run(media=media)
    assert by["PHO_003"].outcome == Outcome.FAIL  # no LOGO label -> no logo, never inferred
    assert by["PHO_004"].outcome == Outcome.FAIL
    assert by["PHO_002"].outcome == Outcome.PARTIAL


def test_attribute_coverage():
    by = _run()
    assert by["ATT_001"].outcome == Outcome.PASS
    assert {k: by["ATT_002"].values[k] for k in ("answered", "available", "coverage_pct")} == {"answered": 4, "available": 5, "coverage_pct": 80}
    assert len(by["ATT_002"].values["unanswered_examples"]) == 1
    assert by["ATT_003"].outcome == Outcome.PASS


# ------------------------------------------------------------ UNKNOWN / NA
def test_failed_source_makes_its_checks_unknown_never_fail():
    snap = build_snapshot(states={Source.MEDIA: SourceState.FAILED})
    by = _by_check(run_checks(snap))
    pho = [f for f in by.values() if f.domain == Domain.PHOTOS]
    assert pho and all(f.outcome == Outcome.UNKNOWN for f in pho)
    assert by["PHO_001"].values["missing_sources"] == ["MEDIA"]
    score = score_audit(list(by.values()))
    photos = next(d for d in score.domains if d.domain == Domain.PHOTOS)
    assert photos.status == "INSUFFICIENT_DATA" and photos.score is None


def test_sendlo_config_checks_are_na_without_sendlo_setup():
    by = _run(sendlo=SendloConfig())
    for cid in ("PRF_016", "PRF_017", "CAT_004", "SVC_008", "PHO_012"):
        assert by[cid].outcome == Outcome.NA, cid


def test_rule_exception_is_unknown_not_a_crash():
    def boom(snap):
        raise RuntimeError("bad rule")

    spec = CheckSpec("TST_001", Domain.PROFILE, "PROFILE", Severity.HIGH, "t", "d", "r", ("x",), "rec", (Source.PROFILE,), boom)
    [f] = run_checks(build_snapshot(), catalog=(spec,))
    assert f.outcome == Outcome.UNKNOWN and f.values == {"rule_error": True}


# ------------------------------------------------------------- new business
def test_new_business_is_observed_not_failed():
    p = raw_profile()
    p["openInfo"]["openingDate"] = {"year": 2026, "month": 8, "day": 1}
    snap = build_snapshot(profile=p, reviews=[], total_reviews=0, average_rating=None, posts=[])
    assert snap.early_stage
    by = _by_check(run_checks(snap))
    assert by["REV_001"].outcome == Outcome.OBSERVED
    assert by["PST_001"].outcome == Outcome.OBSERVED
    assert by["REV_002"].outcome == Outcome.NA
    assert by["PST_003"].outcome == Outcome.NA
    score = score_audit(list(by.values()))
    assert score.overall_score is not None and score.overall_score >= 70


def test_established_business_without_reviews_or_posts_fails():
    # Opened in 2019 (fixture): zero reviews and zero posts are "missing despite
    # an established profile", not "new".
    snap = build_snapshot(reviews=[], total_reviews=0, average_rating=None, posts=[])
    assert not snap.early_stage
    by = _by_check(run_checks(snap))
    assert by["REV_001"].outcome == Outcome.FAIL
    assert by["PST_001"].outcome == Outcome.FAIL


def test_unknown_opening_date_with_no_reviews_is_early_stage():
    p = raw_profile()
    del p["openInfo"]["openingDate"]
    snap = build_snapshot(profile=p, reviews=[], total_reviews=0, average_rating=None, posts=[])
    assert snap.early_stage
    assert _by_check(run_checks(snap))["REV_001"].outcome == Outcome.OBSERVED


# ------------------------------------------------------------------ scoring
def _f(domain, severity, outcome, conf=1.0, check_id="X") -> Finding:
    return Finding("F-000", check_id, "1", outcome, severity, domain, "A", "t", "r", conf, [], None, NOW)


def test_severity_weighting_and_domain_score_math():
    findings = [
        _f(Domain.PROFILE, Severity.CRITICAL, Outcome.PASS),  # 8 * 1
        _f(Domain.PROFILE, Severity.HIGH, Outcome.FAIL),  # 5 * 0
        _f(Domain.PROFILE, Severity.MEDIUM, Outcome.PARTIAL),  # 3 * 0.5
        _f(Domain.PROFILE, Severity.INFO, Outcome.FAIL),  # weight 0 -> ignored
        _f(Domain.PROFILE, Severity.LOW, Outcome.NA),  # excluded
    ]
    d = next(x for x in score_audit(findings).domains if x.domain == Domain.PROFILE)
    assert d.status == "SCORED"
    assert d.score == round(100 * (8 + 1.5) / 16)
    assert d.coverage == 1.0


def test_coverage_below_60_percent_is_insufficient_data():
    findings = [
        _f(Domain.SERVICES, Severity.HIGH, Outcome.PASS),  # 5 evaluated
        _f(Domain.SERVICES, Severity.CRITICAL, Outcome.UNKNOWN),  # 8 unknown -> 5/13 < 0.6
    ]
    d = next(x for x in score_audit(findings).domains if x.domain == Domain.SERVICES)
    assert d.status == "INSUFFICIENT_DATA" and d.score is None
    assert round(d.coverage, 2) == round(5 / 13, 2)


def test_overall_renormalises_over_scored_domains():
    findings = [_f(Domain.PROFILE, Severity.HIGH, Outcome.PASS), _f(Domain.REPUTATION, Severity.HIGH, Outcome.FAIL),
                _f(Domain.CATEGORIES, Severity.HIGH, Outcome.PASS), _f(Domain.SERVICES, Severity.HIGH, Outcome.PASS)]
    s = score_audit(findings)
    # PROFILE 20*100, REPUTATION 20*0, CATEGORIES 10*100, SERVICES 10*100 over 60
    assert s.overall_score == round((2000 + 0 + 1000 + 1000) / 60)
    assert s.overall_band in ("GOOD", "NEEDS_ATTENTION", "EXCELLENT", "POOR")


def test_overall_insufficient_when_under_half_the_weight_is_available():
    s = score_audit([_f(Domain.PROFILE, Severity.HIGH, Outcome.PASS)])
    assert s.overall_score is None and s.overall_band == "INSUFFICIENT_DATA"


@pytest.mark.parametrize("severity,cap,gate", [(Severity.CRITICAL, CRITICAL_CAP, "CRITICAL"), (Severity.HIGH, HIGH_CAP, "HIGH")])
def test_risk_gate_caps_overall_score(severity, cap, gate):
    good = [_f(d, Severity.HIGH, Outcome.PASS) for d in DOMAIN_WEIGHTS if d != Domain.PERFORMANCE]
    s = score_audit(good + [_f(Domain.RISK, severity, Outcome.FAIL, check_id="RSK_X")])
    assert s.risk_gate == gate
    assert s.overall_score == cap
    assert s.risk_findings == ["RSK_X"]
    if gate == "CRITICAL":
        assert s.overall_band == "ACTION_REQUIRED"


def test_risk_is_never_averaged_into_a_domain():
    s = score_audit([_f(Domain.RISK, Severity.HIGH, Outcome.PASS)])
    assert Domain.RISK not in {d.domain for d in s.domains}


def test_unverified_profile_triggers_critical_gate():
    p = raw_profile()
    p["metadata"]["hasVoiceOfMerchant"] = False
    findings = run_checks(build_snapshot(profile=p))
    s = score_audit(findings)
    assert _by_check(findings)["RSK_003"].outcome == Outcome.FAIL
    assert s.risk_gate == "CRITICAL" and s.overall_score <= CRITICAL_CAP


def test_google_updated_diff_mask_is_a_high_risk():
    findings = run_checks(build_snapshot(google_updated={"diffMask": "phoneNumbers,websiteUri"}))
    f = _by_check(findings)["RSK_005"]
    assert f.outcome == Outcome.FAIL and f.values["fields_changed_by_google"] == ["phoneNumbers", "websiteUri"]
    assert score_audit(findings).risk_gate == "HIGH"


def test_google_updated_output_only_metadata_is_not_a_risk():
    # Live 2026-10-10: Google's diffMask included "metadata" (output-only) next to real fields.
    only_meta = run_checks(build_snapshot(google_updated={"diffMask": "metadata"}))
    f = _by_check(only_meta)["RSK_005"]
    assert f.outcome == Outcome.PASS and f.values["fields_changed_by_google"] == []
    assert score_audit(only_meta).risk_gate == "NONE"
    mixed = _by_check(run_checks(build_snapshot(google_updated={"diffMask": "metadata,phoneNumbers"})))["RSK_005"]
    assert mixed.outcome == Outcome.FAIL and mixed.values["fields_changed_by_google"] == ["phoneNumbers"]


def test_name_stuffing_is_flagged_never_failed():
    p = raw_profile()
    p["title"] = "Skyra | Best Beauty Salon in Vashi"
    f = _by_check(run_checks(build_snapshot(profile=p)))["RSK_007"]
    assert f.outcome == Outcome.PARTIAL


def test_sendlo_configuration_never_changes_the_score():
    a = score_audit(run_checks(build_snapshot(sendlo=SendloConfig(account_scope="business.manage"))))
    b = score_audit(run_checks(build_snapshot(sendlo=SendloConfig(
        account_scope="business.manage", owner_services=["Facials"], has_logo=True, business_name="Skyra Beauty Parlour",
        category="Beauty salon", language="en", location_enabled=True, review_sync_status="OK", profile_sync_status="OK"))))
    assert a.overall_score == b.overall_score


def test_sendlo_action_only_on_actionable_outcomes():
    by = _run()
    assert by["PST_002"].sendlo_action is None  # PASS -> nothing to fix
    posts = [dict(p, createTime=ts(80)) for p in raw_posts(2)]
    by = _run(posts=posts)
    assert by["PST_002"].sendlo_action["key"] == "POST_SERIES"
    assert by["PST_002"].sendlo_action["type"] == "SENDLO_AVAILABLE"


# -------------------------------------------------------------- performance
def _perf(**kw):
    end = date(2026, 10, 7)
    start = end - timedelta(days=399)
    return performance_from(raw_daily_metrics(start=start, end=end, **kw), start=start, end=end,
                            keywords=[{"searchKeyword": "hair salon vashi", "insightsValue": {"value": "120"}},
                                      {"searchKeyword": "skyra beauty parlour", "insightsValue": {"value": "90"}},
                                      {"searchKeyword": "waxing near me", "insightsValue": {"threshold": "15"}}])


def test_performance_trends_are_observed_never_scored_as_defects():
    """GMB-AUDIT-2: a 30% decline is reported with its periods, not failed."""
    findings = run_checks(build_snapshot(performance=_perf(recent_factor=0.7)))
    by = _by_check(findings)
    for cid in ("PER_001", "PER_003", "PER_004", "PER_005", "PER_006"):
        assert by[cid].outcome == Outcome.OBSERVED, cid
    assert by["PER_001"].values["change_pct"] == -30 and by["PER_001"].values["direction"] == "down"
    assert by["PER_001"].values["current_period"] == {"from": "2026-09-10", "to": "2026-10-07"}
    assert by["PER_002"].outcome == Outcome.OBSERVED
    assert by["KWD_001"].outcome == Outcome.OBSERVED
    # "waxing" appears nowhere on the profile text; "hair salon vashi" does.
    assert by["REL_007"].values["unreflected_keywords"] == ["waxing near me"]
    assert by["REL_007"].outcome == Outcome.PARTIAL
    # Scored: the channels the profile offers produce actions.
    for cid in ("PER_007", "PER_011", "PER_012"):
        assert by[cid].outcome == Outcome.PASS, cid
    perf = next(d for d in score_audit(findings).domains if d.domain == Domain.PERFORMANCE)
    assert perf.status == "SCORED" and perf.score == 100


def test_flat_performance_is_flat():
    by = _by_check(run_checks(build_snapshot(performance=_perf(recent_factor=1.0))))
    assert by["PER_001"].outcome == Outcome.OBSERVED
    assert by["PER_001"].values["change_pct"] == 0 and by["PER_001"].values["direction"] == "flat"
