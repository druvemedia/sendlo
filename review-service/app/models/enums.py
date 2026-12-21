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

        STARTED --rating(4-5)--> RATED (route=GOOGLE)
        STARTED --rating(1-3)--> RATED (route=PRIVATE)

    RC-2 extends the GOOGLE branch to the end of the questionnaire:

        RATED --select >=1 service--> SERVICE_SELECTED
        SERVICE_SELECTED --first answer--> ANSWERING
        ANSWERING --all required answered + complete--> QUESTIONNAIRE_COMPLETED

    RC-3 adds the two terminal states, one per branch:

        QUESTIONNAIRE_COMPLETED --submit own words--> REVIEW_COLLECTED   (GOOGLE)
        RATED --submit private feedback--> PRIVATE_FEEDBACK_SUBMITTED     (PRIVATE)

    `COMPLETED` / `ABANDONED` remain reserved for RC-5 (copy / Google
    redirect handoff) and RC-7 (stale-session sweep). Every transition is
    decided on the server; a client that re-POSTs to jump a step gets a
    409.
    """

    STARTED = "STARTED"
    RATED = "RATED"
    SERVICE_SELECTED = "SERVICE_SELECTED"
    ANSWERING = "ANSWERING"
    QUESTIONNAIRE_COMPLETED = "QUESTIONNAIRE_COMPLETED"
    PRIVATE_FEEDBACK_SUBMITTED = "PRIVATE_FEEDBACK_SUBMITTED"
    REVIEW_COLLECTED = "REVIEW_COLLECTED"
    COMPLETED = "COMPLETED"
    ABANDONED = "ABANDONED"


class ReviewRoute(StrEnum):
    """Which branch the rating sent the customer down. Decided server-side
    from the rating, never trusted from the client."""

    GOOGLE = "GOOGLE"
    PRIVATE = "PRIVATE"


class QuestionKind(StrEnum):
    """The answer shape a questionnaire question expects. A controlled set,
    not a free string — the public answer validator branches on exactly
    these three in RC-2."""

    SINGLE_SELECT = "SINGLE_SELECT"
    MULTI_SELECT = "MULTI_SELECT"
    TEXT = "TEXT"


class QuestionSetVersionStatus(StrEnum):
    """Lifecycle of one `QuestionSetVersion`. Exactly one `PUBLISHED`
    version exists per question set at a time (partial-unique index); a
    session pins the published version at service-selection time and keeps
    using it even after a newer version is published."""

    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"


class QuestionSetGeneratedBy(StrEnum):
    """How a `QuestionSetVersion`'s questions were authored (RC-2 AI).
    `MANUAL` = the admin bulk-upsert / seed script. `AI` = an AI-generated
    draft that a human then published. The generator is a config-time tool
    only — it is never invoked during the public customer flow."""

    MANUAL = "MANUAL"
    AI = "AI"


class OutboxStatus(StrEnum):
    """Delivery state of a `review.review_outbox` row — same three-state
    shape as webhook-service / payment-service's outbox."""

    PENDING = "PENDING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class GeneratedReviewStatus(StrEnum):
    """Terminal outcome of one AI-review generation *attempt* (RC-4).

    A row is written only on a terminal outcome. `SUCCEEDED` carries the
    generated text; `FAILED` carries an `error_kind` and no text. This is a
    property of a `generated_reviews` row, NOT of the session — the session
    stays `REVIEW_COLLECTED` whatever happens here."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


# `generated_reviews.error_kind` is a plain string column, not an enum:
# this is an operational taxonomy that will grow, and Postgres enum values
# are costly to add/remove (RC-2 migration lesson). These are the values
# RC-4 writes.
GENERATION_ERROR_KINDS = (
    "TIMEOUT",  # provider did not respond within review_ai_timeout_seconds
    "PROVIDER_UNAVAILABLE",  # network / connection error reaching the provider
    "PROVIDER_AUTH",  # provider rejected credentials / configuration
    "PROVIDER_ERROR",  # any other provider-side failure
    "MALFORMED_OUTPUT",  # provider returned an unusable response shape
    "OUTPUT_VALIDATION",  # output failed format / length / min-overlap plausibility checks
)


# Rating at or above this goes to the Google review handoff; below it goes
# to private feedback. Central so the API, the state machine, and the
# emitted `review.rating_selected` event all agree.
GOOGLE_ROUTE_MIN_RATING = 4


class SessionSource(StrEnum):
    """Task 16: how a customer opened the review page. A plain string column, so a later value needs no migration."""

    QR = "QR"
    LINK = "LINK"

    @classmethod
    def parse(cls, marker: str | None) -> "SessionSource | None":
        """The `s` parameter of the opened address; anything unknown counts as not recorded."""
        try:
            return cls((marker or "").strip().upper())
        except ValueError:
            return None
