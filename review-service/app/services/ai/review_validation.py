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

# "Your words" is optional — a customer may submit nothing, one word, or a
# full paragraph (collector product requirement). Below this many unique,
# substantive (4+-letter) CUSTOMER-SUPPLIED tokens — customer_words +
# questionnaire answers; selected service names and business context
# deliberately excluded, see `_customer_experience_tokens` — the 0.35 overlap ratio
# stops being a meaningful signal: even a perfectly faithful review still
# has to supply its own grammar, transitions and sentiment framing, and
# with this little verbatim material to draw from it can never plausibly
# reach 35% no matter how grounded it actually is (confirmed in production:
# real GPT-4o-mini output rejected on every attempt for sessions with empty
# `customer_words` and two ~10-25 character questionnaire answers). This is
# NOT a minimum customer-words requirement — generation is never blocked on
# it — it only decides whether the overlap CHECK ITSELF still applies;
# every other check (empty/too_short/too_long/control_chars) always does.
# 8 is chosen because a genuinely short-but-real customer answer ("Great
# haircut, exceeded my expectations") plus typical 1-3 word questionnaire
# answers already clears it, while single-word/short-phrase input
# ("best", "loved", "great hair spa") and thin questionnaire answers do
# not — exactly the boundary the product wants on the "skip the check"
# side.
_MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK = 8

# RC-FIX-1: every reason `validate_review_output` can return. Used (with the
# router generator's own fallback) as the allowlist for the failure log's
# `rejection_reason`, so only these fixed tokens are ever logged.
REVIEW_REJECTION_REASONS = frozenset(
    {"empty", "too_short", "too_long", "control_chars", "low_input_overlap"}
)


def _customer_experience_tokens(inp: ReviewGenerationInput) -> set[str]:
    """CUSTOMER-SUPPLIED evidence ONLY — customer_words and questionnaire
    answers. Never business context (business_name,
    niche, location_name, areas_served, terminology, emphasize): those
    describe the business, not what this customer did, so they must never
    make an empty/near-empty customer_words review look "sufficiently
    grounded" to skip-worthy scrutiny just because the business has a long
    name or a detailed location string. Used solely to decide whether the
    overlap check below is statistically meaningful — see
    `_MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK`.

    RC-FIX-1: selected service names are NOT counted here. They are catalog
    labels the customer ticked, not words the customer supplied — counting
    them let a thin-input session with many services (production: failure
    rate rising from 22% at one service to 100% at eight) cross the
    threshold on service names alone and face the overlap check that thin
    input can never meet. Services remain in the overlap CORPUS below, so a
    review that names them is still credited whenever the check does apply.
    """
    parts = [inp.customer_words or "", *[a.answer_text for a in inp.qa]]
    return set(_WORD_RE.findall(" ".join(parts).lower()))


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

    if len(_customer_experience_tokens(inp)) < _MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK:
        # Too little customer-experience material for the overlap ratio to
        # mean anything — skip it. Every hard check above already ran.
        return True, None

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
