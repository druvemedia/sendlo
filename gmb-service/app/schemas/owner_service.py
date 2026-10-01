"""GMB-11G: owner service catalog request/response schemas.

Names/descriptions get the SAME normalisation as Google service labels
(`location_service._normalize_label`: control characters stripped, whitespace
runs collapsed, trimmed; wording and casing never rewritten), and the length
limits apply to the normalised value. Request bodies forbid extra fields, so a
`gmb_location_id` (or anything else) in a body is a 422 — ownership always comes
from the URL + the caller.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.gmb_owner_service import OWNER_SERVICE_DESCRIPTION_MAX_LENGTH, OWNER_SERVICE_NAME_MAX_LENGTH
from app.services.location_service import _normalize_label

MAX_ITEMS_PER_REQUEST = 50


def _normalize_name(value: str) -> str:
    name = _normalize_label(value)
    if not name:
        raise ValueError("name must not be empty")
    if len(name) > OWNER_SERVICE_NAME_MAX_LENGTH:
        raise ValueError(f"name must be at most {OWNER_SERVICE_NAME_MAX_LENGTH} characters")
    return name


def _normalize_description(value: str | None) -> str | None:
    description = _normalize_label(value)
    if description and len(description) > OWNER_SERVICE_DESCRIPTION_MAX_LENGTH:
        raise ValueError(f"description must be at most {OWNER_SERVICE_DESCRIPTION_MAX_LENGTH} characters")
    return description


class OwnerServiceItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        return _normalize_name(v)

    @field_validator("description")
    @classmethod
    def _check_description(cls, v: str | None) -> str | None:
        return _normalize_description(v)


class OwnerServicesCreateRequest(BaseModel):
    """One endpoint for a single add and for a pasted list (one item per line,
    already split by the client)."""

    model_config = ConfigDict(extra="forbid")

    items: list[OwnerServiceItemIn] = Field(min_length=1, max_length=MAX_ITEMS_PER_REQUEST)


class OwnerServiceUpdateRequest(BaseModel):
    """Partial update: only the fields sent change. `description: null` clears it."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    active: bool | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str | None) -> str | None:
        if v is None:
            raise ValueError("name cannot be null")
        return _normalize_name(v)

    @field_validator("description")
    @classmethod
    def _check_description(cls, v: str | None) -> str | None:
        return _normalize_description(v)

    @field_validator("active")
    @classmethod
    def _check_active(cls, v: bool | None) -> bool | None:
        if v is None:
            raise ValueError("active cannot be null")
        return v


class OwnerServiceResponse(BaseModel):
    id: UUID
    name: str
    description: str | None
    active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class OwnerServiceSkipped(BaseModel):
    name: str
    reason: str  # "DUPLICATE"


class OwnerServicesCreateResponse(BaseModel):
    created: list[OwnerServiceResponse]
    skipped: list[OwnerServiceSkipped]


class ServiceEntryResponse(BaseModel):
    """One logical service in the merged read-only view. `source` is computed:
    GOOGLE (Google Business Profile only), OWNER (added in Sendlo only) or BOTH
    (the same name, case-insensitively, in both). `owner_service` is the editable
    Sendlo row when one exists; Google entries are never editable here."""

    name: str
    description: str | None
    source: str
    eligible_for_auto: bool
    owner_service: OwnerServiceResponse | None


class ServicesViewResponse(BaseModel):
    items: list[ServiceEntryResponse]
    eligible_for_auto_count: int
    owner_services_count: int
    owner_services_limit: int
