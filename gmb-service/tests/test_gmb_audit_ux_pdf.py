"""GMB-AUDIT-UX-2 / UX-2.1: the redesigned PDF report and its plain-English wording.

Page 1 (dial + cap, result breakdown, the three steps to fix first, the area map, what's working well beside the
30-day plan, how the score works), "What to improve" (top three as cards, everything else by area and priority) and
"Every check, area by area". Presentation only: every value comes from the stored audit. Pure rendering — no
database, Google or AI.
"""

from __future__ import annotations

import io
import re
from datetime import datetime, timezone

import pytest
from pypdf import PdfReader

from app.services.audit import display_copy as D
from app.services.audit.pdf_report import BAND_MEANINGS, build_audit_pdf
from app.services.audit.report import ReportContent

GEN = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
DISCLAIMER = ("This audit measures the health and completeness of your Google Business Profile and your own observed "
              "performance. It does not measure, predict or guarantee where your business appears in Google Search or Maps.")


def _domain(key, label, score, fail=0, partial=0, passed=5):
    return {"domain": key, "label": label, "status": "SCORED" if score is not None else "INSUFFICIENT_DATA",
            "score": score, "counts": {"FAIL": fail, "PARTIAL": partial, "PASS": passed}}


def _audit(**over) -> dict:
    result = {"overall_score": 59, "overall_band": "NEEDS_ATTENTION", "risk_gate": "NONE", "coverage_pct": 91,
              "confidence_label": "HIGH", "finding_counts": {"FAIL": 2, "PARTIAL": 1, "PASS": 70, "UNKNOWN": 2},
              "domain_scores": {"PROFILE": _domain("PROFILE", "Profile Health", 88, 1, 1, 12),
                                "PHOTOS": _domain("PHOTOS", "Photos", 100, 0, 0, 8),
                                "PERFORMANCE": _domain("PERFORMANCE", "Performance", None, 0, 0, 0),
                                "RISK": {"domain": "RISK", "status": "GATE"}},
              "source_status": {}}
    result.update(over.pop("result", {}))
    a = {"status": "COMPLETED", "completed_at": "2026-10-10T10:00:40+00:00", "evidence_available": True,
         "business": {"name": "Acme Coffee"}, "result": result, "disclaimer": DISCLAIMER}
    a.update(over)
    return a


def _f(i, check_id, outcome="FAIL", severity="HIGH", area="PROFILE", detail=None, title="Catalogue title",
       rec="Catalogue recommendation.", action=None) -> dict:
    return {"finding_id": f"F-{i:03d}", "check_id": check_id, "title": title, "outcome": outcome, "severity": severity,
            "impact_area": area, "recommendation": rec, "evidence": {"detail": detail} if detail else {},
            "sendlo_action": action, "source": ["Google Business Profile"], "confidence": 0.9}


FINDINGS = [
    _f(1, "RSK_005", area="RISK", detail="Google changed 1 detail on your profile: phoneNumbers",
       title="No unreviewed Google updates"),
    _f(2, "REV_007", area="REPUTATION", detail="3 of 11 recent reviews have a reply (27%)", title="Recent review response rate",
       action={"key": "REVIEW_REPLIES", "type": "SENDLO_AVAILABLE", "label": "Reply to reviews with Sendlo"}),
    _f(3, "PHO_001", severity="MEDIUM", area="PHOTOS", detail="No owner photos (see PHO_001)", title="Owner photos are present"),
    _f(4, "PRF_003", outcome="PARTIAL", severity="MEDIUM", detail="Description length 22 of 750 characters"),
    _f(5, "PRF_001", outcome="PASS", severity="HIGH"),
    _f(6, "PER_001", outcome="UNKNOWN", severity="MEDIUM", area="PERFORMANCE"),
    _f(7, "PRF_013", outcome="NA", severity="LOW"),
    _f(8, "REV_016", outcome="OBSERVED", severity="INFO", area="REPUTATION"),
    _f(9, "NEW_999", outcome="FAIL", severity="LOW", title="A check from a newer catalogue", rec="Do the new thing."),
]

NARRATIVE = {
    "executive_summary": [{"text": "Your profile health score is 59 out of 100.", "finding_ids": ["F-001"]}],
    "overall_interpretation": {"text": "This reflects profile health, not search position.", "finding_ids": ["F-001"]},
    "strengths": [{"text": "Your hours are complete.", "finding_ids": ["F-005"]}],
    "top_priorities": [
        {"priority": 1, "title": "No unreviewed Google updates", "why_it_matters": "Google changed 1 detail on your profile",
         "recommended_action": "Review the changes Google made to your profile and accept or correct them.",
         "finding_ids": ["F-001"], "deterministic": True},
        {"priority": 2, "title": "Reply to your recent reviews", "why_it_matters": "Customers read replies.",
         "recommended_action": "Reply to the 8 recent reviews that have no reply.", "finding_ids": ["F-002"],
         "sendlo_can_assist": True},
    ],
    "thirty_day_plan": [{"week": 2, "action": "Reply to the recent reviews.", "finding_ids": ["F-002"]},
                        {"week": 1, "action": "Review the changes Google made to your profile and accept or correct them.",
                         "finding_ids": ["F-001"], "deterministic": True}],
}


def _render(audit=None, findings=None, narrative=None, source="AI") -> tuple[str, list[str]]:
    pdf = build_audit_pdf(ReportContent(audit=audit or _audit(), findings=FINDINGS if findings is None else findings,
                                        narrative=narrative, narrative_source=source if narrative is not None else None,
                                        generated_at=GEN))
    pages = [re.sub(r"\s+", " ", p.extract_text() or "") for p in PdfReader(io.BytesIO(pdf)).pages]
    return " ".join(pages), pages


# ---------------------------------------------------------------------------------------------- page 1
@pytest.mark.parametrize("score, band", [(91, "EXCELLENT"), (74, "GOOD"), (58, "NEEDS_ATTENTION"), (32, "POOR"),
                                         (38, "ACTION_REQUIRED")])
def test_page_one_shows_the_stored_score_with_the_approved_band_wording(score, band):
    _, pages = _render(_audit(result={"overall_score": score, "overall_band": band}))
    label, meaning = D.band(band)
    assert str(score) in pages[0] and "out of 100" in pages[0]
    assert label in pages[0] and meaning in pages[0] and BAND_MEANINGS[band] == meaning


def test_score_explanation_matches_the_scoring_rules_and_never_claims_a_position():
    text, _ = _render()
    flat = text
    assert "It's based on 9 checks." in flat  # the real number of checks in this audit
    assert "Important checks count for more, and a partly met check counts as half." in flat
    assert "Checks we couldn't do are left out — they never count as zero." in flat
    assert "Your score is not your position on Google Search or Maps." in flat
    assert "How much we could check: 91% · How sure we are: High" in flat


@pytest.mark.parametrize("gate, cap", [("HIGH", 70), ("CRITICAL", 40)])
def test_risk_cap_is_explained_with_the_capping_check(gate, cap):
    _, pages = _render(_audit(result={"risk_gate": gate}))
    assert "Caps your health score — fix first." in pages[0]
    assert f"Your score can't go above {cap} until this is fixed: “Have you reviewed the changes Google made to your profile?”" in pages[0]
    assert f"cap {cap}" in pages[0]


def test_result_breakdown_uses_the_approved_status_words_and_never_turns_missing_into_zero():
    _, pages = _render()
    for phrase in ("2 need fixing", "1 partly met", "70 look good", "2 couldn't check"):
        assert phrase in pages[0]
    text, _ = _render(_audit(result={"overall_score": None, "overall_band": "INSUFFICIENT_DATA", "finding_counts": {}}), findings=[])
    assert "Not enough data to score" in text and "We couldn't check enough of your profile to give it a score." in text
    assert "— needs fixing" in text and "out of 100" not in text.split("Fix these first")[0]


def test_fix_these_first_keeps_backend_order_and_labels_who_wrote_what():
    _, pages = _render(narrative=NARRATIVE)
    part = pages[0].split("Fix these first")[1].split("Area by area")[0]
    # 1. the backend-inserted (deterministic) risk card uses the approved copy; 2. the AI card keeps the AI text.
    assert part.index("Have you reviewed the changes Google made to your profile?") < part.index("Reply to your recent reviews")
    assert "Open your Google profile, check each change, then accept or correct it." in part
    assert "Reply to the 8 recent reviews that have no reply." in part and "From audit checks" in part
    assert "AI" in part and "Sendlo can help" in part and "Caps your health score" not in part  # gate NONE: no cap tag


def test_template_narrative_and_plan_use_the_approved_copy():
    text, _ = _render(narrative=NARRATIVE, source="TEMPLATE")
    plan = text.split("Your 30-day plan")[1]
    assert plan.index("Week 1") < plan.index("Week 2")
    assert "Open your Google profile, check each change, then accept or correct it." in plan
    assert "Reply to new reviews within a few days." in plan  # REV_007's approved next step
    assert "Summary built from the audit's checks (the AI analysis wasn't available)." in text


def test_area_map_has_every_area_with_checks_and_insufficient_data_is_never_zero():
    _, pages = _render()
    page = pages[0]
    for name in ("Account & listing", "Profile basics", "Reviews", "Photos", "Customer actions"):
        assert name in page
    assert "not scored" in page and "no data" in page
    assert "Customer actions 0" not in page
    for legend in ("Needs fixing", "Partly met", "Looks good", "Couldn't check", "Doesn't apply", "For information"):
        assert legend in page


def test_working_well_lists_fully_met_areas_and_marks_ai_strengths():
    text, _ = _render(narrative=NARRATIVE)
    well = text.split("Already working well")[1]
    assert "70 checks look good — including every check in Photos" in well and "Your hours are complete." in well


# ------------------------------------------------------------------------------------- improvements
def test_improvements_show_the_top_three_then_everything_else_by_area():
    text, _ = _render(narrative=NARRATIVE)
    imp = text.split("What to improve (5)")[1].split("Every check, area by area")[0]
    assert "2 need fixing and 1 partly met." in imp  # the STORED finding_counts, never recounted
    assert "WHAT WE FOUND" in imp and "3 of 11 recent reviews have a reply (27%)" in imp
    assert "Customers read replies." in imp  # the AI's reason, labelled AI on its card
    rest = imp.split("Everything else, by area (3)")[1]
    assert rest.index("Photos") < rest.index("Profile basics")  # areas in the audit's order of importance
    assert "Medium priority" in rest and "Low priority" in rest
    assert "What you can do next: Upload photos of your business, team and work." in rest
    assert "(see “Have you uploaded your own photos?”, PHO_001)" in rest  # reference kept, made readable


def test_unknown_check_ids_fall_back_to_the_stored_text():
    text, _ = _render()
    assert "A check from a newer catalogue" in text and "Do the new thing." in text


def test_expired_evidence_says_so_instead_of_inventing_findings():
    text, _ = _render(_audit(evidence_available=False, business=None),
                      findings=[{**f, "evidence": None} for f in FINDINGS])
    assert "Business name not available" in text
    assert "The details behind this finding are no longer available. We keep them for a limited time." in text


# ----------------------------------------------------------------------------------- complete audit
def test_complete_audit_lists_every_check_with_its_exact_status():
    text, _ = _render()
    full = text.split("Every check, area by area")[1]
    assert "All 9 checks with their result." in full
    expected = {"Have you reviewed the changes Google made to your profile?": "Needs fixing",
                "Does your description use enough of the space Google allows?": "Partly met",
                "Do you list the areas you serve?": "Doesn't apply to you",
                "How your ratings spread across 1 to 5 stars": "For your information"}
    for title, status in expected.items():
        assert f"{title} · {status}" in full
    assert "Is your business name set?" in full and "Is your business name set? ·" not in full  # met: no flag
    assert "This area isn't scored. A serious problem here caps your overall score until it's fixed." in full
    assert "No score yet — this is not a zero." in full  # Customer actions: only couldn't-check results
    assert "previous 28 days · We couldn't check this" not in full  # ...where the note already says so


def test_partial_audit_lists_unavailable_sources_with_reasons():
    audit = _audit(status="PARTIAL", result={"source_status": {
        "PROFILE": {"state": "OK"}, "PERFORMANCE": {"state": "UNAVAILABLE", "reason": "performance_api_not_enabled"},
        "REVIEWS": {"state": "TRUNCATED", "reason": "page_cap_reached"}}})
    text, pages = _render(audit)
    assert "Status: Finished — some data wasn't available" in pages[0]
    assert "Some Google data wasn't available" in text
    assert "Not available — Google hasn't switched on customer-action data for Sendlo yet." in text
    assert "Partly read — We read only the most recent ones." in text
    assert "What we checked" in text and "Your Google profile Read in full" in text


def test_disclaimer_is_printed_word_for_word_and_no_ranking_language_appears():
    text, _ = _render(narrative=NARRATIVE)
    assert DISCLAIMER in text
    assert not re.search(r"competitor|outrank|ranked|#1|first page|top of google", text, re.IGNORECASE)


def test_dates_are_utc_and_labelled():
    text, pages = _render()
    assert "Audit completed: 10 Oct 2026, 10:00 UTC" in pages[0]
    assert "Report generated 11 Oct 2026, 12:00 UTC" in text and "All times are UTC." in text
