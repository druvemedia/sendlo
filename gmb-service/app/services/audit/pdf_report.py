"""GMB-AUDIT-4: render a stored audit report as a PDF (reportlab + bundled Noto fonts — no network, no
external services). Input is a `ReportContent` built from the stored row (see `report.py`).

Text: Noto Sans (Latin, Greek, Cyrillic) and Noto Sans Devanagari (Hindi, Marathi, Nepali, ...), bundled in
`fonts/` (SIL OFL 1.1, see `fonts/README.md`), shaped with HarfBuzz (`uharfbuzz`) so Devanagari vowel signs
and conjuncts are drawn correctly. A character neither font covers is drawn as U+FFFD and the report says
how many were replaced — never silently dropped. All times are shown in UTC and labelled as such.

Presentation rules (mirror the in-app report):
  * a missing number is "Insufficient data" / "Not available" — never 0;
  * partly collected or unavailable sources are listed with their reason;
  * coverage = share of checks that could be evaluated, NOT share of Google data read;
  * Performance trends are observations and are not part of the score;
  * the report is a profile-health assessment, never a ranking;
  * no internal ids, tokens or raw Google identifiers are printed.
"""

from __future__ import annotations

import io
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.services.audit.report import ReportContent

_FONT_DIR = os.path.join(os.path.dirname(__file__), "fonts")
BASE_FONT, BASE_BOLD = "SendloSans", "SendloSans-Bold"
DEVA_FONT, DEVA_BOLD = "SendloDeva", "SendloDeva-Bold"
# Unshaped Devanagari faces for a word that joins Devanagari and Latin letters with no space (e.g. "स्पा-Salon"):
# reportlab shapes a whole word with its first font, which cannot draw the other script.
DEVA_PLAIN, DEVA_PLAIN_BOLD = "SendloDevaPlain", "SendloDevaPlain-Bold"
REPLACEMENT = "\ufffd"
_DEVANAGARI = ((0x0900, 0x097F), (0xA8E0, 0xA8FF), (0x1CD0, 0x1CFF))
_FONTS_READY = False
# reportlab's HarfBuzz path adds glyph mappings to the shared font objects while it builds, so builds (run in a
# thread pool by the API) are serialised. A report takes ~0.01-0.4 s, and downloads are rate limited.
_LOCK = threading.RLock()
_BASE_GLYPHS: frozenset[int] = frozenset()
_DEVA_GLYPHS: frozenset[int] = frozenset()


class _UnshapedTTFont(TTFont):
    """Latin face: paragraphs are still marked shapable (reportlab decides shaping per paragraph from its base
    font), but each Latin word is left unshaped — reportlab skips shaping when `hbFont` raises AttributeError.
    So Latin text has no "ﬁ" ligatures or kerning offsets and copies/searches exactly as written, while
    Devanagari words (Devanagari face) are shaped."""

    def hbFont(self, fontSize=10):
        raise AttributeError("Latin text is not shaped")


def _register_fonts() -> None:
    with _LOCK:
        _register_fonts_locked()


def _register_fonts_locked() -> None:
    global _FONTS_READY, _BASE_GLYPHS, _DEVA_GLYPHS
    if _FONTS_READY:
        return
    for name, file, cls in ((BASE_FONT, "NotoSans-Regular.ttf", _UnshapedTTFont),
                            (BASE_BOLD, "NotoSans-Bold.ttf", _UnshapedTTFont),
                            (DEVA_FONT, "NotoSansDevanagari-Regular.ttf", TTFont),
                            (DEVA_BOLD, "NotoSansDevanagari-Bold.ttf", TTFont),
                            (DEVA_PLAIN, "NotoSansDevanagari-Regular.ttf", _UnshapedTTFont),
                            (DEVA_PLAIN_BOLD, "NotoSansDevanagari-Bold.ttf", _UnshapedTTFont)):
        font = cls(name, os.path.join(_FONT_DIR, file))
        # registerFont aliases a font whose face name it has already seen to the first one registered; the
        # unshaped Devanagari copies must stay distinct objects.
        if cls is _UnshapedTTFont and name.startswith(DEVA_PLAIN):
            font.face.name += b"-Plain"
        pdfmetrics.registerFont(font)
    # No italic face is bundled (size); <i> falls back to the upright face.
    pdfmetrics.registerFontFamily(BASE_FONT, normal=BASE_FONT, bold=BASE_BOLD, italic=BASE_FONT, boldItalic=BASE_BOLD)
    pdfmetrics.registerFontFamily(DEVA_FONT, normal=DEVA_FONT, bold=DEVA_BOLD, italic=DEVA_FONT, boldItalic=DEVA_BOLD)
    _BASE_GLYPHS = frozenset(pdfmetrics.getFont(BASE_FONT).face.charToGlyph)
    _DEVA_GLYPHS = frozenset(pdfmetrics.getFont(DEVA_FONT).face.charToGlyph)
    _FONTS_READY = True


def shaping_available() -> bool:
    """True when HarfBuzz shaping is active (required to draw Devanagari correctly)."""
    _register_fonts()
    return bool(pdfmetrics.getFont(DEVA_FONT).shapable)


def _is_devanagari(cp: int) -> bool:
    return any(lo <= cp <= hi for lo, hi in _DEVANAGARI)


@dataclass
class _Text:
    """Escapes text for Paragraph markup and puts each Devanagari run in the Devanagari face. Characters
    neither bundled font can draw become U+FFFD and are counted, so the report can say so. `bold=True` for text
    set in a bold style or inside <b> (a <font> run does not inherit bold from the surrounding markup)."""

    replaced: int = 0

    def __call__(self, text, bold: bool = False) -> str:
        chars = list("" if text is None else str(text))
        script: list[bool | None] = []  # True = Devanagari face, False = Latin face, None = either (shared)
        for i, ch in enumerate(chars):
            cp = ord(ch)
            if ch.isspace() or (cp in _BASE_GLYPHS and cp in _DEVA_GLYPHS):
                script.append(None)  # spaces, punctuation, digits, ₹, ZWJ/ZWNJ: decided by context below
            elif cp in _DEVA_GLYPHS and (_is_devanagari(cp) or cp not in _BASE_GLYPHS):
                script.append(True)
            elif cp in _BASE_GLYPHS:
                script.append(False)
            else:
                self.replaced += 1
                chars[i] = REPLACEMENT
                script.append(False)
        # A shared character takes the script of the next letter in the same word (so "(स्पा" shapes as one
        # Devanagari word), else the previous one, else Latin.
        nxt: bool | None = None
        for i in range(len(chars) - 1, -1, -1):
            if chars[i].isspace():
                nxt = None
            elif script[i] is None:
                script[i] = nxt
            else:
                nxt = script[i]
        # A word mixing both scripts draws its Devanagari unshaped (still legible, conjuncts not joined).
        mixed = [False] * len(chars)
        start = 0
        for end in [i for i, ch in enumerate(chars) if ch.isspace()] + [len(chars)]:
            if {True, False} <= set(script[start:end]):
                mixed[start:end] = [True] * (end - start)
            start = end + 1
        runs: list[list] = []  # [face or None (Latin), chars]
        for ch, deva, plain in zip(chars, script, mixed, strict=True):
            if deva is None:
                face = runs[-1][0] if runs else None
            elif deva:
                face = (DEVA_PLAIN_BOLD if bold else DEVA_PLAIN) if plain else (DEVA_BOLD if bold else DEVA_FONT)
            else:
                face = None
            if runs and runs[-1][0] == face:
                runs[-1][1].append(ch)
            else:
                runs.append([face, [ch]])
        return "".join(f'<font name="{face}">{escape("".join(cs))}</font>' if face else escape("".join(cs))
                       for face, cs in runs)


BAND_LABELS = {"EXCELLENT": "Excellent", "GOOD": "Good", "NEEDS_ATTENTION": "Needs attention", "POOR": "Poor",
               "ACTION_REQUIRED": "Action required", "INSUFFICIENT_DATA": "Insufficient data"}
SOURCE_LABELS = {"PROFILE": "Business profile", "CATEGORIES": "Categories", "GOOGLE_UPDATED": "Google-suggested changes",
                 "ATTRIBUTES": "Attributes", "REVIEWS": "Reviews", "LOCAL_POSTS": "Posts", "MEDIA": "Photos",
                 "PERFORMANCE": "Performance", "VERIFICATION": "Verification", "ACTION_LINKS": "Booking & action links",
                 "SENDLO_CONFIG": "Sendlo settings"}
STATE_LABELS = {"OK": "Collected", "TRUNCATED": "Partly collected", "UNAVAILABLE": "Unavailable", "SKIPPED": "Skipped",
                "FAILED": "Could not collect"}
REASON_LABELS = {
    "performance_api_not_enabled": "Performance data isn't enabled for Sendlo yet.",
    "performance_permission_denied": "Google didn't allow Sendlo to read performance data.",
    "permission_denied": "Google didn't allow Sendlo to read this.",
    "not_found": "Google couldn't find this data for the profile.",
    "rate_limited": "Google was limiting requests at the time.",
    "auth_expired": "Google access had expired at the time.",
    "google_error": "Google returned an error.",
    "profile_unavailable": "Skipped because the business profile couldn't be read.",
    "api_not_enabled": "This Google data isn't enabled for Sendlo yet.",
    "verification_disabled": "Verification details are turned off in Sendlo.",
    "place_actions_disabled": "Booking and ordering links are turned off in Sendlo.",
    "page_cap_reached": "Only the most recent items were read.",
}
SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
SEVERITY_LABELS = {"CRITICAL": "Critical", "HIGH": "High", "MEDIUM": "Medium", "LOW": "Low", "INFO": "Info"}
OUTCOME_LABELS = {"FAIL": "Not met", "PARTIAL": "Partly met", "PASS": "Met", "UNKNOWN": "Not evaluated",
                  "NA": "Not applicable", "OBSERVED": "Observed"}

INK = colors.HexColor("#1f2933")
MUTED = colors.HexColor("#5f6b7a")
RULE = colors.HexColor("#d9dee5")
SOFT = colors.HexColor("#f3f5f8")
WARN_BG = colors.HexColor("#fff6e5")


class _Styles:
    def __init__(self) -> None:
        # `shaping=1`: HarfBuzz shaping wherever the font supports it (Devanagari matras/conjuncts, ligatures).
        base = dict(fontName=BASE_FONT, textColor=INK, alignment=TA_LEFT, splitLongWords=1, shaping=1)
        bold = dict(fontName=BASE_BOLD, textColor=INK, shaping=1)
        self.title = ParagraphStyle("title", fontSize=17, leading=22, spaceAfter=4, **bold)
        self.h2 = ParagraphStyle("h2", fontSize=12.5, leading=17, spaceBefore=12, spaceAfter=5, **bold)
        self.h3 = ParagraphStyle("h3", fontSize=10.5, leading=15, spaceBefore=6, spaceAfter=2, **bold)
        self.body = ParagraphStyle("body", fontSize=9.5, leading=14, spaceAfter=3, **base)
        self.small = ParagraphStyle("small", fontSize=8.5, leading=12, spaceAfter=2, **{**base, "textColor": MUTED})
        self.cell = ParagraphStyle("cell", fontSize=8.5, leading=12, **base)
        self.score = ParagraphStyle("score", fontSize=26, leading=31, **bold)


def fmt_utc(value: datetime | str | None) -> str:
    """`11 Oct 2026, 11:45 UTC`. Aware values are converted to UTC; naive values are stored UTC (the
    columns are timestamptz) and are labelled as such — never interpreted in the server's local zone."""
    if not value:
        return "Not available"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return "Not available"
    dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return f"{dt.day} {dt:%b %Y, %H:%M} UTC"


def _page_footer(canvas, doc) -> None:
    canvas.saveState()
    canvas.setFont(BASE_FONT, 7.5)
    canvas.setFillColor(MUTED)
    canvas.drawString(18 * mm, 10 * mm, "Sendlo — Google Business Profile health audit. Profile health, not search ranking.")
    canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {doc.page}")
    canvas.restoreState()


def build_audit_pdf(content: ReportContent) -> bytes:
    with _LOCK:
        return _build_audit_pdf(content)


def _build_audit_pdf(content: ReportContent) -> bytes:
    _register_fonts()
    st = _Styles()
    c = _Text()
    audit = content.audit
    result = audit.get("result") or {}
    business = audit.get("business") or {}
    story: list = []

    # ---------------------------------------------------------------- header
    story.append(Paragraph("Google Business Profile health audit", st.title))
    name = business.get("name") or content.location_name
    story.append(Paragraph(c(name, bold=True), st.h3) if name else
                 Paragraph("Business name not available (Google profile data is kept for a limited time)", st.small))
    meta = [m for m in (business.get("primary_category"), business.get("locality")) if m]
    if meta:
        story.append(Paragraph(c(" · ".join(meta)), st.small))
    story.append(Paragraph(
        f"Audit completed: {c(fmt_utc(audit.get('completed_at')))} · Status: "
        f"{c('Completed with limited data' if audit.get('status') == 'PARTIAL' else 'Completed')}", st.small))
    story.append(Paragraph(
        f"Report generated {c(fmt_utc(content.generated_at))} from the results stored when the "
        "audit ran. No new data was collected and nothing was recalculated. All times are UTC.", st.small))

    # ----------------------------------------------------------------- score
    story.append(Paragraph("Overall health", st.h2))
    score = result.get("overall_score")
    band = BAND_LABELS.get(result.get("overall_band") or "", result.get("overall_band") or "")
    if score is None:
        story.append(Paragraph("Insufficient data — not enough of the profile could be evaluated to give an overall score.", st.body))
    else:
        story.append(Paragraph(f"{c(score)} / 100 <font size=12 color='#5f6b7a'>{c(band)}</font>", st.score))
    gate = result.get("risk_gate")
    if gate in ("CRITICAL", "HIGH"):
        cap = 40 if gate == "CRITICAL" else 70
        story.append(_note(st, f"{'A critical' if gate == 'CRITICAL' else 'A high-risk'} issue was found, so the health "
                               f"score is capped at {cap} until it is resolved. It is listed first under issues found."))
    conf = result.get("confidence_label")
    cov = result.get("coverage_pct")
    story.append(Paragraph(
        f"Coverage: {c(f'{cov}%' if cov is not None else 'Not available')} · "
        f"Confidence: {c(conf.title() if conf else 'Not available')}", st.body))
    story.append(Paragraph(
        "Coverage is the share of checks that could be evaluated, weighted by importance — not the share of your "
        "Google data that was read.", st.small))
    sources = result.get("source_status") or {}
    limited = [(k, v) for k, v in sources.items() if k != "SENDLO_CONFIG" and isinstance(v, dict) and v.get("state") != "OK"]
    if limited:
        rows = [[Paragraph("<b>Data source</b>", st.cell), Paragraph("<b>What was collected</b>", st.cell)]]
        for k, v in limited:
            reason = REASON_LABELS.get(v.get("reason") or "", "")
            rows.append([Paragraph(c(SOURCE_LABELS.get(k, k)), st.cell),
                         Paragraph(c(STATE_LABELS.get(v.get("state"), v.get("state"))) + (f" — {c(reason)}" if reason else ""), st.cell)])
        story.append(Paragraph("Some Google data was only partly collected or unavailable. Areas that depend on it are "
                               "marked “Insufficient data” rather than scored.", st.small))
        story.append(_table(rows, [55 * mm, 115 * mm]))

    # ----------------------------------------------------------- domain table
    domains = result.get("domain_scores") or {}
    rows = [[Paragraph("<b>Area</b>", st.cell), Paragraph("<b>Score</b>", st.cell), Paragraph("<b>Note</b>", st.cell)]]
    for key, d in domains.items():
        if not isinstance(d, dict) or key == "RISK":
            continue
        scored = d.get("status") == "SCORED" and d.get("score") is not None
        note = ""
        if key == "PERFORMANCE" and scored:
            note = "Scores whether customers call, visit the website and ask for directions; trends are not scored."
        rows.append([Paragraph(c(d.get("label") or key), st.cell),
                     Paragraph(c(f"{d['score']} / 100") if scored else "Insufficient data", st.cell),
                     Paragraph(c(note) if note else ("Not enough data to score — not a zero." if not scored else ""), st.cell)])
    if len(rows) > 1:
        story.append(Paragraph("Scores by area", st.h2))
        story.append(_table(rows, [48 * mm, 30 * mm, 92 * mm]))

    # -------------------------------------------------------------- narrative
    story.extend(_narrative(content, st, c))

    # --------------------------------------------------------------- findings
    findings = content.findings or []
    issues = sorted((f for f in findings if f.get("outcome") in ("FAIL", "PARTIAL")),
                    key=lambda f: (0 if f.get("impact_area") == "RISK" and f.get("outcome") == "FAIL" else 1,
                                   SEVERITY_ORDER.get(f.get("severity"), 9), 0 if f.get("outcome") == "FAIL" else 1))
    story.append(Paragraph(f"Issues found ({len(issues)})", st.h2))
    if not issues:
        story.append(Paragraph("No failed or partly met checks.", st.body))
    for f in issues:
        ev = f.get("evidence") or {}
        block = [Paragraph(f"<b>{c(f.get('title'), bold=True)}</b>", st.body),
                 Paragraph(f"{c(SEVERITY_LABELS.get(f.get('severity'), f.get('severity')))} · "
                           f"{c(OUTCOME_LABELS.get(f.get('outcome'), f.get('outcome')))}", st.small)]
        if ev.get("detail"):
            block.append(Paragraph(f"Evidence: {c(ev['detail'])}", st.body))
        elif not audit.get("evidence_available"):
            block.append(Paragraph("Detailed evidence is no longer available (kept for a limited time).", st.small))
        block.append(Paragraph(f"Recommendation: {c(f.get('recommendation'))}", st.body))
        block.append(Spacer(1, 4))
        story.append(KeepTogether(block))
    unknown = [f for f in findings if f.get("outcome") == "UNKNOWN"]
    if unknown:
        story.append(Paragraph(f"Not evaluated ({len(unknown)})", st.h3))
        story.append(Paragraph("These checks could not be evaluated because the data was unavailable. They are not "
                               "counted as failures.", st.small))
        for f in unknown:
            story.append(Paragraph(f"• {c(f.get('title'))}", st.body))
    passed = [f for f in findings if f.get("outcome") == "PASS"]
    story.append(Paragraph(f"Checks met ({len(passed)})", st.h3))
    if passed:
        story.append(Paragraph(c("; ".join(f.get("title") or "" for f in passed)), st.small))

    story.append(Spacer(1, 10))
    story.append(Paragraph(c(audit.get("disclaimer") or ""), st.small))
    if c.replaced:
        one = c.replaced == 1
        story.append(Paragraph(
            f"{c.replaced} character{'' if one else 's'} in this report {'is' if one else 'are'} in a script this PDF "
            f"can't display yet and {'is' if one else 'are'} shown as \ufffd. The original text is unchanged in Sendlo.",
            st.small))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm,
                            bottomMargin=18 * mm, title="Google Business Profile health audit", author="Sendlo",
                            subject="GMB audit report")
    doc.build(story, onFirstPage=_page_footer, onLaterPages=_page_footer)
    return buf.getvalue()


def _note(st: _Styles, text: str) -> Table:
    t = Table([[Paragraph(escape(text), st.body)]], colWidths=[174 * mm])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), WARN_BG), ("BOX", (0, 0), (-1, -1), 0.5, RULE),
                           ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                           ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    return t


def _table(rows: list, widths: list) -> Table:
    t = Table(rows, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), SOFT), ("GRID", (0, 0), (-1, -1), 0.4, RULE),
                           ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 5),
                           ("RIGHTPADDING", (0, 0), (-1, -1), 5), ("TOPPADDING", (0, 0), (-1, -1), 3),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    return t


def _narrative(content: ReportContent, st: _Styles, c) -> list:
    out: list = []
    a = content.narrative
    is_ai = content.narrative_source == "AI"
    out.append(Paragraph("AI analysis" if is_ai and a else "Summary", st.h2))
    if a and is_ai:
        out.append(Paragraph("Written by AI from the audit's findings. Parts marked “From audit checks” use the "
                             "audit's fixed check text. The scores and findings are the factual audit.", st.small))
    elif a:
        out.append(Paragraph("Evidence-based summary built from the audit's checks (AI analysis was not available).", st.small))
    if content.narrative_note:
        out.append(_note(st, content.narrative_note))
    if not a:
        return out
    fixed = set(content.deterministic_sections) if is_ai else set()
    label = " <font color='#5f6b7a'>[From audit checks]</font>"
    for s in a.get("executive_summary") or []:
        out.append(Paragraph(c(s.get("text")) + (label if "executive_summary" in fixed else ""), st.body))
    interp = (a.get("overall_interpretation") or {}).get("text")
    if interp:
        out.append(Paragraph(c(interp) + (label if "overall_interpretation" in fixed else ""), st.body))
    pr = sorted(a.get("top_priorities") or [], key=lambda p: p.get("priority", 99))
    if pr:
        out.append(Paragraph("Top priorities", st.h3))
        for p in pr:
            tag = label if is_ai and p.get("deterministic") else ""
            out.append(KeepTogether([
                Paragraph(f"<b>{c(p.get('priority'))}. {c(p.get('title'), bold=True)}</b>{tag}", st.body),
                Paragraph(f"Why it matters: {c(p.get('why_it_matters'))}", st.body),
                Paragraph(f"Recommendation: {c(p.get('recommended_action'))}", st.body),
            ]))
    plan = sorted(a.get("thirty_day_plan") or [], key=lambda w: w.get("week", 9))
    if plan:
        out.append(Paragraph("30-day plan", st.h3))
        for w in plan:
            tag = label if is_ai and w.get("deterministic") else ""
            out.append(Paragraph(f"<b>Week {c(w.get('week'))}:</b> {c(w.get('action'))}{tag}", st.body))
    return out
