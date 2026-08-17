from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class PlanResponse(BaseModel):
    id: UUID
    slug: str
    name: str
    description: str | None
    amount: int
    currency: str
    billing_interval: str
    trial_days: int
    limits: dict
    features: dict
    allow_auto_subscription: bool
    allow_manual_payment: bool
    customizable: bool
    display: dict
    created_at: datetime

    model_config = {"from_attributes": True}


class CurrentPlanResponse(BaseModel):
    """`GET /plans/current`. Super Admin Control Plane project (Free Plan
    §6c): `plan` changed from a bare display-name `str` to a real
    `PlanResponse` object — Free is now backed by a real, canonical `Plan`
    row (`slug="free"`, see `app.models.plan.FREE_PLAN_SLUG`), not "no
    Plan row at all," so every caller (subscribed or free-tier) now gets
    the same shape. `None` only in the extreme bootstrap edge case where
    the Free plan row's own migration hasn't run yet — a disaster-recovery
    fallback, not a normal runtime state. This is a breaking response-shape
    change for any pre-existing consumer reading `response.plan` as a
    string; there is no live frontend in this repository to coordinate
    with, so no transition/dual-field period was kept."""

    plan: PlanResponse | None
    limits: dict
    features: dict


class FeatureCatalogEntry(BaseModel):
    """One row of `GET /plans`'s `features` catalog — a display-name/icon
    lookup so the frontend never hardcodes feature copy. `key` is a flat
    snake_case identifier (e.g. `"public_reply"`), resolved server-side to
    wherever it actually lives inside a plan's grouped `features` JSON."""

    key: str
    label: str
    icon: str | None = None


class CatalogPlanEntry(BaseModel):
    """One row of `GET /plans`'s `plans` list. Covers both real, seeded
    `Plan` rows and the two synthesized, non-purchasable entries (Free and
    Enterprise — see `PlanService`'s catalog composition) — `id` and the
    pricing fields are `None` for a synthesized entry, since neither is a
    real checkoutable row."""

    id: UUID | None
    slug: str
    name: str
    description: str | None
    amount: int | None
    currency: str | None
    billing_interval: str | None
    trial_days: int | None
    limits: dict
    features: dict
    allow_auto_subscription: bool
    allow_manual_payment: bool
    customizable: bool
    display: dict

    model_config = {"from_attributes": True}


class PlanListResponse(BaseModel):
    """`GET /plans` — the single catalog endpoint powering pricing,
    comparison, upgrade, and billing pages (Payment Service 2.0.1)."""

    features: list[FeatureCatalogEntry]
    plans: list[CatalogPlanEntry]
