"""Response schemas for the RC-6 owner analytics surface
(`GET /api/v1/review/analytics/*`).

Content-free by construction: every field is a count, a category label, a
boolean, a ratio, or an ISO date. No customer / review / feedback text,
no tokens, no PII.
"""

from pydantic import BaseModel


class ConversionMetric(BaseModel):
    numerator: int
    denominator: int
    pct: float | None = None


class OverviewResponse(BaseModel):
    date_from: str
    date_to: str
    campaigns_in_scope: int
    totals: dict[str, int]
    conversions: dict[str, ConversionMetric]
    deltas_vs_previous_period: dict[str, float | None]


class FunnelStage(BaseModel):
    key: str
    label: str
    count: int
    step_conversion_pct: float | None = None


class FunnelResponse(BaseModel):
    date_from: str
    date_to: str
    stages: list[FunnelStage]
    overall_conversion_pct: float | None = None


class CampaignSummary(BaseModel):
    campaign_id: str
    campaign_name: str
    campaign_type: str
    is_active: bool
    sessions_started: int
    questionnaire_completed: int
    reviews_collected: int
    reviews_generated: int
    reviews_copied: int
    google_redirects: int
    redirect_conversion_pct: float | None = None


class CampaignsResponse(BaseModel):
    date_from: str
    date_to: str
    campaigns: list[CampaignSummary]


class TimeseriesPoint(BaseModel):
    date: str
    value: int


class TimeseriesResponse(BaseModel):
    metric: str
    granularity: str
    date_from: str
    date_to: str
    points: list[TimeseriesPoint]


class RatingsResponse(BaseModel):
    date_from: str
    date_to: str
    distribution: dict[str, int]
    total: int
    positive: int
    negative: int
    positive_pct: float | None = None
    average: float | None = None


class ServiceStat(BaseModel):
    service_id: str
    service_slug: str
    service_name: str
    times_selected: int
    sessions_completed: int
    reviews_generated: int
    reviews_copied: int


class ServicesResponse(BaseModel):
    date_from: str
    date_to: str
    services: list[ServiceStat]
