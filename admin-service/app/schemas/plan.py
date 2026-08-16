"""Admin-facing plan mutation payloads. Deliberately excludes `slug` and
`billing_interval` from `PlanUpdateRequest` — those are structural identity
fields for an existing plan (changing them out from under active
subscribers is a data-migration concern, not a pricing edit) and are only
settable at creation time via `PlanCreateRequest`."""

from pydantic import BaseModel, Field


class PlanUpdateRequest(BaseModel):
    # `extra="forbid"`: Pydantic's default is to silently drop unrecognized
    # fields — without this, sending `billing_interval` here would silently
    # no-op instead of a clear 422, both here and (redundantly, since it'd
    # already be gone by then) at payment-service's own
    # `InternalPlanUpdateRequest`.
    model_config = {"extra": "forbid"}

    name: str | None = None
    description: str | None = None
    amount: int | None = Field(default=None, ge=0)
    currency: str | None = None
    trial_days: int | None = Field(default=None, ge=0)
    active: bool | None = None
    allow_auto_subscription: bool | None = None
    allow_manual_payment: bool | None = None
    customizable: bool | None = None
    limits: dict | None = None
    features: dict | None = None
    display: dict | None = None

    def to_changes(self) -> dict:
        return self.model_dump(exclude_none=True)


class PlanCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    slug: str
    name: str
    description: str | None = None
    amount: int = Field(ge=0)
    currency: str = "INR"
    billing_interval: str
    trial_days: int = Field(default=0, ge=0)
    active: bool = True
    allow_auto_subscription: bool = True
    allow_manual_payment: bool = True
    customizable: bool = False
    limits: dict = Field(default_factory=dict)
    features: dict = Field(default_factory=dict)
    display: dict = Field(default_factory=dict)


class PlanDuplicateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    new_slug: str
    new_name: str
