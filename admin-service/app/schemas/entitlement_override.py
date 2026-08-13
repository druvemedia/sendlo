"""Admin-facing entitlement-override / manual-plan-assignment payloads
(Usage & Limits Tracking, Phase 3) - mirrors `plan.py`'s
`model_config = {"extra": "forbid"}` convention exactly."""

from pydantic import BaseModel, Field


class EntitlementOverrideRequest(BaseModel):
    model_config = {"extra": "forbid"}

    limits_override: dict = Field(default_factory=dict)
    features_override: dict = Field(default_factory=dict)
    note: str | None = None


class AdminAssignPlanRequest(BaseModel):
    model_config = {"extra": "forbid"}

    user_id: str
    plan_id: str


class AdminCancelSubscriptionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    refund: bool = False
    reason: str | None = None
