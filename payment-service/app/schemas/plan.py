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
    """`GET /plans/current` — deliberately a thinner shape than `PlanResponse`:
    a Free-tier caller has no real `Plan` row at all (see the confirmed
    decision that "Free" is represented as "no non-terminal Subscription
    exists", not a fake `amount=0` Plan row), so this can't reuse the same
    schema without every other field going fake/null for that case."""

    plan: str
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
