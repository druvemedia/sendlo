"""GMB-AUDIT-4: render a stored audit report as a PDF (reportlab + bundled Noto fonts — no network, no
external services). Input is a `ReportContent` built from the stored row (see `report.py`).

Text: Noto Sans (Latin, Greek, Cyrillic) and Noto Sans Devanagari (Hindi, Marathi, Nepali, ...), bundled in
`fonts/` (SIL OFL 1.1, see `fonts/README.md`), shaped with HarfBuzz (`uharfbuzz`) so Devanagari vowel signs
and conjuncts are drawn correctly. A character neither font covers is drawn as U+FFFD and the report says
how many were replaced — never silently dropped. All times are shown in UTC and labelled as such.

GMB-AUDIT-UX-2 layout (a report designed for reading and printing, not a printout of the web page):
  page 1   at a glance — health dial with the risk cap marked, result breakdown, the 3 steps to fix first,
           a check-by-check map of every area, what's working well beside the 30-day plan, how the score works;
  then     what to improve — the top three as full cards, everything else grouped by area and priority;
  then     every check, area by area (each area's banner repeats on continued pages), what we checked, disclaimer.
Wording is the approved plain-English display copy (`display_copy.py`, UX-2.1), applied at render time.

Presentation rules (mirror the in-app report):
  * a missing number is "Not enough data" / "Not available" — never 0;
  * partly read or unavailable sources are listed with their reason;
  * coverage = share of checks that could be evaluated, NOT share of Google data read;
  * Performance trends are observations and are not part of the score;
  * the report is a profile-health assessment, never a ranking;
  * every status has its own shape and fill as well as colour (readable in grayscale);
  * AI-written text is marked AI; text from the checks is not;
  * no internal ids, tokens or raw Google identifiers are printed (check ids only as a cross-reference).
"""

from __future__ import annotations

import io
import math
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.graphics.shapes import Circle, Drawing, Line, Polygon, PolyLine, Rect, String
from reportlab.platypus import (CondPageBreak, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

from app.services.audit import display_copy as D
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

# ------------------------------------------------------------------------------------------------- palette
# GMB-AUDIT-UX-2: Sendlo's console palette. Every status is drawn with its own SHAPE and fill as well as its
# colour, and always next to text, so the report stays readable in grayscale.
INK = colors.HexColor("#111827")
MUTED = colors.HexColor("#556070")
RULE = colors.HexColor("#DFE4EB")
SOFT = colors.HexColor("#F2F5F9")
PAPER = colors.HexColor("#FAFBFD")
BRAND = colors.HexColor("#0092FE")
DEEP = colors.HexColor("#0072C6")
TINT = colors.HexColor("#E7F4FF")
NAVY = colors.HexColor("#0B2540")
GOOD_C, GOOD_T, GOOD_BG = colors.HexColor("#0E9F6E"), colors.HexColor("#BFE8D6"), colors.HexColor("#EEF8F3")
WARN_C, WARN_T = colors.HexColor("#D97706"), colors.HexColor("#FDEBD0")
BAD_C = colors.HexColor("#DC2626")
NONE_C = colors.HexColor("#8A94A3")
ON_NAVY = colors.HexColor("#D6E2F0")

WIDTH = 174 * mm  # A4 minus the 18 mm margins
SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
MAP_ORDER = ("FAIL", "PARTIAL", "PASS", "UNKNOWN", "NA", "OBSERVED")
AREA_ORDER = ("RISK", "PROFILE", "CATEGORIES", "SERVICES", "REPUTATION", "PHOTOS", "POSTS", "LOCAL_RELEVANCE", "PERFORMANCE")
SOURCE_ORDER = ("PROFILE", "CATEGORIES", "GOOGLE_UPDATED", "ATTRIBUTES", "REVIEWS", "LOCAL_POSTS", "MEDIA", "PERFORMANCE",
                "VERIFICATION", "ACTION_LINKS", "SENDLO_CONFIG")
#: Score caps of the backend's risk gate (scoring.py) — only ever shown, never computed here.
GATE_CAP = {"HIGH": 70, "CRITICAL": 40}
BAND_COLOUR = {"EXCELLENT": GOOD_C, "GOOD": BRAND, "NEEDS_ATTENTION": WARN_C, "POOR": BAD_C, "ACTION_REQUIRED": BAD_C}
#: Kept for callers of the UX-1 module: the band sentences now live in the shared display copy.
BAND_MEANINGS = {k: v["meaning"] for k, v in D.copy()["bands"].items()}
AI_MARK = " <font name='SendloSans-Bold' size='6' color='#0072C6'><super>AI</super></font>"


class _Styles:
    def __init__(self) -> None:
        # `shaping=1`: HarfBuzz shaping wherever the font supports it (Devanagari matras/conjuncts).
        base = dict(fontName=BASE_FONT, textColor=INK, alignment=TA_LEFT, splitLongWords=1, shaping=1)
        bold = dict(base, fontName=BASE_BOLD)

        def s(name, size, lead, **kw):
            return ParagraphStyle(name, fontSize=size, leading=lead, **{**base, **kw})

        self.eyebrow = s("eyebrow", 7.5, 10, fontName=BASE_BOLD, textColor=MUTED)
        self.title = s("title", 20, 24, fontName=BASE_BOLD)
        self.h1 = s("h1", 18, 23, fontName=BASE_BOLD)
        # keepWithNext: a heading never sits alone at the bottom of a page.
        self.h2 = s("h2", 12.5, 16, fontName=BASE_BOLD, spaceAfter=5, keepWithNext=1)
        self.band = s("band", 21, 25, fontName=BASE_BOLD)
        self.body = s("body", 9.5, 13.5)
        self.lead = s("lead", 10.5, 14, fontName=BASE_BOLD)
        self.card_t = s("cardt", 10.5, 13.5, fontName=BASE_BOLD)
        self.big_t = s("bigt", 12.5, 16, fontName=BASE_BOLD)
        self.small = s("small", 8.5, 12, textColor=MUTED)
        self.row = s("row", 8.5, 11.5)
        self.row_b = s("rowb", 8.5, 11.5, fontName=BASE_BOLD)
        self.note = s("note", 7.5, 10, textColor=MUTED)
        self.area_h = s("areah", 13, 16, fontName=BASE_BOLD, textColor=colors.white)
        self.area_d = s("aread", 8.5, 11.5, textColor=ON_NAVY)
        self.area_s = s("areas", 15, 17, fontName=BASE_BOLD, textColor=colors.white, alignment=TA_RIGHT)
        self.area_n = s("arean", 9, 11, fontName=BASE_BOLD, textColor=colors.white, alignment=TA_RIGHT)
        self.counts = s("counts", 7.5, 10, textColor=MUTED, alignment=TA_RIGHT)
        self.group_h = s("grouph", 10.5, 13, fontName=BASE_BOLD, textColor=colors.white)
        self.group_n = s("groupn", 8, 10, textColor=ON_NAVY, alignment=TA_RIGHT)
        self.pri = s("pri", 8, 10, fontName=BASE_BOLD)
        self.week = s("week", 8.5, 11.5, fontName=BASE_BOLD, textColor=DEEP)
        self.map_s = s("maps", 10.5, 12, fontName=BASE_BOLD, alignment=TA_RIGHT)
        self.map_none = s("mapn", 7, 8.5, textColor=MUTED, alignment=TA_RIGHT)
        self.area_meta = s("aream", 8, 10, fontName=BASE_BOLD, textColor=MUTED)
        self.tag_warn = s("tagw", 7.5, 9.5, fontName=BASE_BOLD, textColor=WARN_C)
        self.tag_brand = s("tagb", 7.5, 9.5, fontName=BASE_BOLD, textColor=DEEP)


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


def _pad(l=0, r=0, t=0, b=0) -> list:
    return [("LEFTPADDING", (0, 0), (-1, -1), l), ("RIGHTPADDING", (0, 0), (-1, -1), r),
            ("TOPPADDING", (0, 0), (-1, -1), t), ("BOTTOMPADDING", (0, 0), (-1, -1), b)]


# --------------------------------------------------------------------------------------- page decoration
def _footer(canvas, doc) -> None:
    canvas.setFont(BASE_FONT, 7.5)
    canvas.setFillColor(MUTED)
    canvas.drawString(18 * mm, 10 * mm, "Sendlo — Google Business Profile health audit. Profile health, not search ranking.")
    canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {doc.page}")


def _first_page(canvas, doc) -> None:
    canvas.saveState()
    canvas.setFillColor(NAVY)
    canvas.rect(0, A4[1] - 5 * mm, A4[0], 5 * mm, stroke=0, fill=1)
    canvas.setFillColor(BRAND)
    canvas.rect(0, A4[1] - 5 * mm, 60 * mm, 5 * mm, stroke=0, fill=1)
    _footer(canvas, doc)
    canvas.restoreState()


def _later_pages(canvas, doc) -> None:
    canvas.saveState()
    canvas.setFillColor(NAVY)
    canvas.rect(0, A4[1] - 2.2 * mm, A4[0], 2.2 * mm, stroke=0, fill=1)
    _footer(canvas, doc)
    canvas.restoreState()


def build_audit_pdf(content: ReportContent) -> bytes:
    with _LOCK:
        return _build_audit_pdf(content)


# ------------------------------------------------------------------------------------------ status marks
def _mark(outcome: str, d: Drawing, x: float, y: float, s: float) -> None:
    """One status mark. Shape AND fill differ: needs fixing = solid circle with a cross, partly met = triangle,
    looks good = tinted ring with a tick, couldn't check = dashed ring, doesn't apply = ring with a bar,
    for information = square with a dot."""
    r, cx, cy, w = s / 2, x + s / 2, y + s / 2, max(.8, s * .12)
    if outcome == "FAIL":
        d.add(Circle(cx, cy, r, fillColor=BAD_C, strokeColor=None))
        k = r * .42
        d.add(Line(cx - k, cy - k, cx + k, cy + k, strokeColor=colors.white, strokeWidth=w * 1.1))
        d.add(Line(cx - k, cy + k, cx + k, cy - k, strokeColor=colors.white, strokeWidth=w * 1.1))
    elif outcome == "PARTIAL":
        d.add(Polygon([cx, y + s, x + s, y, x, y], fillColor=WARN_C, strokeColor=None))
    elif outcome == "PASS":
        d.add(Circle(cx, cy, r - w / 2, fillColor=GOOD_T, strokeColor=GOOD_C, strokeWidth=w))
        d.add(PolyLine([cx - r * .45, cy, cx - r * .1, cy - r * .35, cx + r * .48, cy + r * .38], strokeColor=GOOD_C,
                       strokeWidth=w * 1.1, strokeLineCap=1, strokeLineJoin=1))
    elif outcome == "UNKNOWN":
        d.add(Circle(cx, cy, r - w / 2, fillColor=colors.white, strokeColor=NONE_C, strokeWidth=w,
                     strokeDashArray=[s * .14, s * .12]))
    elif outcome == "NA":
        d.add(Circle(cx, cy, r - w / 2, fillColor=colors.white, strokeColor=NONE_C, strokeWidth=w))
        d.add(Line(cx - r * .45, cy, cx + r * .45, cy, strokeColor=NONE_C, strokeWidth=w * 1.1))
    else:
        d.add(Rect(x + w / 2, y + w / 2, s - w, s - w, rx=s * .18, ry=s * .18, fillColor=colors.white, strokeColor=DEEP,
                   strokeWidth=w))
        d.add(Circle(cx, cy, s * .12, fillColor=DEEP, strokeColor=None))


def _glyph(outcome: str, s: float = 9) -> Drawing:
    d = Drawing(s, s)
    _mark(outcome, d, 0, 0, s)
    return d


def _strip(counts: dict, width: float, pitch: float = 3.3 * mm, size: float = 2.8 * mm) -> Drawing:
    """One mark per check, grouped by status; wraps onto another line if an area ever has more checks."""
    seq = [k for k in MAP_ORDER for _ in range(int(counts.get(k) or 0))]
    per = max(int(width // pitch), 1)
    lines = max(math.ceil(len(seq) / per), 1)
    d = Drawing(max(min(len(seq), per), 1) * pitch, lines * pitch - (pitch - size))
    for i, k in enumerate(seq):
        _mark(k, d, (i % per) * pitch, (lines - 1 - i // per) * pitch, size)
    return d


def _legend(st: _Styles) -> Table:
    cells = []
    for k in MAP_ORDER:
        cells += [_glyph(k, 8), Paragraph(D.outcome_legend(k), st.note)]
    t = Table([cells], colWidths=[4 * mm, WIDTH / 6 - 4 * mm] * 6)
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")] + _pad(0, 2)))
    return t


# ------------------------------------------------------------------------------------------ report model
class _Report:
    """Everything the layout needs, read from the stored audit as recorded (never recalculated)."""

    def __init__(self, content: ReportContent) -> None:
        self.content = content
        self.audit = content.audit
        self.result = self.audit.get("result") or {}
        self.findings = content.findings or []
        self.narrative = content.narrative or {}
        self.is_ai = content.narrative_source == "AI"
        self.by_id = {f.get("finding_id"): f for f in self.findings if f.get("finding_id")}
        self.gate = self.result.get("risk_gate")
        self.cap = GATE_CAP.get(self.gate)
        counts = self.result.get("finding_counts")
        self.counts = counts if isinstance(counts, dict) and counts else (
            {k: sum(1 for f in self.findings if f.get("outcome") == k) for k in MAP_ORDER} if self.findings else {})
        self.domains = {k: v for k, v in (self.result.get("domain_scores") or {}).items() if isinstance(v, dict)}

    def area_counts(self, key: str) -> dict:
        found = [f for f in self.findings if f.get("impact_area") == key]
        if found:
            return {k: sum(1 for f in found if f.get("outcome") == k) for k in MAP_ORDER}
        return dict(self.domains.get(key, {}).get("counts") or {})

    def capping(self, f: dict | None) -> bool:
        """A failed critical/high risk check while the score is capped (the backend's risk gate)."""
        return bool(f and self.cap and f.get("impact_area") == "RISK" and f.get("outcome") == "FAIL"
                    and f.get("severity") in ("CRITICAL", "HIGH"))

    def issues(self) -> list[dict]:
        """Failed / partly met checks: a failed risk first, then priority, then not met before partly met
        (the order every Sendlo report has used since GMB-AUDIT-4)."""
        return sorted((f for f in self.findings if f.get("outcome") in ("FAIL", "PARTIAL")),
                      key=lambda f: (0 if f.get("impact_area") == "RISK" and f.get("outcome") == "FAIL" else 1,
                                     SEVERITY_ORDER.get(f.get("severity"), 9), 0 if f.get("outcome") == "FAIL" else 1))

    def top(self) -> list[dict]:
        """Up to three "fix these first" items, in the narrative's own order (a capping risk is always first
        there), else the first issues. Wording: AI text stays as the AI wrote it (and is marked AI); text that
        came from the checks (template narrative, or a priority the backend inserted) uses the approved copy."""
        out = []
        pr = sorted(self.narrative.get("top_priorities") or [], key=lambda p: p.get("priority", 99))
        for p in pr[:3]:
            ids = [i for i in p.get("finding_ids") or [] if i in self.by_id]
            f = self.by_id[ids[0]] if ids else None
            from_checks = (not self.is_ai) or p.get("deterministic") is True
            plain = from_checks and len(ids) == 1 and D.check(f.get("check_id")) is not None
            ev = [e for e in (p.get("evidence") or []) if isinstance(e, str) and e] or (
                [(f.get("evidence") or {}).get("detail")] if f and (f.get("evidence") or {}).get("detail") else [])
            why = p.get("why_it_matters") if self.is_ai and not p.get("deterministic") else None
            out.append({"finding": f, "cited": [self.by_id[i] for i in ids],
                        "title": D.title(f) if plain else p.get("title") or "",
                        "next": D.next_step(f)[0] if plain else p.get("recommended_action") or "",
                        "ai": self.is_ai and not p.get("deterministic"),
                        "from_checks": self.is_ai and p.get("deterministic") is True,
                        "found": D.plain_refs(ev[0]) if ev else None, "why": why,
                        "help": p.get("sendlo_can_assist") is True or bool(f and (f.get("sendlo_action") or {}).get("type") == "SENDLO_AVAILABLE")})
        if out:
            return out
        for f in self.issues()[:3]:
            detail = (f.get("evidence") or {}).get("detail")
            out.append({"finding": f, "cited": [f], "title": D.title(f), "next": D.next_step(f)[0],
                        "ai": False, "from_checks": False, "found": D.plain_refs(detail), "why": None,
                        "help": (f.get("sendlo_action") or {}).get("type") == "SENDLO_AVAILABLE"})
        return out


# ---------------------------------------------------------------------------------------- page 1 parts
def _dial(score: int, band: str, cap: int | None, size: float = 44 * mm) -> Drawing:
    """Health dial: the arc is the stored score in its band colour; a tick marks the risk cap when there is one."""
    d = Drawing(size, size)
    cx = cy = size / 2
    rad, sw = size / 2 - 6, 10
    d.add(Circle(cx, cy, rad, fillColor=None, strokeColor=SOFT, strokeWidth=sw))
    pts = []
    for i in range(0, int(max(0, min(100, score)) * 3.6) + 1, 2):
        a = math.radians(90 - i)
        pts += [cx + rad * math.cos(a), cy + rad * math.sin(a)]
    if len(pts) >= 4:
        d.add(PolyLine(pts, strokeColor=BAND_COLOUR.get(band, BRAND), strokeWidth=sw, strokeLineCap=1))
    if cap is not None:
        a = math.radians(90 - cap * 3.6)
        d.add(Line(cx + (rad - 8) * math.cos(a), cy + (rad - 8) * math.sin(a), cx + (rad + 8) * math.cos(a),
                   cy + (rad + 8) * math.sin(a), strokeColor=INK, strokeWidth=1.6))
        d.add(String(cx + (rad - 11) * math.cos(a), cy + (rad - 11) * math.sin(a) - 2.5, f"cap {cap}", fontName=BASE_BOLD,
                     fontSize=6.5, textAnchor="start" if cap > 50 else "end", fillColor=INK))
    d.add(String(cx, cy - 6, str(score), fontName=BASE_BOLD, fontSize=34, textAnchor="middle", fillColor=INK))
    d.add(String(cx, cy - 19, "out of 100", fontName=BASE_FONT, fontSize=7.5, textAnchor="middle", fillColor=MUTED))
    return d


def _breakdown(counts: dict, width: float) -> Drawing | None:
    keys = ("FAIL", "PARTIAL", "PASS", "UNKNOWN")
    total = sum(int(counts.get(k) or 0) for k in keys)
    if not total:
        return None
    fill = {"FAIL": BAD_C, "PARTIAL": WARN_C, "PASS": GOOD_T, "UNKNOWN": colors.white}
    h = 6.5 * mm
    d = Drawing(width, h)
    x = 0.0
    for k in keys:
        n = int(counts.get(k) or 0)
        if not n:
            continue
        w = width * n / total
        d.add(Rect(x, 0, max(w - 2, 1), h, fillColor=fill[k], strokeColor=NONE_C if k == "UNKNOWN" else None, strokeWidth=.8,
                   strokeDashArray=[2, 1.5] if k == "UNKNOWN" else None))
        if w > 14:
            d.add(String(x + (w - 2) / 2, h / 2 - 3.3, str(n), fontName=BASE_BOLD, fontSize=9, textAnchor="middle",
                         fillColor=colors.white if k in ("FAIL", "PARTIAL") else INK))
        x += w
    return d


def _header(rep: _Report, st: _Styles, c) -> list:
    business = rep.audit.get("business") or {}
    name = business.get("name") or rep.content.location_name
    out = [Paragraph("SENDLO · PROFILE HEALTH REPORT", st.eyebrow), Spacer(1, 2)]
    meta = " · ".join(c(m) for m in ("Google Business Profile health audit", business.get("primary_category"), business.get("locality")) if m)
    if name:
        out += [Paragraph(c(name, bold=True), st.title), Paragraph(meta, st.small)]
    else:
        out += [Paragraph("Google Business Profile health audit", st.title),
                Paragraph("Business name not available (Google profile data is kept for a limited time)", st.small)]
    status = "Finished — some data wasn't available" if rep.audit.get("status") == "PARTIAL" else "Completed"
    out.append(Paragraph(f"Audit completed: {c(fmt_utc(rep.audit.get('completed_at')))} · Status: {c(status)}", st.small))
    return out + [Spacer(1, 7)]


def _hero(rep: _Report, st: _Styles, c) -> Table:
    score = rep.result.get("overall_score")
    band_key = rep.result.get("overall_band") or ""
    right_w = WIDTH - 52 * mm
    inner = right_w - 22
    if score is None:
        label, meaning = D.band("INSUFFICIENT_DATA")
        left = [Paragraph(c(label), st.lead)]
        right = [Paragraph(c(D.text("no_score")), st.body)]
    else:
        label, meaning = D.band(band_key)
        left = [_dial(int(score), band_key, rep.cap)]
        right = [Paragraph(c(label), st.band)] + ([Paragraph(c(meaning), st.body)] if meaning else [])
    bar = _breakdown(rep.counts, inner)
    if bar is not None:
        cells = []
        for k in ("FAIL", "PARTIAL", "PASS", "UNKNOWN"):
            n = rep.counts.get(k)
            cells += [_glyph(k, 9), Paragraph(c(D.outcome_count(k, int(n)) if n is not None else f"— {D.outcome_legend(k).lower()}"), st.small)]
        key = Table([cells], colWidths=[5 * mm, 24 * mm, 5 * mm, 21 * mm, 5 * mm, 21 * mm, 5 * mm, max(inner - 86 * mm, 20 * mm)])
        key.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")] + _pad()))
        right += [Spacer(1, 7), bar, Spacer(1, 4), key]
        na, info = int(rep.counts.get("NA") or 0), int(rep.counts.get("OBSERVED") or 0)
        if na or info:
            right.append(Paragraph(c(D.text("plus_others", na=na, na_verb="doesn't apply" if na == 1 else "don't apply",
                                            info=info)), st.note))
    else:
        right.append(Paragraph(c("Result counts: " + " · ".join(f"— {D.outcome_legend(k).lower()}" for k in ("FAIL", "PARTIAL", "PASS", "UNKNOWN"))), st.small))
    if rep.cap is not None:
        capping = [f for f in rep.findings if rep.capping(f)]
        body = D.text("cap_body", cap=rep.cap)
        if capping:
            more = len(capping) - 1
            body = body[:-1] + f": “{D.title(capping[0])}”" + (f" and {more} more" if more else "") + "."
        body += " The mark on the dial shows the cap."
        cap = Table([[Paragraph(f"<b>{c(D.text('cap_title'), bold=True)}.</b> {c(body)}", st.row)]], colWidths=[inner])
        cap.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), WARN_T), ("LINEBEFORE", (0, 0), (0, -1), 2.5, WARN_C)] + _pad(8, 8, 5, 6)))
        right += [Spacer(1, 7), cap]
    t = Table([[left, right]], colWidths=[52 * mm, right_w])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BACKGROUND", (0, 0), (-1, -1), PAPER),
                           ("BOX", (0, 0), (-1, -1), .6, RULE)] + _pad(10, 10, 9, 9)))
    return t


def _number(n: int, size: float = 8 * mm, fill=NAVY) -> Drawing:
    d = Drawing(size, size)
    d.add(Circle(size / 2, size / 2, size / 2, fillColor=fill, strokeColor=None))
    d.add(String(size / 2, size / 2 - size * .17, str(n), fontName=BASE_BOLD, fontSize=size * .48, textAnchor="middle",
                 fillColor=colors.white))
    return d


def _arrow(w: float = 6 * mm) -> Drawing:
    d = Drawing(w, 8 * mm)
    y = 4 * mm
    d.add(Line(0, y, w - 2, y, strokeColor=RULE, strokeWidth=1.4))
    d.add(Polygon([w - 4.5, y + 3, w, y, w - 4.5, y - 3], fillColor=RULE, strokeColor=None))
    return d


def _tag(text_: str, style: ParagraphStyle, colour) -> Table:
    t = Table([[Paragraph(escape(text_), style)]], colWidths=[pdfmetrics.stringWidth(text_, BASE_BOLD, 7.5) + 10])
    t.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .7, colour)] + _pad(4, 4, 1.5, 2.5)))
    return t


def _tags(rep: _Report, item: dict, st: _Styles) -> list:
    out = []
    if rep.capping(item["finding"]):
        out.append(_tag(D.text("cap_title"), st.tag_warn, WARN_C))
    if item["help"]:
        out.append(_tag(D.text("sendlo_can_help"), st.tag_brand, DEEP))
    return out


def _three_steps(rep: _Report, st: _Styles, c) -> list:
    items = rep.top()
    out = [Paragraph(c(D.text("fix_first")), st.h2)]
    if not items:
        return out + [Paragraph(c(D.text("nothing_to_fix")), st.body), Spacer(1, 10)]
    n = len(items)
    cw = (WIDTH - (n - 1) * 6 * mm) / n
    row, widths = [], []
    for i, it in enumerate(items, start=1):
        f = it["finding"]
        area_name = D.area(f.get("impact_area"))[0] if f else ""
        head = Table([[_number(i, fill=WARN_C if i == 1 and rep.capping(f) else NAVY), Paragraph(c(area_name), st.area_meta)]],
                     colWidths=[10 * mm, cw - 26 * mm], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")] + _pad()))
        card = [head, Spacer(1, 5), Paragraph(c(it["title"], bold=True) + (AI_MARK if it["ai"] else ""), st.card_t), Spacer(1, 5),
                Paragraph(f"<b>Next step:</b> {c(it['next'])}", st.row), Spacer(1, 6)] + _tags(rep, it, st)
        if it["from_checks"]:
            card += [Spacer(1, 3), Paragraph(c(D.text("from_checks")), st.note)]
        row.append(card)
        widths.append(cw)
        if i < n:
            row.append(_arrow())
            widths.append(6 * mm)
    t = Table([row], colWidths=widths)
    style = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 9)]
    for col in range(0, len(row), 2):
        style += [("BACKGROUND", (col, 0), (col, 0), WARN_T if col == 0 and rep.capping(items[0]["finding"]) else SOFT),
                  ("LEFTPADDING", (col, 0), (col, 0), 8), ("RIGHTPADDING", (col, 0), (col, 0), 8)]
    for col in range(1, len(row), 2):
        style += [("VALIGN", (col, 0), (col, 0), "MIDDLE"), ("LEFTPADDING", (col, 0), (col, 0), 0), ("RIGHTPADDING", (col, 0), (col, 0), 0)]
    t.setStyle(TableStyle(style))
    return out + [t, Spacer(1, 10)]


def _health_map(rep: _Report, st: _Styles, c) -> list:
    rows = []
    for key in AREA_ORDER:
        counts = rep.area_counts(key)
        if not sum(int(v or 0) for v in counts.values()):
            continue
        d = rep.domains.get(key) or {}
        scored = d.get("status") == "SCORED" and d.get("score") is not None
        score = Paragraph(c(d["score"]), st.map_s) if scored else Paragraph("not scored" if key == "RISK" else "no data", st.map_none)
        rows.append([Paragraph(c(D.area(key, d.get("label"))[0], bold=True), st.row_b), score, _strip(counts, WIDTH - 51 * mm)])
    if not rows:
        return []
    head = Table([[Paragraph(c(D.text("area_by_area")), st.h2), Paragraph(c(D.text("each_mark")), st.counts)]],
                 colWidths=[WIDTH * .6, WIDTH * .4], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM")] + _pad()))
    t = Table(rows, colWidths=[36 * mm, 15 * mm, WIDTH - 51 * mm])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -2), .5, RULE),
                           ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (1, 0), (1, -1), 7),
                           ("TOPPADDING", (0, 0), (-1, -1), 2.4), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.8)]))
    return [KeepTogether([head, t, Spacer(1, 4), _legend(st)]), Spacer(1, 10)]


def _week_dot(first: bool) -> Drawing:
    d = Drawing(9, 9)
    d.add(Circle(4.5, 4.5, 3.8, fillColor=DEEP if first else colors.white, strokeColor=DEEP, strokeWidth=1.2))
    return d


def _plan_text(rep: _Report, step: dict) -> tuple[str, bool]:
    """A plan step: AI text as written (marked AI); a step from the checks uses the approved next step."""
    ids = [i for i in step.get("finding_ids") or [] if i in rep.by_id]
    from_checks = (not rep.is_ai) or step.get("deterministic") is True
    if from_checks and len(ids) == 1 and D.check(rep.by_id[ids[0]].get("check_id")):
        return D.next_step(rep.by_id[ids[0]])[0], False
    return step.get("action") or "", rep.is_ai and not step.get("deterministic")


def _strength_text(rep: _Report, s: dict) -> str:
    """A strength exactly as stored (AI text, or the template's "check: measured line" — the check's own
    statement is what makes the measured line read correctly, e.g. "not marked permanently closed: … temporarily
    closed"), with check-id cross-references made readable."""
    return D.plain_refs(s.get("text")) or ""


def _strengths_and_plan(rep: _Report, st: _Styles, c) -> list:
    """What's working well beside the 30-day plan, as one table whose rows can break across pages (so the
    block never leaves a gap at the foot of page 1); the two headings repeat on a continued page."""
    full = [key for key in AREA_ORDER if key != "RISK" and isinstance(rep.domains.get(key), dict)
            and rep.domains[key].get("status") == "SCORED" and rep.domains[key].get("score") is not None
            and not (rep.domains[key].get("counts") or {}).get("FAIL") and not (rep.domains[key].get("counts") or {}).get("PARTIAL")
            and (rep.domains[key].get("counts") or {}).get("PASS")]
    plan = sorted(rep.narrative.get("thirty_day_plan") or [], key=lambda w: w.get("week", 9))
    passed = rep.counts.get("PASS")
    left: list = []
    if passed:
        n = int(passed)
        line = f"{n} {'check looks' if n == 1 else 'checks look'} good"
        if full:
            line += " — including every check in " + " and ".join(D.area(k)[0] for k in full)
        left.append(("PASS", f"<b>{c(line, bold=True)}</b>"))
    seen: set[str] = set()
    for s in rep.narrative.get("strengths") or []:
        t = _strength_text(rep, s)
        if t and t not in seen and len(seen) < 4:
            seen.add(t)
            left.append(("PASS", c(t) + (AI_MARK if rep.is_ai else "")))
    right = []
    for i, w in enumerate(plan):
        txt, ai = _plan_text(rep, w)
        right.append((i == 0, f"Week {c(w.get('week'))}", c(txt) + (AI_MARK if ai else "")))
    if not left and not right:
        return []
    both = bool(left) and bool(right)
    half = (WIDTH - 6 * mm) / 2 if both else WIDTH
    inner = half - 20

    def left_cell(item):
        if item is None:
            return ""
        return Table([[_glyph(item[0], 9), Paragraph(item[1], st.row)]], colWidths=[6 * mm, inner - 6 * mm],
                     style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")] + _pad()))

    def right_cell(item):
        if item is None:
            return ""
        return Table([[_week_dot(item[0]), Paragraph(item[1], st.week), Paragraph(item[2], st.row)]],
                     colWidths=[6 * mm, 15 * mm, inner - 21 * mm], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")] + _pad()))

    head_l, head_r = Paragraph(c(D.text("working_well")), st.h2), Paragraph(c(D.text("plan")), st.h2)
    if both:
        rows = [[head_l, "", head_r]] + [[left_cell(left[i] if i < len(left) else None), "", right_cell(right[i] if i < len(right) else None)]
                                         for i in range(max(len(left), len(right)))]
        widths = [half, 6 * mm, half]
        style = [("BACKGROUND", (0, 0), (0, -1), GOOD_BG), ("BACKGROUND", (2, 0), (2, -1), TINT)]
    else:
        rows = [[head_l if left else head_r]] + [[left_cell(x) if left else right_cell(x)] for x in (left or right)]
        widths = [WIDTH]
        style = [("BACKGROUND", (0, 0), (-1, -1), GOOD_BG if left else TINT)]
    t = Table(rows, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")] + _pad(10, 10, 2, 3) + style
                          + [("TOPPADDING", (0, 0), (-1, 0), 7), ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
                             ("LEFTPADDING", (1, 0), (1, -1), 0), ("RIGHTPADDING", (1, 0), (1, -1), 0)] * (1 if both else 0)
                          + ([("TOPPADDING", (0, 0), (-1, 0), 7), ("BOTTOMPADDING", (0, -1), (-1, -1), 8)] if not both else [])))
    return [t, Spacer(1, 6)]


def _sources_table(rep: _Report, st: _Styles, c, keys: list[str]) -> Table:
    rows = []
    for k in keys:
        v = (rep.result.get("source_status") or {}).get(k) or {}
        reason = D.source_reason(v.get("reason"))
        state = D.source_state(v.get("state"))
        rows.append([Paragraph(c(D.source(k), bold=True), st.row_b), Paragraph(c(state + (f" — {reason}" if reason else "")), st.row)])
    t = Table(rows, colWidths=[62 * mm, WIDTH - 62 * mm])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -2), .4, RULE)] + _pad(0, 4, 3, 3)))
    return t


def _footnote(rep: _Report, st: _Styles, c) -> list:
    n = len(rep.findings) or sum(int(v or 0) for v in rep.counts.values())
    parts = []
    if rep.is_ai:
        parts.append("<b>AI</b> marks text written by AI from this audit's findings. Everything else comes straight from the audit checks.")
    parts.append(f"<b>How the score works:</b> {c(D.text('score_explainer', n=n))}")
    cov, conf = rep.result.get("coverage_pct"), rep.result.get("confidence_label")
    parts.append(f"<b>{c(D.text('coverage_label'))}:</b> {c(f'{cov}%' if cov is not None else 'Not available')} · "
                 f"<b>{c(D.text('confidence_label'))}:</b> {c(conf.title() if conf else 'Not available')}. {c(D.text('coverage_note'))}")
    parts.append(f"Report generated {c(fmt_utc(rep.content.generated_at))} from the results stored when the audit ran. "
                 "No new data was collected and nothing was recalculated. All times are UTC.")
    out = [Paragraph(" ".join(parts), st.note)]
    limited = [k for k in SOURCE_ORDER if k != "SENDLO_CONFIG" and ((rep.result.get("source_status") or {}).get(k) or {}).get("state") not in (None, "OK")]
    if limited:
        out += [Spacer(1, 6), Paragraph(c(D.text("partial_title")), st.lead), Paragraph(c(D.text("partial_body")), st.small),
                _sources_table(rep, st, c, limited)]
    return out


# -------------------------------------------------------------------------------------- improvement pages
def _start_here(rep: _Report, st: _Styles, c) -> list:
    out = []
    for i, it in enumerate(rep.top(), start=1):
        f = it["finding"]
        capping = rep.capping(f)
        meta = " · ".join(x for x in (D.area(f.get("impact_area"))[0] if f else "", D.priority(f.get("severity")) if f else "",
                                      D.outcome_label(f.get("outcome")) if f else "") if x)
        head = Table([[_number(i, 10 * mm, WARN_C if capping else NAVY),
                       [Paragraph(c(it["title"], bold=True) + (AI_MARK if it["ai"] else ""), st.big_t), Paragraph(c(meta), st.small)]]],
                     colWidths=[14 * mm, WIDTH - 14 * mm - 20], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")] + _pad()))
        found = it["found"] or (D.text("evidence_expired") if not rep.audit.get("evidence_available") else None)
        cols = []
        if found:
            cols.append([Paragraph(c(D.text("what_we_found").upper()), st.eyebrow), Spacer(1, 2), Paragraph(c(found), st.row)])
        if it["why"]:  # only when the AI analysis gives a reason — labelled AI
            cols.append([Paragraph(c(D.text("why_this_matters").upper()) + AI_MARK, st.eyebrow), Spacer(1, 2), Paragraph(c(it["why"]), st.row)])
        elif f is not None and (D.about(f) or ("", ""))[1] == "why":  # the catalogue's own reason
            cols.append([Paragraph(c(D.text("why_this_matters").upper()), st.eyebrow), Spacer(1, 2), Paragraph(c(D.about(f)[0]), st.row)])
        rows = [[head]]
        if cols:
            rows.append([Table([cols], colWidths=[(WIDTH - 20) / len(cols)] * len(cols),
                               style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")] + _pad(0, 10)))])
        tags = _tags(rep, it, st)
        nxt = Table([[Paragraph(f"<b>Next step:</b> {c(it['next'])}", st.body), tags or ""]],
                    colWidths=[WIDTH - 20 - 52 * mm, 52 * mm],
                    style=TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BACKGROUND", (0, 0), (-1, -1), colors.white)] + _pad(8, 8, 6, 6)))
        rows.append([nxt])
        if it["from_checks"]:
            rows.append([Paragraph(c(D.text("from_checks")), st.note)])
        card = Table(rows, colWidths=[WIDTH])
        card.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), WARN_T if capping else SOFT),
                                  ("LINEBEFORE", (0, 0), (0, -1), 3, WARN_C if capping else NAVY)] + _pad(10, 10, 6, 5)))
        out += [KeepTogether([card]), Spacer(1, 8)]
    return out


def _issue_body(rep: _Report, f: dict, st: _Styles, c) -> list:
    body = [Paragraph(c(D.title(f), bold=True), st.row_b)]
    detail = (f.get("evidence") or {}).get("detail")
    if detail:
        body.append(Paragraph(c(D.plain_refs(detail)), ParagraphStyle("ev", parent=st.row, textColor=MUTED)))
    elif not rep.audit.get("evidence_available"):
        body.append(Paragraph(c(D.text("evidence_expired")), st.note))
    step, kind = D.next_step(f)
    body.append(Paragraph(f"<b>{c(D.text('tip') if kind == 'tip' else D.text('what_you_can_do'))}:</b> {c(step)}", st.row))
    help_ = D.sendlo_action(f.get("sendlo_action"))
    if help_:
        body.append(Paragraph(f"<b>{c(D.text('sendlo_can_help'))}:</b> {c(help_)}", st.note))
    return body


def _improvements(rep: _Report, st: _Styles, c) -> list:
    issues = rep.issues()
    fail, part = rep.counts.get("FAIL"), rep.counts.get("PARTIAL")
    out = [Paragraph(c(D.text("what_to_improve").upper()), st.eyebrow), Spacer(1, 2)]
    if not issues:
        return out + [Paragraph(f"{c(D.text('what_to_improve'))} (0)", st.h1), Paragraph(c(D.text("nothing_to_fix")), st.body)]
    out += [Paragraph(f"{c(D.text('what_to_improve'))} ({len(issues)})", st.h1)]
    summary = " and ".join(x for x in ((D.outcome_count("FAIL", int(fail)) if fail else ""), (D.outcome_count("PARTIAL", int(part)) if part else "")) if x)
    out += [Paragraph(c((summary[0].upper() + summary[1:] + ". " if summary else "") + "Start with these — they matter most."), st.body),
            Spacer(1, 10)]
    out += _start_here(rep, st, c)
    # By object, not id: a finding is listed once below unless a top card already covers it.
    covered = {id(f) for it in rep.top() for f in it["cited"]}
    rest = [f for f in issues if id(f) not in covered]
    if not rest:
        return out
    out += [CondPageBreak(70 * mm), Spacer(1, 6), Paragraph(f"Everything else, by area ({len(rest)})", st.h2),
            Paragraph("In your audit's order: the most important first within each area.", st.small), Spacer(1, 6)]
    for key in list(dict.fromkeys(f.get("impact_area") for f in rest)):  # first appearance in the audit's order
        items = [f for f in rest if f.get("impact_area") == key]
        head = Table([[Paragraph(c(D.area(key)[0], bold=True), st.group_h), Paragraph(f"{len(items)} to improve", st.group_n)]],
                     colWidths=[WIDTH * .6 - 6, WIDTH * .4 - 6], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")] + _pad()))
        rows, style = [[head, "", ""]], []
        prev = None
        for n, f in enumerate(items, start=1):
            sev = f.get("severity")
            if sev != prev and n > 1:
                style.append(("LINEABOVE", (0, n), (-1, n), .8, RULE))
            rows.append([Paragraph(c(D.priority(sev)) if sev != prev else "", st.pri), _glyph(f.get("outcome"), 9), _issue_body(rep, f, st, c)])
            prev = sev
        t = Table(rows, colWidths=[22 * mm, 7 * mm, WIDTH - 29 * mm], repeatRows=1)
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("BACKGROUND", (0, 0), (-1, 0), NAVY), ("SPAN", (0, 0), (-1, 0)),
                               ("VALIGN", (0, 0), (-1, 0), "MIDDLE"), ("BACKGROUND", (0, 1), (0, -1), SOFT),
                               ("LINEBELOW", (1, 1), (-1, -2), .4, RULE)] + _pad(6, 6, 5, 6) + style))
        out += [CondPageBreak(40 * mm), t, Spacer(1, 9)]
    return out


def _narrative_section(rep: _Report, st: _Styles, c) -> list:
    """The written summary, labelled as AI-written or as the audit's own summary."""
    a = rep.content.narrative
    out = [Spacer(1, 4), Paragraph("Written analysis" if rep.is_ai and a else "Summary", st.h2)]
    if a and rep.is_ai:
        out.append(Paragraph(c(D.text("ai_written")) + (f" {c('Parts marked “From audit checks” use the audit’s own text.')}"
                                                        if rep.content.deterministic_sections else ""), st.small))
    elif a:
        out.append(Paragraph(c(D.text("template_unavailable")), st.small))
    if rep.content.narrative_note:
        note = Table([[Paragraph(escape(rep.content.narrative_note), st.row)]], colWidths=[WIDTH])
        note.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), WARN_T)] + _pad(6, 6, 4, 4)))
        out.append(note)
    if not a:
        return out
    fixed = set(rep.content.deterministic_sections) if rep.is_ai else set()
    tag = f" <font color='#556070'>[{D.text('from_checks')}]</font>"
    for s in a.get("executive_summary") or []:
        out.append(Paragraph(c(s.get("text")) + (tag if "executive_summary" in fixed else ""), st.body))
    interp = (a.get("overall_interpretation") or {}).get("text")
    if interp:
        out.append(Paragraph(c(interp) + (tag if "overall_interpretation" in fixed else ""), st.body))
    return out


# ------------------------------------------------------------------------------------ complete audit pages
def _complete(rep: _Report, st: _Styles, c) -> list:
    out = [Paragraph(c(D.text("every_check").upper()), st.eyebrow), Spacer(1, 2), Paragraph(c(D.text("every_check")), st.h1),
           Paragraph(c(f"All {len(rep.findings)} checks with their result. {D.text('questions_note')}"), st.body),
           Spacer(1, 7), _legend(st), Spacer(1, 10)]
    keys = list(AREA_ORDER) + [k for k in dict.fromkeys(f.get("impact_area") for f in rep.findings) if k not in AREA_ORDER]
    half = (WIDTH - 6 * mm) / 2
    for key in keys:
        items = [f for f in rep.findings if f.get("impact_area") == key]  # the audit's own order
        if not items:
            continue
        d = rep.domains.get(key) or {}
        counts = rep.area_counts(key)
        name, desc = D.area(key, d.get("label"))
        scored = d.get("status") == "SCORED" and d.get("score") is not None
        score = (Paragraph(f"{c(d['score'], bold=True)}<font size='9'> / 100</font>", st.area_s) if scored else
                 Paragraph("Not scored" if key == "RISK" else "No score", st.area_n))
        tally = " · ".join(D.outcome_count(k, int(counts[k])) for k in MAP_ORDER if counts.get(k))
        banner = Table([[[Paragraph(c(name, bold=True), st.area_h)] + ([Paragraph(c(desc), st.area_d)] if desc else []), score],
                        [_strip(counts, WIDTH - 62 * mm - 18, 3.4 * mm, 2.9 * mm), Paragraph(c(tally), st.counts)]],
                       colWidths=[WIDTH - 62 * mm, 62 * mm])
        banner.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), NAVY), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                    ("BACKGROUND", (0, 1), (-1, 1), SOFT), ("LINEBELOW", (0, 1), (-1, 1), .6, RULE)]
                                   + _pad(9, 9, 6, 6) + [("BOTTOMPADDING", (0, 0), (-1, 0), 7)]))
        note = None
        if key == "RISK":
            note = D.text("risk_not_scored")
        elif not scored and not (counts.get("PASS") or counts.get("FAIL") or counts.get("PARTIAL")):
            note = D.text("no_area_score")
        # Only the no-data note states the status itself ("couldn't check"), so only there is the per-row word dropped.
        uniform = note == D.text("no_area_score") and {f.get("outcome") for f in items} == {"UNKNOWN"}
        cells = []
        for f in items:
            o = f.get("outcome")
            flag = "" if o == "PASS" or uniform else f" <font name='{BASE_BOLD}' color='#556070'>· {c(D.outcome_label(o), bold=True)}</font>"
            cells.append([_glyph(o, 8.5), Paragraph(c(D.title(f), bold=o in ("FAIL", "PARTIAL")) + flag,
                                                    st.row_b if o in ("FAIL", "PARTIAL") else st.row)])
        if len(cells) % 2:
            cells.append(["", ""])
        rows = [[banner, "", "", "", ""]] + ([[Paragraph(c(note), st.small), "", "", "", ""]] if note else [])
        first = len(rows)
        rows += [cells[i] + [""] + cells[i + 1] for i in range(0, len(cells), 2)]  # read across, then down
        grid = Table(rows, colWidths=[5.5 * mm, half - 5.5 * mm, 6 * mm, 5.5 * mm, half - 5.5 * mm], repeatRows=1)
        grid.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("SPAN", (0, 0), (-1, 0))]
                                 + ([("SPAN", (0, 1), (-1, 1)), ("TOPPADDING", (0, 1), (-1, 1), 5)] if note else [])
                                 + [("LINEBELOW", (0, first), (1, -2), .3, RULE), ("LINEBELOW", (3, first), (4, -2), .3, RULE)]
                                 + _pad(0, 2, 2.6, 2.6) + [("BOTTOMPADDING", (0, 0), (-1, 0), 5), ("TOPPADDING", (0, 0), (-1, 0), 0),
                                                           ("TOPPADDING", (0, first), (-1, first), 5)]))
        out += [CondPageBreak(45 * mm), grid, Spacer(1, 12)]
    return out


def _closing(rep: _Report, st: _Styles, c) -> list:
    keys = [k for k in SOURCE_ORDER if (rep.result.get("source_status") or {}).get(k)]
    out = [CondPageBreak(50 * mm)]
    if keys:
        out += [Paragraph(c(D.text("what_we_checked")), st.h2), Paragraph(c(D.text("what_we_checked_note")), st.small),
                _sources_table(rep, st, c, keys), Spacer(1, 10)]
    out.append(Paragraph(c(rep.audit.get("disclaimer") or ""), st.small))
    return out


def _build_audit_pdf(content: ReportContent) -> bytes:
    _register_fonts()
    st = _Styles()
    c = _Text()
    rep = _Report(content)
    story: list = []
    story += _header(rep, st, c)
    story += [_hero(rep, st, c), Spacer(1, 10)]
    story += _three_steps(rep, st, c)
    story += _health_map(rep, st, c)
    story += _strengths_and_plan(rep, st, c)
    story += _footnote(rep, st, c)
    story += [CondPageBreak(140 * mm), Spacer(1, 14)]
    story += _improvements(rep, st, c)
    story += _narrative_section(rep, st, c)
    if rep.findings:
        story.append(PageBreak())
        story += _complete(rep, st, c)
    story += _closing(rep, st, c)
    if c.replaced:
        one = c.replaced == 1
        story.append(Paragraph(
            f"{c.replaced} character{'' if one else 's'} in this report {'is' if one else 'are'} in a script this PDF "
            f"can't display yet and {'is' if one else 'are'} shown as �. The original text is unchanged in Sendlo.",
            st.small))
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=14 * mm,
                            bottomMargin=18 * mm, title="Google Business Profile health audit", author="Sendlo",
                            subject="GMB audit report")
    doc.build(story, onFirstPage=_first_page, onLaterPages=_later_pages)
    return buf.getvalue()
