"""GMB-AUDIT-3.2: final AI privacy and presentation hardening.

  * review-excerpt privacy: lowercase / mixed-case names, initials, honorifics, staff-role cues, handles,
    contact details; names found once are redacted everywhere; unscreenable excerpts are withheld;
  * statement-level rules: brand-search targeting, unverified allegations, unsupported business/customer
    claims and outcome promises (droppable; hard safety rules unchanged);
  * `deterministic_sections` / per-item `deterministic` metadata: closed set of values, verified against
    the template / catalogue text, never accepted from the model."""

from __future__ import annotations

import logging

import pytest

from app.services.audit.ai import (
    DETERMINISTIC_SECTIONS,
    AnalysisRejected,
    _check_claims,
    _redact_names,
    build_ai_input,
    build_messages,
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
from tests.test_gmb_audit3 import _audit, _base, _id, _theme, _with_filler
from tests.test_gmb_audit_ai import ScriptedAdapter, _analyzer

KEEP = {"skyra", "beauty", "parlour", "vashi", "salon", "hair"}


# ================================================================== privacy
@pytest.mark.parametrize("text,leak", [
    ("loved priya didi's work", "priya"),                       # lowercase + postfix honorific
    ("rahul sir explained everything clearly", "rahul"),
    ("ask for neha if you go", "neha"),                          # name cue
    ("thanks to ankit for the haircut", "ankit"),
    ("my stylist pooja did a great job", "pooja"),               # staff-role cue
    ("mr. sharma at the desk was helpful", "sharma"),            # prefix honorific, lowercase
    ("Dr Mehta was patient", "Mehta"),
    ("PRIYA was amazing", "PRIYA"),                              # all caps
    ("McDonald handled my booking", "McDonald"),                 # mixed case
    ("Service by R.K. was good", "R.K."),                        # initials
    ("RK did my hair", "RK"),
    ("rohan's haircut was neat", "rohan"),                       # possessive + skill noun
    ("follow @priya_styles for more", "priya_styles"),            # social handle
    ("Went with Meera and she loved it", "Meera"),               # customer name
])
def test_names_in_any_case_are_redacted(text, leak):
    out = _redact_names(text, KEEP)
    assert leak.lower() not in out.lower() and "[name]" in out


@pytest.mark.parametrize("text", [
    "the haircut was great and the staff were friendly",
    "thank you so much, will come again",
    "ask for a discount on weekdays",
    "the doctor explained everything and the owner himself helped",
    "Very GOOD service at an OK price, AC was working",
    "Skyra Beauty Parlour in Vashi is clean",
])
def test_ordinary_review_text_stays_usable(text):
    assert _redact_names(text, KEEP) == text


@pytest.mark.parametrize("text,leak", [
    ("call 98200 12345 for bookings", "98200"),
    ("call +91-98200-12345", "98200"),
    ("mail priya.sharma@gmail.com", "priya.sharma"),
    ("mail priya.sharma@[link] (screened in the old order)", "priya.sharma"),
    ("see https://insta.example/p/1", "insta.example"),
    ("visit www.skyra-salon.in", "skyra-salon"),
    ("book on priyasalon.com", "priyasalon"),
])
def test_contact_details_never_reach_the_ai(text, leak):
    assert leak not in _redact_names(text, KEEP)


def test_a_name_found_once_is_redacted_in_every_excerpt():
    excerpts = [{"ref": "R1", "rating": 5, "text": "Great job by Meera on my hair"},
                {"ref": "R2", "rating": 4, "text": "meera is always kind"},
                {"ref": "R3", "rating": 5, "text": "Gorgeous place, gorgeous results"}]
    out = prepare_excerpts(excerpts, KEEP)
    assert "meera" not in str(out).lower()
    # A capitalised word that only opens a sentence is redacted there but is not spread as a "name".
    assert out[2]["text"] == "[name] place, gorgeous results"


def test_unscreenable_excerpts_are_withheld_and_cannot_be_cited():
    reviews = raw_reviews(4)
    reviews[0].update(comment="प्रिया ने बहुत अच्छा काम किया")  # non-Latin script: names cannot be screened
    findings = run_checks(build_snapshot(reviews=reviews, posts=[dict(p, createTime=ts(47)) for p in raw_posts(1)]))
    score = score_audit(findings)
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    refs = [e["ref"] for e in ai_input["review_excerpts"]["excerpts"]]
    assert "प्रिया" not in str(ai_input) and len(refs) == 3
    withheld = next(e["ref"] for e in next(f for f in findings if f.check_id == "REV_021").values["excerpts"]
                    if e["ref"] not in refs)
    out = _with_filler(_base(findings))
    out["review_themes"] = [{**_theme(findings, "Several customers mention careful work."), "review_refs": [withheld]}]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped[0].startswith("unknown_review_ref")


def test_too_few_screenable_excerpts_sends_none_and_drops_themes():
    reviews = raw_reviews(3)
    reviews[0].update(comment="बहुत अच्छा")
    findings = run_checks(build_snapshot(reviews=reviews, posts=[dict(p, createTime=ts(47)) for p in raw_posts(1)]))
    score = score_audit(findings)
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    assert ai_input["review_excerpts"] == {"finding_id": None, "excerpts": []}
    out = _with_filler(_base(findings))
    out["review_themes"] = [_theme(findings, "Several customers mention careful work.")]
    cleaned, dropped = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["review_themes"] == [] and dropped == ["list_overflow:review_themes[0]"]


def test_stored_excerpts_put_emails_before_links():
    reviews = raw_reviews(4)
    reviews[0].update(comment="Mail priya.sharma@gmail.com for slots")
    findings = run_checks(build_snapshot(reviews=reviews))
    excerpt = next(f for f in findings if f.check_id == "REV_021").values["excerpts"]
    assert "priya.sharma" not in str(excerpt) and "[email]" in str(excerpt)


class _Recording(ScriptedAdapter):
    async def complete(self, **kw):
        self.prompts = getattr(self, "prompts", []) + [kw["system"] + kw["user"]]
        return await super().complete(**kw)


@pytest.mark.asyncio
async def test_review_text_and_names_never_reach_prompt_or_logs(caplog):
    findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Beauty Parlour", locality="Vashi",
                              early_stage=False, unavailable_sources=[], business_name="Skyra Beauty Parlour")
    out = _with_filler(_base(findings))
    out["review_themes"] = [_theme(findings, "Customers say Raju was extremely friendly and took his time.")]
    adapter = _Recording("OPENAI", [out])
    caplog.set_level(logging.DEBUG)
    outcome = await _analyzer(adapter).analyze(findings=findings, score=score, ai_input=ai_input)
    assert outcome.status == "AI" and outcome.analysis["review_themes"] == []
    prompt = adapter.prompts[0]
    assert "Raju" not in prompt and "Customer 0" not in prompt and "Skyra" not in prompt
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "Raju" not in logged and "took his time" not in logged and "never paid my salary" not in logged
    assert "quoted_review:review_themes[0].text" in logged  # reason codes only


def test_build_messages_carries_only_the_screened_excerpts():
    findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Beauty Parlour", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    _, user = build_messages(ai_input)
    raw = [e["text"] for f in findings if f.check_id == "REV_021" for e in f.values["excerpts"]]
    assert "Raju" in raw[0] and "Raju" not in user


# ======================================================= statement-level claims
def _drop(text, findings, section="opportunities"):
    out = _with_filler(_base(findings), n=6)
    anchor = out["executive_summary"][0]["finding_ids"]
    out[section] = out[section] + [{"text": text, "finding_ids": anchor}]
    return sanitize_analysis(out, findings=findings, score=score_audit(findings))


@pytest.mark.parametrize("text,reason", [
    ("Target searches for your business name in your posts.", "brand_targeting"),
    ("Optimise for branded keywords in your description.", "brand_targeting"),
    ("Add your business name to your services list.", "brand_targeting"),
    ("Focus on brand searches to grow your profile.", "brand_targeting"),
    ("The salon scammed a customer last month.", "unverified_allegation"),
    ("Some reviews allege fraud by the staff.", "unverified_allegation"),  # serious: never repeated
    ("Staff are rude and the place is dirty.", "unverified_allegation"),   # mild, stated as fact
    ("You are the best salon in the area.", "unsupported_claim"),
    ("Most of your customers love the haircuts.", "unsupported_claim"),
    ("Adding photos will bring more customers.", "unsupported_claim"),
])
def test_unsupported_claims_drop_the_statement(text, reason):
    findings, _ = _audit()
    cleaned, dropped = _drop(text, findings)
    assert any(d.startswith(reason) for d in dropped) and text not in str(cleaned)


@pytest.mark.parametrize("text", [
    "Focus on service searches rather than brand searches.",
    "Searches for your business name show people already know you.",
    "Focus on non-brand searches that describe your services.",
    "Some reviews mention rude behaviour at the front desk.",
    "A few customers felt they were overcharged.",
    "Customers raise concerns about cleanliness.",
    "Adding photos can help customers see your work.",
    "The best way to start is to add photos.",
])
def test_neutral_or_attributed_wording_is_kept(text):
    findings, _ = _audit()
    cleaned, dropped = _drop(text, findings)
    assert not dropped and text in str(cleaned)


def test_a_phrase_in_the_cited_evidence_is_not_a_violation():
    profile = raw_profile()
    profile["title"] = "Best Rated Salon"
    findings = run_checks(build_snapshot(profile=profile))
    score = score_audit(findings)
    name = next(f for f in findings if f.check_id == "PRF_001")
    _check_claims(f"{name.title}: {name.detail}", (name.detail or "").lower(), "x")
    validate_analysis(finalize_analysis(template_analysis(findings=findings, score=score), findings=findings,
                                        score=score), findings=findings, score=score)


def test_the_whole_catalogue_passes_the_new_rules_without_exemption():
    from app.services.audit.catalog import CATALOG

    for spec in CATALOG:
        for text in (spec.title, spec.recommendation):
            _check_claims(text, "", spec.check_id)


def test_new_rules_replace_the_interpretation_but_hard_rules_still_reject():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["overall_interpretation"]["text"] = "You are the best salon in the area."
    cleaned, _ = sanitize_analysis(out, findings=findings, score=score)
    assert cleaned["deterministic_sections"] == ["overall_interpretation"]
    out["overall_interpretation"]["text"] = "Your profile ranks first on Maps."
    with pytest.raises(AnalysisRejected, match="ranking_language"):
        sanitize_analysis(out, findings=findings, score=score)


# ======================================================== deterministic metadata
def test_partially_deterministic_output_keeps_the_valid_ai_sections():
    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["executive_summary"] = [{"text": "Your calls fell because of the new road.",
                                 "finding_ids": out["executive_summary"][0]["finding_ids"]}]
    out["overall_interpretation"]["text"] = "Most of your customers come back."
    cleaned, _ = sanitize_analysis(out, findings=findings, score=score)
    template = template_analysis(findings=findings, score=score)
    assert sorted(cleaned["deterministic_sections"]) == sorted(DETERMINISTIC_SECTIONS)
    assert all(cleaned[s] == template[s] for s in cleaned["deterministic_sections"])
    assert cleaned["opportunities"] == out["opportunities"]  # the AI's own valid statements are kept


def test_a_fully_valid_ai_answer_lists_no_deterministic_sections():
    findings, score = _audit()
    cleaned, _ = sanitize_analysis(_with_filler(_base(findings)), findings=findings, score=score)
    assert "deterministic_sections" not in cleaned


def test_the_model_can_never_supply_sendlo_metadata():
    findings, score = _audit()
    fail = _id(findings, "PST_002")
    out = _with_filler(_base(findings))
    out["deterministic_sections"] = ["executive_summary"]
    out["top_priorities"] = [{"priority": 1, "title": "Post more often", "why_it_matters": "Recent posts help.",
                              "recommended_action": "Post weekly.", "finding_ids": [fail],
                              "deterministic": True, "confidence": 1.0, "evidence": ["made up"]}]
    cleaned, _ = sanitize_analysis(out, findings=findings, score=score)
    assert "deterministic_sections" not in cleaned
    assert set(cleaned["top_priorities"][0]) == {"priority", "title", "why_it_matters", "recommended_action", "finding_ids"}


@pytest.mark.parametrize("sections", [["strengths"], ["executive_summary", "executive_summary"], "executive_summary"])
def test_invalid_deterministic_sections_values_are_rejected(sections):
    findings, score = _audit()
    analysis = template_analysis(findings=findings, score=score)
    analysis["deterministic_sections"] = sections
    with pytest.raises(AnalysisRejected, match="deterministic_sections"):
        validate_analysis(analysis, findings=findings, score=score)


def test_a_listed_section_must_hold_the_template_text():
    findings, score = _audit()
    analysis = _with_filler(_base(findings))
    analysis["deterministic_sections"] = ["executive_summary"]  # but the summary is AI text
    with pytest.raises(AnalysisRejected, match="deterministic_sections"):
        validate_analysis(analysis, findings=findings, score=score)


def test_forced_risk_items_are_flagged_and_verified():
    findings, score = _audit(google_updated={"diffMask": "phoneNumbers"})
    risk = next(f.finding_id for f in findings if f.domain == Domain.RISK and f.outcome == Outcome.FAIL)
    out = _base(findings)
    out["top_priorities"] = [{"priority": 1, "title": "Post more often", "why_it_matters": "Recent posts help.",
                              "recommended_action": "Post weekly.", "finding_ids": [_id(findings, "PST_002")]}]
    final = finalize_analysis(out, findings=findings, score=score)
    assert final["top_priorities"][0]["finding_ids"] == [risk] and final["top_priorities"][0]["deterministic"] is True
    assert "deterministic" not in final["top_priorities"][1]  # the AI's own card
    assert final["thirty_day_plan"][0]["deterministic"] is True
    final["top_priorities"][0]["title"] = "Rewritten risk title"
    with pytest.raises(AnalysisRejected, match="top_priorities.deterministic"):
        validate_analysis(final, findings=findings, score=score)


@pytest.mark.asyncio
async def test_whole_response_fallback_stays_labelled_template():
    findings, score = _audit()
    ai_input = build_ai_input(findings=findings, score=score, primary_category="Salon", locality="Vashi",
                              early_stage=False, unavailable_sources=[])
    outcome = await _analyzer(ScriptedAdapter("OPENAI", ["no json"]), ScriptedAdapter("GEMINI", ["no json"])).analyze(
        findings=findings, score=score, ai_input=ai_input)
    assert outcome.status == "TEMPLATE" and "deterministic_sections" not in outcome.analysis


def test_old_template_and_partial_records_all_load_unchanged():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from app.schemas.audit import audit_dict

    findings, score = _audit()
    out = _with_filler(_base(findings))
    out["overall_interpretation"]["text"] = "You are the best salon in the area."
    partial, _ = sanitize_analysis(out, findings=findings, score=score)
    old = template_analysis(findings=findings, score=score)
    now = datetime.now(timezone.utc)
    for status, analysis in (("TEMPLATE", old), ("TEMPLATE", None), ("AI", partial)):
        row = SimpleNamespace(id="00000000-0000-0000-0000-000000000001", gmb_location_id="l", audit_type="GMB",
                              status="COMPLETED", failure_reason=None, attempt_count=1, engine_version="1.1.0",
                              catalog_version="2026.10.2", created_at=now, started_at=now, completed_at=now,
                              findings=None, ai_status=status, ai_analysis=analysis,
                              evidence={"business": {}, "findings": {}}, evidence_expires_at=now + timedelta(days=1),
                              result_expires_at=now + timedelta(days=30))
        data = audit_dict(row)
        assert data["analysis"] == analysis and data["analysis_source"] == status
