"""The deterministic structural GMB reply generator (AI-COMMON-3, upgraded
in GMB-9B).

This is a **stub provider, NOT a language model** — mirrors review-service's
`TemplateReviewGenerator`. It composes a reply purely by stitching together
text already present in `GMBReplyGenerationInput` (the vetted reviewer name,
business name, star rating, escalation contact, sign-off) and a fixed set of
neutral phrasings — it invents nothing (no visit details, no services, no
promises), so it ships and is testable (dev/CI/offline default) without any
provider SDK, credentials, or security approval. `provider` is reported as
`"template"` — never conflated with genuine AI.

GMB-9B: it now demonstrates the same personalization contract as the real
prompt, offline —
  - it addresses the reviewer by `inputs.reviewer_display_name` (already
    vetted upstream: `None` for anonymous/unsuitable names, so an
    unnamed reply is simply the unnamed phrasing);
  - it distinguishes a star-only review from a written one and never pretends
    to know why a star-only reviewer rated as they did;
  - it varies its wording DETERMINISTICALLY: each phrasing slot is chosen by
    a stable hash of (review text, reviewer name, business name) — the same
    input always yields the same reply, different reviews yield different
    ones, and nothing is random. It cannot understand a review, so it does
    not pretend to reference its details.
"""

from __future__ import annotations

import hashlib

from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult

_PROVIDER = "template"
_MODEL = "structural-v2"

# {name} only ever appears in the `_NAMED` sets; {biz} is the business name;
# {stars} the reviewer's own rating; {contact} the owner-supplied escalation
# contact. Every phrasing here is generic — none asserts a visit detail.
_POSITIVE_TEXT_NAMED = (
    "Thank you, {name}, for sharing your experience with us.",
    "{name}, we really appreciate you taking the time to write this.",
    "Thank you for the kind review, {name}.",
)
_POSITIVE_TEXT_UNNAMED = (
    "Thank you for taking the time to leave us a review.",
    "We appreciate you sharing your experience with {biz}.",
    "Thank you for the kind words about {biz}.",
)
_POSITIVE_STARS_NAMED = (
    "Thank you for the {stars}-star rating, {name}.",
    "{name}, thank you for rating your experience with {biz}.",
)
_POSITIVE_STARS_UNNAMED = (
    "Thank you for the {stars}-star rating.",
    "Thank you for rating {biz}.",
)
_POSITIVE_FOLLOW_TEXT = (
    "We're glad it was a good experience.",
    "It's always good to hear from the people we serve.",
    "Everyone at {biz} appreciates the kind words.",
    "We hope to see you again.",
)
_POSITIVE_FOLLOW_STARS = (
    "We appreciate you taking a moment to let us know.",
    "Your support is appreciated.",
)

_NEUTRAL_TEXT_NAMED = (
    "Thank you for taking the time to leave a review, {name}.",
    "Thank you for the honest feedback, {name}.",
)
_NEUTRAL_TEXT_UNNAMED = (
    "Thank you for taking the time to leave a review.",
    "We appreciate you sharing your thoughts on {biz}.",
)
_NEUTRAL_STARS_NAMED = (
    "Thank you for rating {biz}, {name}.",
    "{name}, thank you for letting us know how we did.",
)
_NEUTRAL_STARS_UNNAMED = (
    "Thank you for rating {biz}.",
    "Thank you for letting us know how we did.",
)
_NEUTRAL_FOLLOW = (
    "We appreciate you letting us know.",
    "Your feedback is appreciated.",
)

_NEGATIVE_TEXT_NAMED = (
    "Thank you for sharing this, {name}, and we're sorry to hear about your experience.",
    "{name}, we're sorry your experience didn't go the way it should have.",
    "We're sorry to hear this, {name}, and we appreciate you telling us.",
)
_NEGATIVE_TEXT_UNNAMED = (
    "Thank you for sharing this, and we're sorry to hear about your experience.",
    "We're sorry your experience with {biz} fell short, and we appreciate you letting us know.",
)
_NEGATIVE_STARS_NAMED = (
    "{name}, thank you for the feedback, and we're sorry your experience wasn't a good one.",
    "We're sorry to see a {stars}-star rating, {name}.",
)
_NEGATIVE_STARS_UNNAMED = (
    "Thank you for the feedback, and we're sorry your experience wasn't a good one.",
    "We're sorry to see a {stars}-star rating.",
)
_NEGATIVE_FOLLOW_CONTACT = (
    "Please reach out to us at {contact} so we can talk it through.",
    "If you'd like to talk it through, please reach out to us at {contact}.",
)
_NEGATIVE_FOLLOW_GENERAL = (
    "Please feel free to reach out to us directly.",
    "We'd welcome the chance to hear more if you'd like to reach out to us directly.",
)


def _pick(options: tuple[str, ...], seed: str, slot: str) -> str:
    """Stable choice: a hash of the seed plus a per-slot label, so each
    phrasing slot varies independently but reproducibly."""
    digest = hashlib.sha256(f"{slot}|{seed}".encode("utf-8")).digest()
    return options[int.from_bytes(digest[:4], "big") % len(options)]


def _sentiment(star_rating: int | None) -> str:
    if star_rating is not None and star_rating >= 4:
        return "positive"
    if star_rating is not None and star_rating <= 2:
        return "negative"
    return "neutral"


class TemplateGMBReplyGenerator:
    """Deterministic `GMBReviewReplyGenerator` — structural, no LLM."""

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:
        name = inputs.reviewer_display_name or None
        has_text = bool((inputs.review_text or "").strip())
        sentiment = _sentiment(inputs.star_rating)
        seed = "|".join([inputs.review_text or "", name or "", inputs.business_name])
        fields = {
            "name": name or "",
            "biz": inputs.business_name,
            "stars": inputs.star_rating if inputs.star_rating is not None else "",
            "contact": inputs.escalation_contact or "",
        }

        if sentiment == "positive":
            openers = (
                (_POSITIVE_TEXT_NAMED if name else _POSITIVE_TEXT_UNNAMED)
                if has_text
                else (_POSITIVE_STARS_NAMED if name else _POSITIVE_STARS_UNNAMED)
            )
            follows = _POSITIVE_FOLLOW_TEXT if has_text else _POSITIVE_FOLLOW_STARS
        elif sentiment == "negative":
            openers = (
                (_NEGATIVE_TEXT_NAMED if name else _NEGATIVE_TEXT_UNNAMED)
                if has_text
                else (_NEGATIVE_STARS_NAMED if name else _NEGATIVE_STARS_UNNAMED)
            )
            follows = _NEGATIVE_FOLLOW_CONTACT if inputs.escalation_contact else _NEGATIVE_FOLLOW_GENERAL
        else:
            openers = (
                (_NEUTRAL_TEXT_NAMED if name else _NEUTRAL_TEXT_UNNAMED)
                if has_text
                else (_NEUTRAL_STARS_NAMED if name else _NEUTRAL_STARS_UNNAMED)
            )
            follows = _NEUTRAL_FOLLOW

        parts = [
            _pick(openers, seed, f"{sentiment}-open").format(**fields),
            _pick(follows, seed, f"{sentiment}-follow").format(**fields),
        ]
        if inputs.sign_off:
            parts.append(inputs.sign_off)

        text = " ".join(p for p in parts if p).strip()
        if len(text) > inputs.max_chars:
            text = text[: inputs.max_chars].rstrip()

        return GMBReplyGenerationResult(
            text=text,
            provider=_PROVIDER,
            model=_MODEL,
            prompt_tokens=None,
            completion_tokens=None,
        )
