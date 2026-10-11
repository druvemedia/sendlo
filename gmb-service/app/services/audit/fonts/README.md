# Fonts for GMB audit PDF reports

Used by `app/services/audit/pdf_report.py` (GMB-AUDIT-4). They are bundled so a PDF never needs a network
fetch or system fonts at runtime.

| File | Family / version | Source (official release asset) | SHA-256 |
|---|---|---|---|
| `NotoSans-Regular.ttf` | Noto Sans v2.015 (unhinted TTF) | https://github.com/notofonts/latin-greek-cyrillic/releases/download/NotoSans-v2.015/NotoSans-v2.015.zip → `NotoSans/unhinted/ttf/` | `f3961a9cde016d41a4879aecda1474d3a36d6bf54fa0e4643de029cc2248b0e8` |
| `NotoSans-Bold.ttf` | Noto Sans v2.015 (unhinted TTF) | same archive | `87cb2d84472a7d66da659ee47b6cdb9552326e8c128245231f191b6ac72529d9` |
| `NotoSansDevanagari-Regular.ttf` | Noto Sans Devanagari v2.006 (unhinted TTF) | https://github.com/notofonts/devanagari/releases/download/NotoSansDevanagari-v2.006/NotoSansDevanagari-v2.006.zip → `NotoSansDevanagari/unhinted/ttf/` | `216921eded5a97435fa0638deca66496bf51f52fa3467f566deb9938c25a71de` |
| `NotoSansDevanagari-Bold.ttf` | Noto Sans Devanagari v2.006 (unhinted TTF) | same archive | `0bf2924e12d627371446121a663e275f9173033048c4f4ccb514394950bbf577` |

**Licence:** SIL Open Font License 1.1, which allows bundling and redistribution with software. The licence texts
shipped with each release are kept next to the fonts: `OFL-NotoSans.txt` and `OFL-NotoSansDevanagari.txt`.
The fonts are unmodified; ReportLab embeds a subset of the glyphs a report uses.

**Size:** about 1.2 MB in total. Unhinted builds are used because hinting only matters for on-screen rasterising
at small sizes, not for PDF output. No italic face is bundled; italic text uses the upright face.

**Coverage:**
- Noto Sans: Latin (including Latin Extended and Vietnamese), Greek, Cyrillic, common punctuation and symbols such as ₹.
- Noto Sans Devanagari: Hindi, Marathi, Nepali, Sanskrit and other Devanagari text, shaped with HarfBuzz (`uharfbuzz`).
- Any other script (for example Bengali, Tamil, Gurmukhi, Arabic, CJK or emoji) is drawn as U+FFFD, and the
  report says how many characters were replaced.

See `docs/GMB_AUDIT_ARCHITECTURE.md` for the known limitations.
