"""GMB-AUDIT-3.4: findings of the 2026-10-11 Skyra report validation (audit 452db37e).

  * "year-on-year performance has improved" was kept although the only year-on-year comparison is for profile
    impressions (PER_002) and the statement cited the 28-day trends (or review/photo findings);
  * "0 exterior photos" / "No logo" stated an absence the API cannot prove — it only shows how photos are TAGGED
    (296 of Skyra's 298 owner photos carry no category)."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.services.audit.ai import (
    AI_PROMPT_VERSION,
    SYSTEM_PROMPT,
    AnalysisRejected,
    sanitize_analysis,
    template_analysis,
    validate_analysis,
)
from app.services.audit.engine import run_checks
from app.services.audit.registry import Outcome
from app.services.audit.scoring import score_audit
from tests.audit_test_utils import (
    build_snapshot,
    performance_from,
    raw_daily_metrics,
    raw_media,
    raw_posts,
    raw_reviews,
    ts,
)
from tests.test_gmb_audit3 import _audit, _base, _id, _with_filler


def _yoy(findings):
    return next(f for f in findings if f.check_id == "PER_002")


def _with(text, findings, cite, section="opportunities"):
    out = _with_filler(_base(findings), n=6)
    out[section] = out[section] + [{"text": text, "finding_ids": [_id(findings, c) for c in cite]}]
    return out


def _run(text, cite, section="opportunities"):
    findings, score = _audit()
    cleaned, dropped = sanitize_analysis(_with(text, findings, cite, section), findings=findings, score=score)
    return text in str(cleaned), dropped


# ======================================================================== year-on-year
def test_the_fixture_has_a_computed_impressions_comparison():
    findings, _ = _audit()
    assert _yoy(findings).outcome == Outcome.OBSERVED and "change_pct" in _yoy(findings).values


def test_a_yoy_impressions_claim_citing_the_yoy_finding_is_kept():
    findings, score = _audit()
    pct = abs(_yoy(findings).values["change_pct"])
    word = "higher" if _yoy(findings).values["change_pct"] > 0 else "lower"
    text = f"Profile impressions are {pct}% {word} than in the same period last year."
    cleaned, dropped = sanitize_analysis(_with(text, findings, ["PER_002"]), findings=findings, score=score)
    assert not dropped and text in str(cleaned)


def _matching_words(findings):
    """Wording that agrees with the fixture's computed year-on-year direction."""
    return ("grew", "more often") if _yoy(findings).values["direction"] == "up" else ("fell", "less often")


@pytest.mark.parametrize("template", ["Impressions {verb} year-on-year.", "Your profile was shown {often} than a year ago."])
def test_wording_variants_about_impressions_are_kept(template):
    findings, _ = _audit()
    verb, often = _matching_words(findings)
    kept, dropped = _run(template.format(verb=verb, often=often), ["PER_002"])
    assert kept and not dropped


@pytest.mark.parametrize("template", ["Impressions {verb} year-on-year.", "Impressions are {cmp} than a year before.",
                                      "Your profile was shown {often} than twelve months ago."])
def test_a_yoy_claim_in_the_wrong_direction_is_dropped(template):
    findings, _ = _audit()
    up = _yoy(findings).values["direction"] == "up"
    wrong = dict(verb="fell" if up else "grew", cmp="lower" if up else "higher", often="less often" if up else "more often")
    kept, dropped = _run(template.format(**wrong), ["PER_002"])
    assert not kept and dropped == ["unsupported_yoy:opportunities[6]"]


def test_naming_last_years_dates_is_a_yoy_claim():
    findings, _ = _audit()
    year = _yoy(findings).values["last_year_period"]["from"][:4]
    kept, dropped = _run(f"Calls are up compared with September {year}.", ["PER_002"])  # no YoY phrase, other metric
    assert not kept and dropped == ["unsupported_yoy:opportunities[6]"]
    pct = abs(_yoy(findings).values["change_pct"])
    word = "higher" if _yoy(findings).values["direction"] == "up" else "lower"
    kept, dropped = _run(f"Impressions were {pct}% {word} than in September {year}.", ["PER_002"])
    assert kept and not dropped


def test_a_mixed_28_day_and_yoy_sentence_is_not_direction_checked_but_still_metric_checked():
    """Citing a 28-day trend too may legitimately carry both directions; the metric rule still applies."""
    kept, dropped = _run("Impressions fell in the last 28 days and are also lower year-on-year.", ["PER_001", "PER_002"])
    assert kept and not dropped
    kept, dropped = _run("Impressions fell in the last 28 days but calls are up year-on-year.", ["PER_001", "PER_002"])
    assert not kept and dropped == ["unsupported_yoy:opportunities[6]"]


@pytest.mark.parametrize("text,cite", [
    # the exact production sentence: cites the 28-day trends only
    ("Recent performance shows a drop in profile impressions and calls in the last 28 days compared to the previous "
     "28 days, even though year-on-year performance has improved.", ["PER_001", "PER_003"]),
    # the exact production interpretation: cites review / photo findings
    ("Furthermore, while year-on-year metrics indicate growth, recent declines in key performance indicators "
     "highlight the need for strategic adjustments.", ["REV_008"]),
    ("Year-on-year metrics indicate growth.", ["PHO_003"]),
    # generalised beyond impressions, even with the right citation
    ("Year-on-year performance improved.", ["PER_002"]),
    ("Calls rose compared with last year.", ["PER_002"]),
    ("Impressions and calls are both up year over year.", ["PER_002"]),
    ("Your business is growing year-on-year.", ["PER_002"]),
    # the right metric but no year-on-year evidence cited
    ("Impressions improved year-on-year.", ["PER_001"]),
    ("Impressions are up on last year (YoY).", ["PER_003"]),
])
def test_unsupported_year_on_year_claims_are_dropped(text, cite):
    kept, dropped = _run(text, cite)
    assert not kept and dropped == ["unsupported_yoy:opportunities[6]"]


def test_a_uncomputed_yoy_finding_does_not_support_a_claim():
    reviews = raw_reviews(12)
    reviews[2].update(starRating="TWO", createTime=ts(15))
    reviews[2].pop("reviewReply", None)
    end = date(2026, 10, 7)
    start = end - timedelta(days=120)  # far less than a year of history -> PER_002 UNKNOWN
    perf = performance_from(raw_daily_metrics(start=start, end=end), start=start, end=end)
    findings = run_checks(build_snapshot(reviews=reviews, posts=[dict(p, createTime=ts(47)) for p in raw_posts(1)], performance=perf))
    assert _yoy(findings).outcome == Outcome.UNKNOWN
    score = score_audit(findings)
    out = _with_filler(_base(findings), n=6)
    out["opportunities"].append({"text": "Impressions grew year-on-year.", "finding_ids": [_yoy(findings).finding_id]})
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert dropped == ["unsupported_yoy:opportunities[6]"]


@pytest.mark.parametrize("text,cite", [
    ("Profile impressions fell 30% in the last 28 days compared with the 28 days before.", ["PER_001"]),
    ("Keep posting through the year to stay visible.", ["PST_002"]),
    ("Your hours are complete for this year's holidays.", ["PST_002"]),
])
def test_non_yoy_statements_are_unaffected(text, cite):
    kept, dropped = _run(text, cite)
    assert kept and not dropped


def test_a_yoy_summary_or_interpretation_falls_back_to_the_template_text():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["overall_interpretation"] = {"text": "Year-on-year metrics indicate growth.", "finding_ids": [_id(findings, "REV_008")]}
    out["executive_summary"] = [{"text": "Year-on-year performance has improved.", "finding_ids": [_id(findings, "PER_001")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    template = template_analysis(findings=findings, score=score)
    assert sorted(cleaned["deterministic_sections"]) == ["executive_summary", "overall_interpretation"]
    assert cleaned["overall_interpretation"] == template["overall_interpretation"]
    assert cleaned["executive_summary"] == template["executive_summary"]
    assert "year-on-year" not in str(cleaned).lower()


def test_a_yoy_priority_is_dropped_and_others_survive():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["top_priorities"] = [
        {"priority": 1, "title": "Keep the year-on-year growth going", "why_it_matters": "Performance is up on last year.",
         "recommended_action": "Post weekly.", "finding_ids": [_id(findings, "PST_002")]},
        {"priority": 2, "title": "Post more often", "why_it_matters": "Your last post is old.",
         "recommended_action": "Post weekly.", "finding_ids": [_id(findings, "PST_002")]},
    ]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert [p["title"] for p in cleaned["top_priorities"]] == ["Post more often"] and dropped[0].startswith("unsupported_yoy")


@pytest.mark.parametrize("ids", [[], ["F-999"], None, "PER_002"])
def test_missing_or_malformed_references_on_a_yoy_claim_fail_safely(ids):
    findings, score = _audit()
    out = _with_filler(_base(findings), n=6)
    out["opportunities"].append({"text": "Impressions grew year-on-year.", "finding_ids": ids})
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert "year-on-year" not in str(cleaned) and dropped


def test_when_everything_is_unsupported_the_whole_answer_falls_back():
    findings, score = _audit()
    out = _base(findings)
    out["top_priorities"] = [{"priority": 1, "title": "Year-on-year growth", "why_it_matters": "Up on last year.",
                              "recommended_action": "Keep it up.", "finding_ids": [_id(findings, "PST_002")]}]
    with pytest.raises(AnalysisRejected):
        sanitize_analysis(out, findings=findings, score=score)


def test_the_template_and_catalogue_text_still_validate():
    findings, score = _audit()
    validate_analysis(template_analysis(findings=findings, score=score), findings=findings, score=score)
    # PER_002's own recommendation mentions a year-on-year change without "impressions": trusted, so exempt.
    rec = _yoy(findings).recommendation
    kept, dropped = _run(rec, ["PER_002"])
    assert kept and not dropped


def test_prompt_version_and_rule():
    assert AI_PROMPT_VERSION == "audit-7"
    assert "ONLY for profile impressions" in SYSTEM_PROMPT


def test_old_analyses_are_not_retroactively_changed():
    from datetime import datetime, timezone

    from app.schemas.audit import audit_dict

    findings, _ = _audit()
    stored = {"executive_summary": [{"text": "Year-on-year performance has improved.", "finding_ids": ["F-001"]}]}
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(id="00000000-0000-0000-0000-000000000001", gmb_location_id="l", audit_type="GMB",
                          status="COMPLETED", failure_reason=None, attempt_count=1, engine_version="1.1.0",
                          catalog_version="2026.10.2", created_at=now, started_at=now, completed_at=now, findings=None,
                          ai_status="AI", ai_analysis=stored, evidence={"business": {}, "findings": {}},
                          evidence_expires_at=now + timedelta(days=1), result_expires_at=now + timedelta(days=30))
    assert audit_dict(row)["analysis"] == stored  # validation runs at audit time only; stored records load as-is


# ============================================================================ photos
def _media(*cats):
    items = [{"mediaFormat": "PHOTO", "locationAssociation": {"category": c} if c else {}, "createTime": ts(10 + i)}
             for i, c in enumerate(cats)]
    return {"mediaItems": items, "totalMediaItemCount": len(items)}


def _photo(findings, check):
    f = next(x for x in findings if x.check_id == check)
    return f.outcome, f.detail, f.values


def test_categorised_photos_pass_with_tag_wording():
    findings = run_checks(build_snapshot(media=raw_media()))
    assert _photo(findings, "PHO_005")[:2] == (Outcome.PASS, "1 photo tagged as Exterior")
    assert _photo(findings, "PHO_003")[:2] == (Outcome.PASS, "Logo set")


def test_untagged_photos_are_reported_as_untagged_not_absent():
    findings = run_checks(build_snapshot(media=_media("COVER", "PROFILE", *["ADDITIONAL"] * 296)))
    outcome, detail, values = _photo(findings, "PHO_005")
    assert outcome == Outcome.FAIL and detail == "0 photos tagged as Exterior; 296 owner photos have no category"
    assert values == {"exterior_items": 0, "uncategorised_items": 296}
    assert _photo(findings, "PHO_006")[1] == "0 photos tagged as Interior; 296 owner photos have no category"
    assert _photo(findings, "PHO_007")[1] == "0 photos tagged as team, work or product; 296 owner photos have no category"


def test_logo_wording_says_what_the_api_establishes():
    findings = run_checks(build_snapshot(media=_media("COVER", "PROFILE", "ADDITIONAL")))
    outcome, detail, values = _photo(findings, "PHO_003")
    assert outcome == Outcome.FAIL and "No logo" not in detail
    assert detail == "0 photos tagged as Logo; 1 owner photo has no category — check the logo shown in your Google Business Profile"
    assert values["logo_items"] == 0


def test_no_photos_at_all_says_zero_tagged_without_an_untagged_note():
    findings = run_checks(build_snapshot(media={"mediaItems": [], "totalMediaItemCount": 0}))
    assert _photo(findings, "PHO_005")[1] == "0 photos tagged as Exterior"


def test_items_without_any_category_count_as_untagged():
    findings = run_checks(build_snapshot(media=_media(None, None, "COVER")))
    assert _photo(findings, "PHO_006")[1] == "0 photos tagged as Interior; 2 owner photos have no category"


def test_photo_scores_and_outcomes_are_unchanged_by_the_wording():
    findings = run_checks(build_snapshot(media=_media("COVER", "PROFILE", *["ADDITIONAL"] * 296)))
    by = {f.check_id: f.outcome for f in findings if f.check_id.startswith("PHO_")}
    assert by["PHO_003"] == by["PHO_005"] == by["PHO_006"] == by["PHO_007"] == Outcome.FAIL
    assert score_audit(findings).overall_score is not None
