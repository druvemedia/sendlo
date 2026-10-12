"""GMB-AUDIT-4 final fixes: PDF text (bundled Noto fonts + HarfBuzz shaping) and UTC timestamps.

Pure rendering tests — no database, Google or AI. What is guaranteed and asserted here:
  * Latin (incl. accents / Latin Extended), Greek and Cyrillic render with Noto Sans and extract exactly, with no
    "ﬁ"-style ligatures (Latin is deliberately not shaped);
  * Devanagari renders with Noto Sans Devanagari and is SHAPED (conjunct/reph glyphs are used); words without
    conjuncts or contextual vowel forms extract exactly. Shaped clusters may not round-trip through text
    extraction — a documented limitation (docs/GMB_AUDIT_ARCHITECTURE.md), so it is not asserted;
  * characters neither font covers become U+FFFD and the report says how many — never a silent "?";
  * mixed-script words never break rendering; long content wraps and breaks across pages;
  * every time is UTC and labelled "UTC", whatever the server's local time zone.
"""

from __future__ import annotations

import io
import os
import random
import time
from datetime import datetime, timedelta, timezone

import pytest
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics

from app.services.audit import pdf_report as P
from app.services.audit.report import ReportContent


def _audit(**over) -> dict:
    a = {"status": "COMPLETED", "completed_at": "2026-10-11T11:45:00+00:00", "business": {"name": "Acme"},
         "result": {"overall_score": 70, "overall_band": "GOOD", "domain_scores": {}, "source_status": {}},
         "evidence_available": True, "disclaimer": "Disclaimer text."}
    a.update(over)
    return a


def _finding(title: str, recommendation: str = "Fix it.", detail: str | None = None) -> dict:
    return {"title": title, "outcome": "FAIL", "severity": "MEDIUM", "impact_area": "PROFILE",
            "recommendation": recommendation, "evidence": {"detail": detail} if detail else {}}


def _render(audit: dict | None = None, findings: list[dict] | None = None, **kw) -> tuple[str, int, bytes]:
    pdf = P.build_audit_pdf(ReportContent(audit=audit or _audit(), findings=findings or [],
                                          generated_at=kw.pop("generated_at", datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)),
                                          **kw))
    reader = PdfReader(io.BytesIO(pdf))
    return "\n".join(p.extract_text() or "" for p in reader.pages), len(reader.pages), pdf


# ------------------------------------------------------------------------------------------------ fonts
def test_bundled_fonts_and_shaping_are_active():
    assert P.shaping_available(), "uharfbuzz must be installed: Devanagari is drawn incorrectly without shaping"
    for name in (P.BASE_FONT, P.BASE_BOLD, P.DEVA_FONT, P.DEVA_BOLD, P.DEVA_PLAIN, P.DEVA_PLAIN_BOLD):
        assert os.path.dirname(pdfmetrics.getFont(name).face.filename) == P._FONT_DIR
    # The unshaped Devanagari copies must not be aliased to the shaped faces by reportlab's registry.
    assert pdfmetrics.getFont(P.DEVA_PLAIN) is not pdfmetrics.getFont(P.DEVA_FONT)
    for f in ("OFL-NotoSans.txt", "OFL-NotoSansDevanagari.txt", "README.md"):
        assert os.path.exists(os.path.join(P._FONT_DIR, f))


def test_latin_accents_greek_cyrillic_extract_exactly_without_ligatures():
    samples = ["Café Ünïcödé — Łódź, Ærøskøbing & Zoë’s “Bistro”", "Ωmega Студия красоты", "Profile office efficiency"]
    text, _, _ = _render(_audit(business={"name": samples[0]}), [_finding(s, detail=s) for s in samples[1:]])
    flat = " ".join(text.split())  # UX-2: the name is now a large title and may wrap; characters must still be exact
    for s in samples:
        assert s in flat
    assert "ﬁ" not in text and "ﬃ" not in text and "�" not in text and "?" not in text


def test_hindi_business_name_and_findings_render_shaped_with_the_devanagari_face():
    name = "श्री गणेश मिष्ठान्न भंडार"
    text, _, pdf = _render(_audit(business={"name": name, "primary_category": "मिठाई की दुकान", "locality": "पुणे"}),
                           [_finding("क्षत्रिय सेवा", "सुझाव: समय पर जवाब दें", detail="ग्राहक समीक्षा")])
    assert b"NotoSansDevanagari-Regular" in pdf and b"NotoSansDevanagari-Bold" in pdf  # body + bold heading
    # Shaping happened: conjunct / reph glyphs (no cmap entry) were mapped by reportlab's HarfBuzz path.
    assert any(cp >= 0xE000 for cp in pdfmetrics.getFont(P.DEVA_FONT).face.charToGlyph)
    # Words without conjuncts or contextual vowel forms round-trip exactly through text extraction.
    for word in ("गणेश", "भंडार", "पुणे", "सेवा", "सुझाव", "समय"):
        assert word in text
    assert "�" not in text and "can't display" not in text


def test_mixed_script_and_punctuation_in_one_line():
    line = "(मुंबई) स्पा-Salon, Salon-स्पा & मुंबईSalon — “Best” ₹500!"
    text, _, _ = _render(_audit(business={"name": line}), [_finding(line, recommendation=line)])
    for latin in ("-Salon,", "Salon-", "Salon —", "“Best” ₹500!"):
        assert latin in text
    assert "�" not in text


def test_markup_puts_devanagari_runs_in_the_right_face():
    t = P._Text()
    assert t("Acme") == "Acme"
    assert t("सेवा Salon") == f'<font name="{P.DEVA_FONT}">सेवा </font>Salon'
    assert t("सेवा", bold=True) == f'<font name="{P.DEVA_BOLD}">सेवा</font>'
    # Punctuation joins the script of the next letter in the same word, so "(सेवा" shapes as one word.
    assert t("(सेवा)") == f'<font name="{P.DEVA_FONT}">(सेवा)</font>'
    # A word joining both scripts uses the unshaped Devanagari face (legible, never a rendering failure).
    assert t("स्पा-Salon") == f'<font name="{P.DEVA_PLAIN}">स्पा</font>-Salon'
    assert t("<b>&") == "&lt;b&gt;&amp;"  # still escaped for Paragraph markup
    assert t.replaced == 0


def test_unsupported_scripts_are_replaced_visibly_and_counted_never_as_question_marks():
    text, _, _ = _render(_audit(business={"name": "日本語 Café 🙂"}))
    assert "Café" in text and "日本語" not in text and "??" not in text
    assert text.count("�") >= 4  # 3 CJK + 1 emoji (+ the one in the explanatory note)
    flat = text.replace("\n", " ")
    assert "4 characters in this report are in a script this PDF can't display yet" in flat
    assert "The original text is unchanged in Sendlo." in flat


def test_mixed_script_fuzz_never_breaks_rendering():
    pool = (list("कखगघचजटडणतदनपबमयरलवशषसह") + list("ािीुूृेैोौंःँ़्") + list("abcxyzÉéñŁ-–—()[]:;,.!?“”'\"&<>₹0123456789 ")
            + ["‌", "‍", "।", "日", "🙂", "\n"])
    rnd = random.Random(20261011)

    def s() -> str:
        return "".join(rnd.choice(pool) for _ in range(rnd.randint(1, 50)))

    for _ in range(3):
        audit = _audit(business={"name": s(), "primary_category": s(), "locality": s()}, disclaimer=s())
        narrative = {"executive_summary": [{"text": s()}], "overall_interpretation": {"text": s()},
                     "top_priorities": [{"priority": 1, "title": s(), "why_it_matters": s(), "recommended_action": s()}],
                     "thirty_day_plan": [{"week": 1, "action": s()}]}
        _, _, pdf = _render(audit, [_finding(s(), s(), s()) for _ in range(40)], narrative=narrative, narrative_source="AI")
        assert pdf.startswith(b"%PDF")


def test_long_hindi_and_english_text_wraps_and_breaks_across_pages():
    hindi = "यह एक लंबी सिफारिश है जो कई पंक्तियों में लपेटी जानी चाहिए ताकि पृष्ठ विराम की जाँच हो सके। " * 8
    english = "A long English recommendation that must wrap across several lines and pages. " * 8
    unbroken = "क" * 400 + "x" * 400  # no spaces at all: must still wrap inside the page
    findings = [_finding(f"समस्या {i} — Issue {i}", hindi + english, detail=unbroken if i == 0 else None) for i in range(60)]
    text, pages, _ = _render(findings=findings)
    # UX-2 layout: every issue is listed under "What to improve" with its full next step, and again in the
    # complete audit — so the long text must wrap and the report must break across several pages.
    assert pages >= 5
    assert "What to improve (60)" in text and "Issue 59" in text and f"Page {pages}" in text
    assert text.count("A long English recommendation that must wrap") >= 60


# ------------------------------------------------------------------------------------------- timestamps
@pytest.mark.parametrize("value, expected", [
    ("2026-10-11T11:45:00+00:00", "11 Oct 2026, 11:45 UTC"),
    ("2026-10-11T17:15:00+05:30", "11 Oct 2026, 11:45 UTC"),     # aware non-UTC: converted, not relabelled
    ("2026-10-11T01:15:00-04:00", "11 Oct 2026, 05:15 UTC"),
    ("2026-10-01T03:04:00", "1 Oct 2026, 03:04 UTC"),             # naive: stored timestamptz values are UTC
    (datetime(2026, 10, 11, 11, 45, tzinfo=timezone(timedelta(hours=-7))), "11 Oct 2026, 18:45 UTC"),
    (None, "Not available"), ("", "Not available"), ("not a date", "Not available"),
])
def test_fmt_utc(value, expected):
    assert P.fmt_utc(value) == expected


def test_pdf_labels_every_time_as_utc_regardless_of_server_time_zone(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        text, _, _ = _render(_audit(completed_at="2026-10-11T17:15:00+05:30"),
                             generated_at=datetime(2026, 10, 11, 18, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))))
    finally:
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
    flat = text.replace("\n", " ")
    assert "Audit completed: 11 Oct 2026, 11:45 UTC" in flat
    assert "Report generated 11 Oct 2026, 12:30 UTC" in flat and "All times are UTC." in flat


def test_pdf_with_a_missing_completion_time_says_not_available():
    text, _, _ = _render(_audit(completed_at=None))
    assert "Audit completed: Not available" in text.replace("\n", " ")


def test_concurrent_builds_are_independent():
    """The API renders in a thread pool; shaping mutates shared font state, so builds are serialised."""
    from concurrent.futures import ThreadPoolExecutor

    def one(i: int) -> str:
        text, _, _ = _render(_audit(business={"name": f"क्षत्रिय सेवा {i}"}),
                             [_finding(f"शर्मा सेवा {i}", "ग्राहक समय") for _ in range(15)])
        return text

    with ThreadPoolExecutor(8) as pool:
        texts = list(pool.map(one, range(24)))
    assert all(f"सेवा {i}" in t for i, t in enumerate(texts))
