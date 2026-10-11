"""GMB-AUDIT-3.3: edge cases found in the 2026-10-11 production verification (audit c1defbc0).

  * a COMPLAINT theme titled "Unprofessional ..." passed because the word occurs in a cited review excerpt —
    review wording must never exempt a statement from the allegation rule (trusted text still does);
  * "Google" in reviews was redacted as a personal name before reaching the AI."""

from __future__ import annotations

import pytest

from app.services.audit.ai import (
    AnalysisRejected,
    _check_claims,
    _redact_names,
    finalize_analysis,
    prepare_excerpts,
    sanitize_analysis,
    template_analysis,
    validate_analysis,
)
from app.services.audit.engine import run_checks
from app.services.audit.registry import Domain, Outcome
from app.services.audit.scoring import score_audit
from tests.audit_test_utils import build_snapshot, raw_posts, raw_profile, raw_reviews, ts
from tests.test_gmb_audit3 import _audit, _base, _id, _with_filler

KEEP = {"skyra", "beauty", "parlour", "vashi", "salon", "hair"}


def _complaint(findings, theme, text):
    return {"theme": theme, "sentiment": "COMPLAINT", "text": text, "finding_ids": [_id(findings, "REV_021")],
            "review_refs": ["R2"]}


def _excerpt_text(findings):
    return " ".join(e["text"] for f in findings if f.check_id == "REV_021" for e in f.values["excerpts"]).lower()


# ====================================================== Phase A: review wording never exempts
def test_the_production_case_unprofessional_complaint_title_is_now_dropped():
    findings, score = _audit()  # a review excerpt says "Very unprofessional and unreliable company ..."
    assert "unprofessional" in _excerpt_text(findings)
    out = _with_filler(_base(findings))
    out["review_themes"] = [_complaint(findings, "Unprofessional company", "Some reviews raise concerns about reliability.")]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped == ["unverified_allegation:review_themes[0].theme"]
    assert "nprofessional" not in str(cleaned)


@pytest.mark.parametrize("theme,text", [
    ("Reliability", "The company is unprofessional and unreliable."),       # mild, stated as fact
    ("Reliability", "Some reviews allege fraud and that salaries were never paid."),  # serious: never, even attributed
    ("Unreliable company", "Several customers mention concerns about reliability."),
])
def test_review_derived_allegations_are_dropped(theme, text):
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["review_themes"] = [_complaint(findings, theme, text)]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped[0].startswith("unverified_allegation")


@pytest.mark.parametrize("theme,text", [
    ("Professionalism concerns", "Some reviews raise concerns about professionalism and reliability."),
    ("Reliability", "Some reviews describe the service as unprofessional."),  # mild + attribution
    ("Service quality", "A few customers felt the experience did not meet their expectations."),
])
def test_neutral_or_attributed_complaints_are_kept(theme, text):
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["review_themes"] = [_complaint(findings, theme, text)]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert not dropped and cleaned["review_themes"][0]["theme"] == theme


def test_review_wording_cannot_exempt_a_claim_in_any_section():
    reviews = raw_reviews(12)
    reviews[0].update(comment="Honestly an award-winning team, would recommend")
    reviews[2].update(starRating="TWO", createTime=ts(15))
    reviews[2].pop("reviewReply", None)
    posts = [dict(p, createTime=ts(47 + i)) for i, p in enumerate(raw_posts(2))]
    findings = run_checks(build_snapshot(reviews=reviews, posts=posts))
    score = score_audit(findings)
    out = _with_filler(_base(findings), n=6)
    out["opportunities"].append({"text": "Customers call you an award-winning business.", "finding_ids": [_id(findings, "REV_021")]})
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert any(d.startswith("unsupported_claim") for d in dropped) and "award-winning" not in str(cleaned)


def test_trusted_text_still_exempts_business_name_and_catalogue_text():
    profile = raw_profile()
    profile["title"] = "Best Rated Salon"
    findings = run_checks(build_snapshot(profile=profile))
    score = score_audit(findings)
    name = next(f for f in findings if f.check_id == "PRF_001")
    _check_claims(f"{name.title}: {name.detail}", (name.detail or "").lower(), "x")  # the real name is exempt
    validate_analysis(finalize_analysis(template_analysis(findings=findings, score=score), findings=findings,
                                        score=score), findings=findings, score=score)
    with pytest.raises(AnalysisRejected, match="unsupported_claim"):  # but not without that evidence
        _check_claims("Best Rated Salon is the best salon in the area.", "", "x")


def test_citation_and_hard_rules_are_unchanged():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["review_themes"] = [{**_complaint(findings, "Reliability", "Some reviews raise concerns about reliability."),
                             "finding_ids": [_id(findings, "PST_002")]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped[0].startswith("miscategorised_citation")
    out["review_themes"] = [_complaint(findings, "Reliability", "Fixing this will rank you first on Google Maps.")]
    with pytest.raises(AnalysisRejected, match="ranking_language"):
        sanitize_analysis(out, findings=findings, score=score)


def test_druve_style_risk_still_leads_and_scores_are_unchanged():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    before = (score.overall_score, score.risk_gate)
    risk = next(f.finding_id for f in findings if f.domain == Domain.RISK and f.outcome == Outcome.FAIL)
    out = _with_filler(_base(findings))
    out["review_themes"] = [_complaint(findings, "Unprofessional company", "Some reviews raise concerns.")]
    cleaned, _ = sanitize_analysis(out, findings=findings, score=score)
    final = finalize_analysis(cleaned, findings=findings, score=score)
    assert final["top_priorities"][0]["finding_ids"] == [risk] and final["top_priorities"][0]["deterministic"] is True
    assert final["thirty_day_plan"][0]["finding_ids"] == [risk] and final["thirty_day_plan"][0]["deterministic"] is True
    validate_analysis(final, findings=findings, score=score)
    after = score_audit(findings)
    assert (after.overall_score, after.risk_gate) == before and before[1] == "HIGH"


# ======================================================= Phase B: "Google" is not a person
@pytest.mark.parametrize("text", [
    "I found them on Google and booked the same day",
    "Their Google reviews are accurate",
    "It was easy to find using Google Maps",
    "The hours on Google were right",
])
def test_google_stays_readable(text):
    assert _redact_names(text, KEEP) == text


def test_google_is_never_spread_as_a_name_but_real_names_still_are():
    excerpts = [{"ref": "R1", "rating": 5, "text": "Found them on Google, and Meera did my hair"},
                {"ref": "R2", "rating": 4, "text": "google maps directions were right; meera is kind"},
                {"ref": "R3", "rating": 5, "text": "Thanks to ankit on Google Maps"}]
    out = prepare_excerpts(excerpts, KEEP)
    joined = " ".join(e["text"] for e in out)
    assert "meera" not in joined.lower() and "ankit" not in joined.lower()
    assert joined.count("Google") == 2 and "google maps" in joined


@pytest.mark.parametrize("text,leak", [
    ("Priya on Google was helpful", "priya"),
    ("my stylist pooja found us on Google", "pooja"),
    ("Service by R.K. was good, per Google", "r.k."),
    ("call 98200 12345 or mail priya.sharma@gmail.com via Google", "98200"),
    ("follow @priya_styles on Google", "priya_styles"),
])
def test_names_contacts_and_handles_are_still_screened_next_to_google(text, leak):
    out = _redact_names(text, KEEP)
    assert leak not in out.lower() and "Google" in out
