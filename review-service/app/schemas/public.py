"""Schemas for the public collector surface (`/api/v1/r/*`). No auth."""

from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import ReviewRoute, SessionState


class PublicBusinessInfo(BaseModel):
    name: str
    niche: str | None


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
