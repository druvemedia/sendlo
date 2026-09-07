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

    corpus_parts = [inp.customer_words or "", *[a.answer_text for a in inp.qa], *inp.services]
    corpus_parts += [str(v) for v in inp.preferred_terminology.values()]
    corpus_parts += list(inp.emphasize)
    corpus = set(_WORD_RE.findall(" ".join(corpus_parts).lower()))
    out_tokens = _WORD_RE.findall(text.lower())
    if out_tokens and corpus:
        overlap = sum(1 for t in out_tokens if t in corpus) / len(out_tokens)
        if overlap < min_overlap_ratio:
            return False, "low_input_overlap"
    return True, None
