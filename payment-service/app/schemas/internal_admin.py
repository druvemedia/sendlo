"""Response/request shapes for `/api/v1/internal/*` — the admin-scoped
routes consumed only by admin-service. Separate from the creator-facing
schemas in `plan.py`/`subscription.py`/`payment.py`: those are scoped to
"my own data" (no `user_id` field needed, since the caller's JWT already
identifies them) and `PlanResponse` omits `active`/`provider_plan_id`
(operational fields a creator never needs to see). Admin views need both.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class InternalPlanResponse(BaseModel):
    id: UUID
    slug: str
    name: str
    description: str | None
    amount: int
    currency: str
    billing_interval: str
    trial_days: int
    active: bool
    archived_at: datetime | None
    provider_plan_id: str | None
    limits: dict
    features: dict
    allow_auto_subscription: bool
    allow_manual_payment: bool
    customizable: bool
    display: dict
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class InternalPlanDuplicateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    new_slug: str
    new_name: str


class InternalPlanCreateRequest(BaseModel):
    # `extra="forbid"`: Pydantic's default is to silently drop unrecognized
    # fields, which would make a typo'd or genuinely-unknown field a silent
    # no-op instead of a clear 422 — the wrong failure mode for an
    # admin-facing mutation endpoint.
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


class InternalPlanUpdateRequest(BaseModel):
    # See `InternalPlanCreateRequest`'s `model_config` comment — same
    # reasoning applies here, and matters more: `billing_interval`/`slug`
    # are deliberately NOT fields on this model (structural identity, see
    # the module docstring), so without `extra="forbid"` an admin trying to
    # edit either would get a silent no-op 200 instead of a clear 422.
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


class InternalSubscriptionResponse(BaseModel):
    id: UUID
    user_id: UUID
    plan_id: UUID
    status: str
    renewal_mode: str
    trial_end: datetime | None
    current_period_start: datetime | None
    current_period_end: datetime | None
    cancel_at_period_end: bool
    cancelled_at: datetime | None
    grace_until: datetime | None
    pending_plan_id: UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class EntitlementOverrideRequest(BaseModel):
    # `extra="forbid"` — same reasoning as every other admin-mutation
    # schema in this module: an unrecognized field must 422, not silently
    # no-op.
    model_config = {"extra": "forbid"}

    limits_override: dict = Field(default_factory=dict)
    features_override: dict = Field(default_factory=dict)
    note: str | None = None


class EntitlementOverrideResponse(BaseModel):
    user_id: UUID
    subscription_id: UUID | None
    limits_override: dict
    features_override: dict
    note: str | None
    created_by_admin_id: str | None
    updated_at: datetime


class AdminAssignPlanRequest(BaseModel):
    model_config = {"extra": "forbid"}

    user_id: UUID
    plan_id: UUID


class AdminCancelSubscriptionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    refund: bool = False
    reason: str | None = None


class InternalPaymentResponse(BaseModel):
    id: UUID
    user_id: UUID
    plan_id: UUID
    subscription_id: UUID | None
    provider_order_id: str | None
    provider_payment_id: str | None
    amount: int
    currency: str
    status: str
    method: str | None
    error_code: str | None
    error_description: str | None
    captured_at: datetime | None
    # Super Admin Control Plane project, Part J2 — NULL means either "never
    # refunded" or "refunded before these columns existed"; the admin UI
    # must consult `status == REFUNDED` to tell those apart, not treat
    # NULL as "not refunded" on its own.
    refunded_amount: int | None
    refunded_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class InternalFeatureResponse(BaseModel):
    id: UUID
    key: str
    name: str
    description: str | None
    type: str
    default_value: object
    status: str
    is_configurable: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class InternalFeatureCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    key: str
    name: str
    description: str | None = None
    type: str
    default_value: object = False
    is_configurable: bool = False


class InternalFeatureUpdateRequest(BaseModel):
    # `key` is deliberately not a field here — creation-only, same
    # reasoning as `Plan.slug`/`InternalPlanUpdateRequest`.
    model_config = {"extra": "forbid"}

    name: str | None = None
    description: str | None = None
    default_value: object | None = None
    is_configurable: bool | None = None

    def to_changes(self) -> dict:
        return self.model_dump(exclude_none=True)


class InternalFeatureStatusRequest(BaseModel):
    model_config = {"extra": "forbid"}

    status: str
