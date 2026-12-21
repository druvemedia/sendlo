"""Schemas for the public collector surface (`/api/v1/r/*`). No auth."""

from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import ReviewRoute, SessionState


class PublicBusinessInfo(BaseModel):
    name: str
    niche: str | None
    # Owner-uploaded branding for the landing screen — full public URLs
    # through the `/business-images/` Nginx proxy, or `None` if the owner
    # hasn't set one. The customer's browser loads these directly; this
    # response is the only API call involved (no separate image-fetch call).
    logo_url: str | None = None
    welcome_image_url: str | None = None


class PublicLocationInfo(BaseModel):
    name: str
    area_served: str | None


class PublicLandingResponse(BaseModel):
    """What the customer's device gets when it opens `/r/{token}`. No ids
    that could be used to enumerate other campaigns — only the campaign's
    own public token and display copy."""

    public_token: str
    campaign_name: str
    business: PublicBusinessInfo
    location: PublicLocationInfo
    # The rating threshold the client should use only for UI hinting — the
    # server still owns the actual routing decision.
    google_route_min_rating: int


class StartSessionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    device: str | None = Field(default=None, max_length=32)
    referrer: str | None = Field(default=None, max_length=512)
    # Task 16: the `s` parameter of the address the customer opened ("qr" in every newly made QR code), passed on as it
    # is. An unknown value is ignored rather than refused: a changed address must never keep a customer from reviewing.
    source: str | None = Field(default=None, max_length=64)


class StartSessionResponse(BaseModel):
    session_token: str
    state: SessionState


class SubmitRatingRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)
    rating: int = Field(ge=1, le=5)


class SubmitRatingResponse(BaseModel):
    state: SessionState
    rating: int
    route: ReviewRoute
    # Present only when `route == GOOGLE`; the client opens this next.
    google_review_url: str | None = None


class SessionStateResponse(BaseModel):
    """GAP-6 — `GET /{public_token}/session`. The authoritative current
    state of a session, for ANY branch/stage the state machine defines
    (unlike `GET .../questionnaire`, which is gated to the GOOGLE branch's
    mid-flow states). Deliberately the same field vocabulary as
    `SubmitRatingResponse` (state/rating/route/google_review_url) — this is
    the GET-at-any-time analog of that POST response, not a second,
    competing shape. `rating`/`route` are nullable here (unlike
    `SubmitRatingResponse`) since a session can be read before a rating is
    ever submitted.

    Deliberately excludes: session/business/campaign/location internal
    ids, provider/AI data, questionnaire/answer detail, generated or
    private-feedback text. A caller that needs that level of detail for a
    specific stage already has a dedicated, stage-appropriate endpoint
    (`GET .../questionnaire`, `GET .../review`, `GET .../review/handoff`);
    this endpoint's job is only to tell the client WHICH stage it's in, not
    to duplicate what those already return.
    """

    state: SessionState
    rating: int | None = None
    route: ReviewRoute | None = None
    # Present only when `route == GOOGLE`; mirrors `SubmitRatingResponse`.
    google_review_url: str | None = None
