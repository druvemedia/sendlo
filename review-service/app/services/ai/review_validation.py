"""AI-1: the authoritative review-output plausibility check, extracted from
`ReviewGenerationService._validate_output` so the `ProviderRouter` can
invoke the SAME function to drive the locked one-fallback-on-validation
rule. There is exactly one implementation; the service delegates to it.

PLAUSIBILITY / anti-garbage ONLY — format, length, control-char and
minimum lexical-overlap checks. NOT factuality verification; a legitimate
heavy paraphrase may fail here and is simply retryable.
"""

from __future__ import annotations

import re

from app.services.ai.input import ReviewGenerationInput

_WORD_RE = re.compile(r"[a-z]{4,}")


def validate_review_output(
    text: str, inp: ReviewGenerationInput, *, min_overlap_ratio: float
) -> tuple[bool, str | None]:
    if not text:
        return False, "empty"
    if len(text) < 20:
        return False, "too_short"
    if len(text) > inp.max_chars:
        return False, "too_long"
    if any(ord(c) < 9 or (13 < ord(c) < 32) for c in text):
        return False, "control_chars"

    # Mirrors exactly the CUSTOMER EXPERIENCE + BUSINESS CONTEXT objects in
    # `build_review_messages` — the only two things the prompt tells the
    # model it may assert. Both are word sources for the overlap check, or a
    # review that faithfully mentions them (its only real grounding when
    # `customer_words` is blank/short) gets wrongly flagged as ungrounded.
    corpus_parts = [inp.customer_words or "", *[a.answer_text for a in inp.qa], *inp.services]
    corpus_parts += [inp.business_name, inp.niche or "", inp.location_name or ""]
    corpus_parts += list(inp.areas_served)
    # `preferred_terminology`/`emphasize` are STYLE, not facts — but they are
    # business-approved WORDING (e.g. "styling session" for "haircut"), so
    # counting them keeps the check about lexical plausibility, not
    # penalising a review for using the business's own preferred terms.
    corpus_parts += [str(v) for v in inp.preferred_terminology.values()]
    corpus_parts += list(inp.emphasize)
    # Deliberately EXCLUDED: `business_description` (and business-context's
    # own service/product lists, never mapped into `ReviewGenerationInput`
    # at all). Free-text descriptions routinely name services/amenities the
    # business offers in general, not what this customer used — counting
    # those words would let a customer-experience claim about an unrelated
    # service slip past the overlap check just because it happens to share
    # vocabulary with the description. That distinction (background fact vs.
    # personal-experience claim) is a semantic judgment `build_review_messages`'s
    # HARD RULES make to the model — a lexical overlap count cannot make it.
    corpus = set(_WORD_RE.findall(" ".join(corpus_parts).lower()))
    out_tokens = _WORD_RE.findall(text.lower())
    if out_tokens and corpus:
        overlap = sum(1 for t in out_tokens if t in corpus) / len(out_tokens)
        if overlap < min_overlap_ratio:
            return False, "low_input_overlap"
    return True, None
