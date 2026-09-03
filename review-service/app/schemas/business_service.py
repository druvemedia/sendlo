"""Schemas for the creator console's service adopt-list
(`/api/v1/review/businesses/{id}/services`)."""

from uuid import UUID

from pydantic import BaseModel, Field


class OfferedServiceItem(BaseModel):
    id: UUID
    slug: str
    name: str
    description: str | None
    position: int
    is_enabled: bool


class BusinessServicesResponse(BaseModel):
    niche_id: UUID | None
    services: list[OfferedServiceItem]


class SetBusinessServicesRequest(BaseModel):
    model_config = {"extra": "forbid"}

    enabled_service_ids: list[UUID] = Field(default_factory=list, max_length=100)
