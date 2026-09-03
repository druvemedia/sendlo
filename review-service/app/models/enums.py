"""Domain enums specific to review-service."""

from enum import StrEnum


class ContextSource(StrEnum):
    """Who authored a `BusinessContextVersion`. Both layers can coexist for
    one business; `SUPER_ADMIN` takes precedence over `BUSINESS_OWNER` when
    they conflict (the actual merge is RC-4 — RC-1 only records provenance
    and exposes both active versions)."""

    BUSINESS_OWNER = "BUSINESS_OWNER"
    SUPER_ADMIN = "SUPER_ADMIN"


class CampaignType(StrEnum):
    """What placement a campaign's QR/link is for — a reporting dimension,
    not behaviour. `OTHER` is the safe default."""

    RECEPTION = "RECEPTION"
    BILLING = "BILLING"
    STAFF = "STAFF"
    WHATSAPP = "WHATSAPP"
    OTHER = "OTHER"


class SessionState(StrEnum):
    """The server-owned review-session state machine.

    RC-1 only reaches `RATED`:

        STARTED --rating(4-5)--> RATED (route=GOOGLE)
        STARTED --rating(1-3)--> RATED (route=PRIVATE)

    `COMPLETED` / `ABANDONED` are declared now (RC-3+ drives them: private
    feedback submitted, review copied, or a sweep of stale sessions) so a
    later migration doesn't have to alter the enum. The rating transition
    is only ever allowed from `STARTED` — a second rating POST for the same
    session is a 409, which is how "a client cannot re-POST a different
    rating to skip state" is enforced.
    """

    STARTED = "STARTED"
    RATED = "RATED"
    COMPLETED = "COMPLETED"
    ABANDONED = "ABANDONED"


class ReviewRoute(StrEnum):
    """Which branch the rating sent the customer down. Decided server-side
    from the rating, never trusted from the client."""

    GOOGLE = "GOOGLE"
    PRIVATE = "PRIVATE"


class OutboxStatus(StrEnum):
    """Delivery state of a `review.review_outbox` row — same three-state
    shape as webhook-service / payment-service's outbox."""

    PENDING = "PENDING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


# Rating at or above this goes to the Google review handoff; below it goes
# to private feedback. Central so the API, the state machine, and the
# emitted `review.rating_selected` event all agree.
GOOGLE_ROUTE_MIN_RATING = 4
